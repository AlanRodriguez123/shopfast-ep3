"""API REST FastAPI para ShopFast EP3: recomendaciones, ingesta de eventos, trazabilidad y dashboard."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Dict, List, Literal, Optional
import uuid

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from prometheus_fastapi_instrumentator import Instrumentator

from app.broker import check_broker_health, get_management_queue_details, publish_event
from app.config import BASE_DIR, get_settings
from app.db import (
    get_connection,
    get_effective_now,
    init_db,
    reset_simulation_state,
    save_recommendation_trace,
    seed_demo_inventory,
    set_logical_clock,
)
from app.inference import InferenceEngine, emit_cloudwatch_metric
from app.inventory import InventoryQuotaExceeded, InventoryTimeoutError, SimulatedCommercialInventoryAdapter
from app.security import assert_no_pii, configured_roles, require_role, verify_api_auth


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] api: %(message)s",
)
logger = logging.getLogger("shopfast.api")


class AppState:
    engine: Optional[InferenceEngine] = None
    inventory: Optional[SimulatedCommercialInventoryAdapter] = None


app_state = AppState()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configured_roles()
    init_db()
    app_state.engine = InferenceEngine()
    app_state.inventory = SimulatedCommercialInventoryAdapter()
    if settings.seed_demo_inventory:
        inserted = seed_demo_inventory(app_state.engine.catalog_df["producto"].tolist(), force=False)
        if inserted:
            logger.info("Inventario simulado de demostración inicializado (%s productos).", inserted)
    logger.info(
        "API iniciada | modelo=%s | backend=%s | adaptador=%s",
        app_state.engine.active_version,
        app_state.engine.backend,
        settings.inventory_adapter_mode,
    )
    yield


app = FastAPI(
    title="ShopFast EP3 - API de Recomendaciones e Ingesta de Eventos",
    version="1.0.0",
    description=(
        "Prototipo operativo ShopFast EP3. Integra el modelo entrenado (shopfast-lr-1.0), "
        "filtro de inventario con vigencia de 300 s, adaptador configurable SageMaker, "
        "ingesta asíncrona vía RabbitMQ y persistencia SQLite idempotente."
    ),
    lifespan=lifespan,
)

Instrumentator().instrument(app).expose(app, endpoint="/metrics")

# ---------------------------------------------------------------------------
# Modelos de contrato OpenAPI
# ---------------------------------------------------------------------------


class RecommendationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    usuario: Optional[str] = Field(default=None, description="ID seudonimizado del usuario (o null para sesión anónima/cold-start)")
    contexto: str = Field(..., min_length=1, max_length=64, description="Contexto o categoría de visita (ej. movil, audio, video, redes)")
    superficie: Literal["inicio", "ficha", "checkout", "categoria"] = Field(default="inicio", description="Superficie comercial de exposición")
    limite: int = Field(default=10, ge=1, le=10, description="Cantidad máxima de recomendaciones (1 a 10)")
    modelo_version: Optional[str] = Field(default=None, description="Versión solicitada (opcional; si es incompatible activa fallback seguro)")
    request_id: Optional[str] = Field(default=None, description="ID de correlación opcional; se genera UUID si se omite")
    simular_fallo_inferencia: bool = Field(default=False, description="Solo para pruebas de resiliencia: fuerza fallback a baseline")
    simular_timeout_inventario: bool = Field(default=False, description="Solo para pruebas T12: simula timeout del servicio de inventario")
    omitir_productos_inventario: Optional[List[str]] = Field(default=None, description="Solo para pruebas T04: simula omisión parcial en respuesta de inventario")


class RecommendationItem(BaseModel):
    producto: str
    score: float
    ranking: int
    categoria: str
    precio_usd: float
    stock_unidades: int
    stock_revision: int
    stock_edad_s: float


class RecommendationResponse(BaseModel):
    request_id: str
    version_modelo: str
    modo: Literal["personalizado", "alternativo", "vacio"]
    backend_inferencia: str
    politica_cold_start: str
    superficie: str
    productos: List[str]
    resultados: List[RecommendationItem]
    exclusiones: Dict[str, int]
    detalle_exclusiones: List[Dict[str, Any]]
    adaptador_inventario: str
    reloj_usado_s: float
    reloj_logico: bool
    latencia_ms: float
    nota_checkout: str = "no_bloqueante"
    motivo_fallback: Optional[str] = None


class EventIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fuente: Literal["web", "app", "stock", "consulta"] = Field(..., description="Origen autorizado del evento")
    id: str = Field(..., min_length=1, max_length=128, description="Identificador único del evento en su fuente")
    tipo: str = Field(..., min_length=1, max_length=64, description="Tipo de evento (clic, impresion, compra, stock, inicio)")
    fecha_hecho: Optional[str] = Field(default=None, description="Timestamp ISO-8601 UTC original del hecho")
    hecho_s: Optional[float] = Field(default=None, description="Segundos lógicos originales del hecho (para replay del incidente)")
    recepcion_s: Optional[float] = Field(default=None, description="Segundos lógicos de recepción (informativo)")
    producto: Optional[str] = Field(default=None, description="ID string del producto (requerido para web/app/stock)")
    usuario: Optional[str] = Field(default=None, description="ID seudonimizado del usuario")
    sesion: Optional[str] = Field(default=None, description="ID seudonimizado de sesión")
    categoria: Optional[str] = Field(default=None, description="Categoría informada; si falta, se trata explícitamente")
    revision: Optional[int] = Field(default=None, ge=0, description="Revisión por producto (requerida para fuente=stock)")
    unidades: Optional[int] = Field(default=None, ge=0, description="Unidades disponibles (requeridas para fuente=stock)")
    activo: bool = Field(default=True)
    elegible: bool = Field(default=True)
    schema_version: str = Field(default="1.0")
    correlation_id: Optional[str] = Field(default=None, description="ID de correlación con request_id")
    simular_caida_antes_ack: bool = Field(default=False, description="Solo prueba T06: el worker cae tras commit y antes de ACK")

    @model_validator(mode="after")
    def validate_domain_rules(self) -> "EventIngestRequest":
        if self.fuente in {"web", "app", "stock"} and not self.producto:
            raise ValueError(f"producto es obligatorio para fuente='{self.fuente}'")
        if self.fuente == "stock" and (self.revision is None or self.unidades is None):
            raise ValueError("revision y unidades son obligatorios para fuente='stock'")
        if self.fuente in {"web", "app"} and not (self.usuario or self.sesion):
            raise ValueError("usuario o sesion seudonimizada es obligatorio para eventos web/app")
        return self


class EventIngestResponse(BaseModel):
    estado: Literal["confirmado_por_broker"]
    fuente: str
    id: str
    schema_version: str
    correlation_id: Optional[str]
    cola: str
    recibido_utc: str


class LogicalClockRequest(BaseModel):
    enabled: bool
    current_s: float = Field(default=0.0, ge=0.0)


class ModelVersionRequest(BaseModel):
    version: str


# ---------------------------------------------------------------------------
# Rutas de salud y observabilidad básica
# ---------------------------------------------------------------------------


@app.get("/health", tags=["Salud"])
def health() -> Dict[str, Any]:
    settings = get_settings()
    db_ok = False
    db_info: Dict[str, Any] = {}
    try:
        conn = get_connection()
        now_s, is_logical = get_effective_now(conn)
        journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        conn.close()
        db_ok = True
        db_info = {"status": "up", "journal_mode": journal, "reloj_s": now_s, "reloj_logico": is_logical}
    except Exception as exc:
        db_info = {"status": "down", "error": str(exc)}

    broker_info = check_broker_health()
    model_loaded = app_state.engine is not None

    return {
        "status": "ok" if (db_ok and model_loaded) else "degraded",
        "modelo": {
            "cargado": model_loaded,
            "version_activa": app_state.engine.active_version if app_state.engine else None,
            "version_previa": app_state.engine.previous_version if app_state.engine else None,
            "backend": app_state.engine.backend if app_state.engine else None,
            "sagemaker_endpoint_configurado": bool(settings.sagemaker_endpoint_name.strip()),
        },
        "almacenamiento": db_info,
        "broker": broker_info,
        "adaptador_inventario": settings.inventory_adapter_mode,
        "tls_puerto_habilitado": settings.tls_enabled,
        "aws_nota": (
            "Endpoint SageMaker configurado"
            if settings.sagemaker_endpoint_name.strip()
            else "Contingencia local activa (sin cuenta/permisos AWS SageMaker configurados)"
        ),
    }


@app.get("/ready", tags=["Salud"])
def readiness() -> Dict[str, Any]:
    h = health()
    if not h["modelo"]["cargado"] or h["almacenamiento"].get("status") != "up":
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=h)
    return {"ready": True, "details": h}


# ---------------------------------------------------------------------------
# Ruta síncrona de recomendaciones
# ---------------------------------------------------------------------------


@app.post("/v1/recommendations", response_model=RecommendationResponse, tags=["Recomendaciones"])
def recommend(req: RecommendationRequest, _auth: str = Depends(verify_api_auth)):
    require_role(_auth, "operator", "admin")
    if (req.modelo_version is not None or req.simular_fallo_inferencia
            or req.simular_timeout_inventario or req.omitir_productos_inventario is not None):
        require_role(_auth, "admin")
    assert_no_pii(req.model_dump())
    if app_state.engine is None or app_state.inventory is None:
        raise HTTPException(status_code=503, detail="Servicio inicializándose.")

    started = time.perf_counter()
    request_id = req.request_id or f"req-{uuid.uuid4().hex[:12]}"

    scoring = app_state.engine.score_catalog(
        usuario=req.usuario,
        contexto=req.contexto,
        requested_version=req.modelo_version,
        simulate_failure=req.simular_fallo_inferencia,
    )

    try:
        filtered = app_state.inventory.filter_candidates(
            ranked_df=scoring["ranked_df"],
            simulate_timeout=req.simular_timeout_inventario,
            omit_products=req.omitir_productos_inventario,
        )
    except (InventoryTimeoutError, InventoryQuotaExceeded) as exc:
        # Ante falla/timeout de inventario, nunca recomendar sin respaldo vigente -> respuesta vacía segura
        lat_ms = round((time.perf_counter() - started) * 1000, 3)
        conn = get_connection()
        now_s, is_logical = get_effective_now(conn)
        conn.close()
        resp_payload = RecommendationResponse(
            request_id=request_id,
            version_modelo=scoring["version_modelo"],
            modo="vacio",
            backend_inferencia=scoring["backend"],
            politica_cold_start=scoring["politica_cold_start"],
            superficie=req.superficie,
            productos=[],
            resultados=[],
            exclusiones={"error_inventario": len(scoring["ranked_df"])},
            detalle_exclusiones=[{"motivo": "inventario_no_disponible", "detalle": str(exc)}],
            adaptador_inventario=app_state.inventory.adapter_mode,
            reloj_usado_s=now_s,
            reloj_logico=is_logical,
            latencia_ms=lat_ms,
            motivo_fallback=f"inventario_no_verificable:{type(exc).__name__}",
        )
        save_recommendation_trace(
            {
                "request_id": request_id,
                "usuario": req.usuario,
                "contexto": req.contexto,
                "superficie": req.superficie,
                "limite": req.limite,
                "version_modelo": scoring["version_modelo"],
                "modo": "vacio",
                "backend": scoring["backend"],
                "productos": [],
                "resultados": [],
                "exclusiones": resp_payload.exclusiones,
                "latencia_ms": lat_ms,
                "reloj_usado_s": now_s,
            }
        )
        return resp_payload

    eligible_top = filtered["eligible"][: req.limite]
    resultados = [
        RecommendationItem(
            producto=str(item["producto"]),
            score=round(float(item["score"]), 6),
            ranking=idx,
            categoria=item["categoria"],
            precio_usd=item["precio_usd"],
            stock_unidades=item["stock_unidades"],
            stock_revision=item["stock_revision"],
            stock_edad_s=item["stock_edad_s"],
        )
        for idx, item in enumerate(eligible_top, start=1)
    ]
    productos_ids = [r.producto for r in resultados]

    if not productos_ids:
        modo_final: Literal["personalizado", "alternativo", "vacio"] = "vacio"
    else:
        modo_final = scoring["modo_inferencia"]

    lat_ms = round((time.perf_counter() - started) * 1000, 3)

    save_recommendation_trace(
        {
            "request_id": request_id,
            "usuario": req.usuario,
            "contexto": req.contexto,
            "superficie": req.superficie,
            "limite": req.limite,
            "version_modelo": scoring["version_modelo"],
            "modo": modo_final,
            "backend": scoring["backend"],
            "productos": productos_ids,
            "resultados": [r.model_dump() for r in resultados],
            "exclusiones": filtered["exclusion_counts"],
            "latencia_ms": lat_ms,
            "reloj_usado_s": filtered["reloj_usado_s"],
        }
    )

    emit_cloudwatch_metric("RecommendationLatencyMs", lat_ms, "Milliseconds")
    logger.info(
        "RECOMMEND | request_id=%s version=%s modo=%s count=%s exclusiones=%s lat_ms=%.2f",
        request_id,
        scoring["version_modelo"],
        modo_final,
        len(productos_ids),
        filtered["exclusion_counts"],
        lat_ms,
    )

    return RecommendationResponse(
        request_id=request_id,
        version_modelo=scoring["version_modelo"],
        modo=modo_final,
        backend_inferencia=scoring["backend"],
        politica_cold_start=scoring["politica_cold_start"],
        superficie=req.superficie,
        productos=productos_ids,
        resultados=resultados,
        exclusiones=filtered["exclusion_counts"],
        detalle_exclusiones=filtered["exclusion_details"],
        adaptador_inventario=filtered["adaptador_modo"],
        reloj_usado_s=filtered["reloj_usado_s"],
        reloj_logico=filtered["reloj_logico"],
        latencia_ms=lat_ms,
        motivo_fallback=scoring["fallback_reason"],
    )


# ---------------------------------------------------------------------------
# Ruta asíncrona de ingesta de eventos vía RabbitMQ
# ---------------------------------------------------------------------------


@app.post("/v1/events", response_model=EventIngestResponse, status_code=status.HTTP_202_ACCEPTED, tags=["Eventos"])
def ingest_event(req: EventIngestRequest, _auth: str = Depends(verify_api_auth)):
    require_role(_auth, "operator", "admin")
    if (req.fuente not in {"web", "app"} or req.simular_caida_antes_ack
            or req.tipo not in {"clic", "impresion", "compra", "inicio", "busqueda", "carrito"}
            or req.hecho_s is not None or req.recepcion_s is not None
            or req.revision is not None or req.unidades is not None):
        require_role(_auth, "admin")
    raw = req.model_dump()
    assert_no_pii(raw)
    settings = get_settings()

    if not raw.get("fecha_hecho"):
        raw["fecha_hecho"] = datetime.now(timezone.utc).isoformat()

    try:
        publish_event(raw)
    except Exception as exc:
        logger.error("Error publicando evento en RabbitMQ (%s, %s): %s", req.fuente, req.id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Broker RabbitMQ no confirmó el evento: {type(exc).__name__}",
        )

    logger.info(
        "EVENT_CONFIRMED_BROKER | fuente=%s id=%s tipo=%s producto=%s corr=%s",
        req.fuente,
        req.id,
        req.tipo,
        req.producto,
        req.correlation_id,
    )
    return EventIngestResponse(
        estado="confirmado_por_broker",
        fuente=req.fuente,
        id=req.id,
        schema_version=req.schema_version,
        correlation_id=req.correlation_id,
        cola=settings.rabbitmq_queue,
        recibido_utc=datetime.now(timezone.utc).isoformat(),
    )


# ---------------------------------------------------------------------------
# Consultas de estado persistido, trazas y administración controlada
# ---------------------------------------------------------------------------


@app.get("/v1/auth/me", tags=["Seguridad"])
def auth_me(_auth: str = Depends(verify_api_auth)) -> Dict[str, str]:
    return {"role": _auth}


@app.get("/v1/traces/{request_id}", tags=["Observabilidad"])
def get_trace(request_id: str, _auth: str = Depends(verify_api_auth)) -> Dict[str, Any]:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM recommendation_traces WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"Traza '{request_id}' no encontrada.")
        return {
            "request_id": row["request_id"],
            "usuario": row["usuario"],
            "contexto": row["contexto"],
            "superficie": row["superficie"],
            "limite": row["limite"],
            "version_modelo": row["version_modelo"],
            "modo": row["modo"],
            "backend": row["backend"],
            "productos": json.loads(row["productos_json"]),
            "resultados": json.loads(row["resultados_json"]),
            "exclusiones": json.loads(row["exclusiones_json"]),
            "latencia_ms": row["latencia_ms"],
            "reloj_usado_s": row["reloj_usado_s"],
            "creado_utc": row["creado_utc"],
        }
    finally:
        conn.close()


@app.get("/v1/state", tags=["Observabilidad"])
def get_persisted_state(
    limit: int = Query(default=30, ge=1, le=200),
    _auth: str = Depends(verify_api_auth),
) -> Dict[str, Any]:
    conn = get_connection()
    try:
        now_s, is_logical = get_effective_now(conn)
        inv_rows = conn.execute(
            "SELECT * FROM inventory_state ORDER BY producto ASC LIMIT ?",
            (limit,),
        ).fetchall()
        events_rows = conn.execute(
            "SELECT row_id, fuente, event_id, tipo, producto, usuario, sesion, categoria, categoria_origen, revision, unidades, hecho_s, recepcion_s, correlation_id, entregas_totales, primera_recepcion_utc, ultima_entrega_utc FROM events_log ORDER BY row_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        deliveries_rows = conn.execute(
            "SELECT * FROM deliveries_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        rejections_rows = conn.execute(
            "SELECT * FROM inventory_rejections ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        traces_rows = conn.execute(
            "SELECT request_id, usuario, contexto, superficie, version_modelo, modo, backend, productos_json, exclusiones_json, latencia_ms, reloj_usado_s, creado_utc FROM recommendation_traces ORDER BY creado_utc DESC LIMIT ?",
            (limit,),
        ).fetchall()

        totals = conn.execute(
            """
            SELECT
                COUNT(*) AS eventos_unicos,
                COALESCE(SUM(entregas_totales), 0) AS entregas_totales
            FROM events_log
            """
        ).fetchone()
        mode_counts = conn.execute(
            "SELECT modo, COUNT(*) AS cnt FROM recommendation_traces GROUP BY modo"
        ).fetchall()
        lat_rows = conn.execute(
            "SELECT latencia_ms FROM recommendation_traces ORDER BY latencia_ms ASC"
        ).fetchall()
    finally:
        conn.close()

    latencies = [float(r["latencia_ms"]) for r in lat_rows]
    p50 = latencies[len(latencies) // 2] if latencies else 0.0
    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0.0

    ttl = get_settings().inventory_ttl_seconds
    inventory_list = []
    for r in inv_rows:
        edad_s = max(0.0, now_s - float(r["observado_s"]))
        inventory_list.append(
            {
                "producto": r["producto"],
                "revision": r["revision"],
                "unidades": r["unidades"],
                "activo": bool(r["activo"]),
                "elegible": bool(r["elegible"]),
                "observado_s": r["observado_s"],
                "edad_s": round(edad_s, 3),
                "vigente": bool(r["activo"] and r["elegible"] and r["unidades"] > 0 and edad_s <= ttl),
                "ultimo_evento_id": r["ultimo_evento_id"],
            }
        )

    return {
        "reloj": {"ahora_s": now_s, "logico": is_logical, "ttl_segundos": ttl},
        "metricas": {
            "eventos_unicos": int(totals["eventos_unicos"]) if totals else 0,
            "entregas_totales": int(totals["entregas_totales"]) if totals else 0,
            "modos_recomendacion": {r["modo"]: r["cnt"] for r in mode_counts},
            "total_recomendaciones": len(latencies),
            "p50_ms": round(p50, 3),
            "p95_ms": round(p95, 3),
        },
        "broker": {
            "amqp": check_broker_health(),
            "management_queues": get_management_queue_details(),
        },
        "inventario": inventory_list,
        "rechazos_inventario": [dict(r) for r in rejections_rows],
        "eventos": [dict(r) for r in events_rows],
        "entregas": [dict(r) for r in deliveries_rows],
        "trazas": [
            {
                **dict(r),
                "productos": json.loads(r["productos_json"]),
                "exclusiones": json.loads(r["exclusiones_json"]),
            }
            for r in traces_rows
        ],
    }


@app.post("/v1/model/version", tags=["Administración"])
def switch_model_version(req: ModelVersionRequest, _auth: str = Depends(verify_api_auth)) -> Dict[str, Any]:
    require_role(_auth, "admin")
    if app_state.engine is None:
        raise HTTPException(status_code=503, detail="Motor no inicializado.")
    try:
        active = app_state.engine.switch_version(req.version)
        return {"version_activa": active}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/v1/simulation/clock", tags=["Simulación Incidente"])
def update_clock(req: LogicalClockRequest, _auth: str = Depends(verify_api_auth)) -> Dict[str, Any]:
    require_role(_auth, "admin")
    return set_logical_clock(enabled=req.enabled, current_s=req.current_s)


@app.post("/v1/simulation/reset", tags=["Simulación Incidente"])
def reset_simulation(
    enable_logical_clock: bool = True,
    current_s: float = 0.0,
    _auth: str = Depends(verify_api_auth),
) -> Dict[str, Any]:
    require_role(_auth, "admin")
    reset_simulation_state(enable_logical_clock=enable_logical_clock, current_s=current_s)
    return {"status": "reset_ok", "logical_clock": enable_logical_clock, "current_s": current_s}


@app.post("/v1/simulation/seed", tags=["Simulación Incidente"])
def seed_inventory(_auth: str = Depends(verify_api_auth)) -> Dict[str, Any]:
    require_role(_auth, "admin")
    if app_state.engine is None:
        raise HTTPException(status_code=503, detail="Motor no inicializado.")
    set_logical_clock(enabled=False, current_s=0.0)
    count = seed_demo_inventory(app_state.engine.catalog_df["producto"].tolist(), force=True)
    return {"status": "seeded", "productos": count, "adaptador": get_settings().inventory_adapter_mode}


# ---------------------------------------------------------------------------
# Dashboard HTML interactivo servido por FastAPI
# ---------------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> HTMLResponse:
    html_path = BASE_DIR / "app" / "static" / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))
