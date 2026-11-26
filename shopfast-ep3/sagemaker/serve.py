"""
SageMaker Real-Time Inference Server – ShopFast EP3
====================================================
Contrato:
  GET  /ping         → 200 OK  cuando el modelo está cargado (healthcheck SageMaker)
  POST /invocations  → recibe JSON (lista de candidatos) y devuelve scores

Entrada esperada:
  [{"usuario": "U166", "contexto": "movil", "producto": "P28", "categoria": "movil", "precio_usd": 216}, ...]

Salida:
  [{"producto": "P28", "score": 0.183931...}, ...]
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
from pathlib import Path

import pandas as pd
from flask import Flask, Response, jsonify, request

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] sagemaker-serve: %(message)s",
)
logger = logging.getLogger("shopfast.sagemaker")

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Carga diferida del modelo (lazy) para permitir instanciar la app en tests
# sin necesitar que /opt/ml/model/ ya exista.
# ---------------------------------------------------------------------------
_model_dir: Path | None = None
_inferencia = None
_artefacto = None
_model_ready = False


def _get_model_dir() -> Path:
    return Path(os.environ.get("MODEL_DIR", "/opt/ml/model"))


def _load_model() -> bool:
    global _model_dir, _inferencia, _artefacto, _model_ready

    model_dir = _get_model_dir()
    model_path = model_dir / "shopfast_modelo.joblib"
    inference_module_path = model_dir / "inferencia_shopfast.py"

    if not model_path.exists():
        logger.error("shopfast_modelo.joblib no encontrado en %s", model_dir)
        return False
    if not inference_module_path.exists():
        logger.error("inferencia_shopfast.py no encontrado en %s", model_dir)
        return False

    try:
        spec = importlib.util.spec_from_file_location("inferencia_shopfast", str(inference_module_path))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"No se pudo crear spec desde {inference_module_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["inferencia_shopfast"] = module
        spec.loader.exec_module(module)

        artefacto = module.cargar_modelo(str(model_path))
        version = artefacto.get("version_modelo", "desconocida") if isinstance(artefacto, dict) else "shopfast-lr-1.0"
        logger.info("Modelo cargado desde %s | versión=%s", model_path, version)

        _model_dir = model_dir
        _inferencia = module
        _artefacto = artefacto
        _model_ready = True
        return True
    except Exception as exc:
        logger.exception("Error cargando el modelo: %s", exc)
        return False


# Intentar carga al importar; si no hay modelo disponible (ej. test sin mount)
# quedará en modo no-ready y /ping responderá 503 hasta que se llame _load_model().
_load_model()


# ---------------------------------------------------------------------------
# Rutas Flask
# ---------------------------------------------------------------------------

@app.get("/ping")
def ping():
    """Healthcheck: SageMaker llama este endpoint para saber si el contenedor está listo."""
    # Reintentar carga si aún no está listo (SageMaker llama /ping varias veces al arrancar)
    if not _model_ready:
        _load_model()
    if _model_ready:
        return Response("OK\n", status=200, mimetype="text/plain")
    return Response("Model not ready\n", status=503, mimetype="text/plain")


@app.post("/invocations")
def invocations():
    """
    Punto de entrada de inferencia en tiempo real.
    SageMaker envía application/json con la lista de candidatos;
    devuelve application/json con lista de {producto, score}.
    """
    if not _model_ready:
        return jsonify({"error": "Modelo no disponible"}), 503

    content_type = request.content_type or ""
    if "application/json" not in content_type:
        return jsonify({"error": f"Content-Type no soportado: {content_type}"}), 415

    try:
        payload = request.get_json(force=True)
        if not isinstance(payload, list) or len(payload) == 0:
            return jsonify({"error": "El payload debe ser una lista no vacía de candidatos"}), 400

        df = pd.DataFrame(payload)

        required = {"usuario", "contexto", "producto", "categoria", "precio_usd"}
        missing = required - set(df.columns)
        if missing:
            return jsonify({"error": f"Columnas faltantes: {sorted(missing)}"}), 400

        df["usuario"] = df["usuario"].fillna("anonimo").astype(str)
        df["contexto"] = df["contexto"].astype(str)
        df["producto"] = df["producto"].astype(str)
        df["categoria"] = df["categoria"].astype(str)
        df["precio_usd"] = pd.to_numeric(df["precio_usd"], errors="coerce").fillna(0.0)

        scored = _inferencia.puntuar_candidatos(df, _artefacto, modo="candidato")
        result = scored[["producto", "score"]].to_dict(orient="records")
        return jsonify(result)

    except Exception as exc:
        logger.exception("Error en /invocations: %s", exc)
        return jsonify({"error": str(exc)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
