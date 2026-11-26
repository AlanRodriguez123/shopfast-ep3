"""Motor de inferencia: carga única del artefacto Joblib, fallback seguro y adaptador SageMaker."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Dict, Optional

import boto3
import pandas as pd

from app.config import BASE_DIR, get_settings


def _load_inferencia_module():
    mod_path = BASE_DIR / "models" / "inferencia_shopfast.py"
    if "inferencia_shopfast" in sys.modules:
        return sys.modules["inferencia_shopfast"]
    spec = importlib.util.spec_from_file_location("inferencia_shopfast", str(mod_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"No se pudo cargar el módulo de inferencia en {mod_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["inferencia_shopfast"] = module
    spec.loader.exec_module(module)
    return module


class InferenceEngine:
    """
    Carga el artefacto Joblib una sola vez al iniciar.
    Mantiene catálogo autorizado, versión activa, versión previa identificable (rollback/control)
    y adaptador configurable para endpoint SageMaker real.
    """

    def __init__(self):
        settings = get_settings()
        self.settings = settings
        self.inferencia_mod = _load_inferencia_module()
        self.model_path = Path(settings.model_path)
        self.catalog_path = Path(settings.catalog_path)

        self.artefacto = self.inferencia_mod.cargar_modelo(str(self.model_path))
        self.catalog_df = pd.read_csv(self.catalog_path)
        self.catalog_df["producto"] = self.catalog_df["producto"].astype(str)
        self.catalog_df["categoria"] = self.catalog_df["categoria"].astype(str)
        self.catalog_categories: Dict[str, str] = dict(
            zip(self.catalog_df["producto"], self.catalog_df["categoria"])
        )

        self.primary_version = settings.model_version
        self.previous_version = settings.model_prev_version
        self.active_version = self.primary_version
        self.backend = settings.inference_backend
        self.sagemaker_endpoint = settings.sagemaker_endpoint_name.strip()

    def switch_version(self, target_version: str) -> str:
        if target_version not in {self.primary_version, self.previous_version}:
            raise ValueError(
                f"Versión '{target_version}' desconocida. Disponibles: {self.primary_version}, {self.previous_version}"
            )
        self.active_version = target_version
        return self.active_version

    def _invoke_sagemaker(self, candidates_df: pd.DataFrame) -> pd.DataFrame:
        if not self.sagemaker_endpoint:
            raise RuntimeError("SAGEMAKER_ENDPOINT_NAME no configurado o sin autorización AWS.")
        client = boto3.client("sagemaker-runtime", region_name=self.settings.aws_region)
        payload = candidates_df.to_dict(orient="records")
        resp = client.invoke_endpoint(
            EndpointName=self.sagemaker_endpoint,
            ContentType="application/json",
            Body=json.dumps(payload).encode("utf-8"),
        )
        body = json.loads(resp["Body"].read().decode("utf-8"))
        scores_df = pd.DataFrame(body)[["producto", "score"]]
        scores_df["producto"] = scores_df["producto"].astype(str)
        return scores_df

    def score_catalog(
        self,
        usuario: Optional[str],
        contexto: str,
        requested_version: Optional[str] = None,
        simulate_failure: bool = False,
    ) -> Dict[str, Any]:
        """
        Evalúa todos los productos del catálogo usando el modelo cargado (o baseline en fallback/rollback).
        Devuelve DataFrame ordenado por score descendente y producto ascendente ante empates.
        """
        candidates = self.catalog_df.copy()
        candidates["usuario"] = usuario
        candidates["contexto"] = str(contexto)
        candidates = candidates[["usuario", "contexto", "producto", "categoria", "precio_usd"]]

        target_version = requested_version or self.active_version
        fallback_reason: Optional[str] = None
        used_backend = self.backend

        # Validar versión compatible; si es incompatible o falla, activar fallback/control seguro
        if simulate_failure:
            fallback_reason = "fallo_inferencia_simulado"
        elif target_version not in {self.primary_version, self.previous_version}:
            fallback_reason = f"version_incompatible:{target_version}"

        if fallback_reason is None and target_version == self.previous_version:
            # Versión previa identificable: inferencia de control por popularidad baseline
            scored = self.inferencia_mod.puntuar_candidatos(candidates, self.artefacto, modo="baseline")
            modo_inferencia = "alternativo"
            version_usada = self.previous_version
            used_backend = "local_rollback_control"
        elif fallback_reason is not None:
            scored = self.inferencia_mod.puntuar_candidatos(candidates, self.artefacto, modo="baseline")
            modo_inferencia = "alternativo"
            version_usada = self.previous_version
            used_backend = "local_baseline_fallback"
        else:
            try:
                if self.backend == "sagemaker" and self.sagemaker_endpoint:
                    scored = self._invoke_sagemaker(candidates)
                    used_backend = f"sagemaker:{self.sagemaker_endpoint}"
                else:
                    scored = self.inferencia_mod.puntuar_candidatos(candidates, self.artefacto, modo="candidato")
                    used_backend = "local_joblib"
                modo_inferencia = "personalizado"
                version_usada = self.primary_version
            except Exception as exc:
                scored = self.inferencia_mod.puntuar_candidatos(candidates, self.artefacto, modo="baseline")
                modo_inferencia = "alternativo"
                version_usada = self.previous_version
                fallback_reason = f"fallback_por_error:{type(exc).__name__}"
                used_backend = "local_baseline_fallback"

        merged = scored.merge(self.catalog_df, on="producto", how="left")
        merged["producto"] = merged["producto"].astype(str)
        merged = merged.sort_values(by=["score", "producto"], ascending=[False, True]).reset_index(drop=True)

        return {
            "ranked_df": merged,
            "modo_inferencia": modo_inferencia,
            "version_modelo": version_usada,
            "backend": used_backend,
            "politica_cold_start": "anonimo_modelo" if not usuario else "usuario_seudonimizado",
            "fallback_reason": fallback_reason,
        }


def emit_cloudwatch_metric(metric_name: str, value: float, unit: str = "Count") -> None:
    """Emite métrica a CloudWatch solo si CLOUDWATCH_ENABLED=true y AWS está configurado."""
    settings = get_settings()
    if not settings.cloudwatch_enabled:
        return
    try:
        cw = boto3.client("cloudwatch", region_name=settings.aws_region)
        cw.put_metric_data(
            Namespace=settings.cloudwatch_namespace,
            MetricData=[{"MetricName": metric_name, "Value": float(value), "Unit": unit}],
        )
    except Exception:
        # La observabilidad cloud nunca debe tumbar la ruta de recomendación ni checkout
        pass
