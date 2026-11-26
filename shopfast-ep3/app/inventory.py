"""Adaptador comercial de inventario (simulado de solo lectura para la API)."""

from __future__ import annotations

from collections import deque
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

from app.config import get_settings
from app.db import get_connection, get_effective_now


class InventoryQuotaExceeded(RuntimeError):
    pass


class InventoryTimeoutError(TimeoutError):
    pass


class SimulatedCommercialInventoryAdapter:
    """
    Adaptador de solo lectura para consultar inventario autorizado.
    Respeta lotes de hasta 500 productos, cuota configurable (25 solicitudes/s por defecto)
    y vigencia máxima de 300 s desde la observación original.
    """

    def __init__(self, quota_rps: Optional[int] = None, batch_size: Optional[int] = None, ttl_seconds: Optional[int] = None):
        settings = get_settings()
        self.adapter_mode = settings.inventory_adapter_mode
        self.quota_rps = quota_rps if quota_rps is not None else settings.inventory_quota_rps
        self.batch_size = min(500, batch_size if batch_size is not None else settings.inventory_batch_size)
        self.ttl_seconds = ttl_seconds if ttl_seconds is not None else settings.inventory_ttl_seconds
        self._call_timestamps: Deque[float] = deque()
        self._lock = threading.Lock()

    def _consume_quota(self) -> None:
        now = time.monotonic()
        with self._lock:
            while self._call_timestamps and self._call_timestamps[0] < now - 1.0:
                self._call_timestamps.popleft()
            if len(self._call_timestamps) >= self.quota_rps:
                raise InventoryQuotaExceeded(
                    f"Cuota de inventario excedida ({self.quota_rps} solicitudes/s)."
                )
            self._call_timestamps.append(now)

    def fetch_batch(
        self,
        product_ids: List[str],
        sqlite_path: Optional[str] = None,
        simulate_timeout: bool = False,
        omit_products: Optional[List[str]] = None,
    ) -> Tuple[Dict[str, Dict[str, Any]], float, bool]:
        """
        Consulta inventario en lotes <= 500.
        Si simulate_timeout=True, simula falla/timeout del servicio de inventario (T12).
        Si omit_products se indica, simula una respuesta parcial que omite ciertos IDs (T04).
        """
        if simulate_timeout:
            raise InventoryTimeoutError("Timeout simulado en el servicio comercial de inventario.")

        omitted = set(omit_products or [])
        states: Dict[str, Dict[str, Any]] = {}
        conn = get_connection(sqlite_path)
        try:
            now_s, is_logical = get_effective_now(conn)
            for i in range(0, len(product_ids), self.batch_size):
                self._consume_quota()
                chunk = [str(p) for p in product_ids[i : i + self.batch_size] if str(p) not in omitted]
                if not chunk:
                    continue
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT producto, revision, unidades, activo, elegible, observado_s, fuente, ultimo_evento_id
                    FROM inventory_state
                    WHERE producto IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    states[str(row["producto"])] = {
                        "producto": str(row["producto"]),
                        "revision": int(row["revision"]),
                        "unidades": int(row["unidades"]),
                        "activo": bool(row["activo"]),
                        "elegible": bool(row["elegible"]),
                        "observado_s": float(row["observado_s"]),
                        "fuente": str(row["fuente"]),
                        "ultimo_evento_id": str(row["ultimo_evento_id"]),
                    }
            return states, now_s, is_logical
        finally:
            conn.close()

    def filter_candidates(
        self,
        ranked_df,
        sqlite_path: Optional[str] = None,
        simulate_timeout: bool = False,
        omit_products: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Evalúa cada candidato ordenado y excluye cualquier producto sin respaldo vigente:
        desconocido (o ausente en respuesta parcial), inactivo, no_elegible, stock_cero, vencido (>300 s).
        """
        product_ids = [str(p) for p in ranked_df["producto"].tolist()]
        states, now_s, is_logical = self.fetch_batch(
            product_ids,
            sqlite_path=sqlite_path,
            simulate_timeout=simulate_timeout,
            omit_products=omit_products,
        )

        eligible_rows: List[Dict[str, Any]] = []
        exclusion_counts: Dict[str, int] = {
            "desconocido": 0,
            "inactivo": 0,
            "no_elegible": 0,
            "stock_cero": 0,
            "vencido": 0,
        }
        exclusion_details: List[Dict[str, Any]] = []

        for _, row in ranked_df.iterrows():
            prod = str(row["producto"])
            score = float(row["score"])
            state = states.get(prod)
            reason = None
            edad_s = None

            if state is None:
                reason = "desconocido"
            else:
                edad_s = max(0.0, now_s - state["observado_s"])
                if not state["activo"]:
                    reason = "inactivo"
                elif not state["elegible"]:
                    reason = "no_elegible"
                elif state["unidades"] <= 0:
                    reason = "stock_cero"
                elif edad_s > self.ttl_seconds:
                    reason = "vencido"

            if reason is not None:
                exclusion_counts[reason] += 1
                if len(exclusion_details) < 25:
                    exclusion_details.append(
                        {
                            "producto": prod,
                            "score": round(score, 6),
                            "motivo": reason,
                            "revision": state["revision"] if state else None,
                            "unidades": state["unidades"] if state else None,
                            "edad_s": round(edad_s, 3) if edad_s is not None else None,
                        }
                    )
                continue

            eligible_rows.append(
                {
                    "producto": prod,
                    "score": score,
                    "categoria": str(row["categoria"]),
                    "precio_usd": float(row["precio_usd"]),
                    "stock_unidades": state["unidades"],
                    "stock_revision": state["revision"],
                    "stock_edad_s": round(edad_s, 3),
                }
            )

        return {
            "eligible": eligible_rows,
            "exclusion_counts": exclusion_counts,
            "exclusion_details": exclusion_details,
            "reloj_usado_s": now_s,
            "reloj_logico": is_logical,
            "adaptador_modo": self.adapter_mode,
        }
