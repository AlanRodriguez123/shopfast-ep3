"""Persistencia SQLite compartida (WAL + busy_timeout) y transacciones atómicas."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List, Optional

from app.config import get_settings


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection(sqlite_path: Optional[str] = None, busy_timeout_ms: Optional[int] = None) -> sqlite3.Connection:
    settings = get_settings()
    db_path = Path(sqlite_path or settings.sqlite_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    timeout_ms = busy_timeout_ms if busy_timeout_ms is not None else settings.sqlite_busy_timeout_ms

    conn = sqlite3.connect(str(db_path), timeout=max(1.0, timeout_ms / 1000.0), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(f"PRAGMA busy_timeout={int(timeout_ms)};")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


def init_db(sqlite_path: Optional[str] = None) -> None:
    conn = get_connection(sqlite_path)
    try:
        conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sim_clock (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0,
                    current_s REAL NOT NULL DEFAULT 0.0,
                    updated_at TEXT NOT NULL
                );

                INSERT OR IGNORE INTO sim_clock (id, enabled, current_s, updated_at)
                VALUES (1, 0, 0.0, datetime('now'));

                CREATE TABLE IF NOT EXISTS inventory_state (
                    producto TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    unidades INTEGER NOT NULL,
                    activo INTEGER NOT NULL DEFAULT 1,
                    elegible INTEGER NOT NULL DEFAULT 1,
                    observado_s REAL NOT NULL,
                    fuente TEXT NOT NULL DEFAULT 'stock',
                    ultimo_evento_id TEXT NOT NULL,
                    actualizado_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS inventory_rejections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fuente TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    producto TEXT NOT NULL,
                    revision_recibida INTEGER,
                    revision_vigente INTEGER,
                    unidades_recibidas INTEGER,
                    motivo TEXT NOT NULL,
                    recepcion_s REAL,
                    hecho_s REAL,
                    registrado_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events_log (
                    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fuente TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    tipo TEXT NOT NULL,
                    producto TEXT,
                    usuario TEXT,
                    sesion TEXT,
                    categoria TEXT NOT NULL DEFAULT 'no_informada',
                    categoria_origen TEXT NOT NULL DEFAULT 'ausente',
                    revision INTEGER,
                    unidades INTEGER,
                    hecho_s REAL,
                    recepcion_s REAL,
                    fecha_hecho TEXT,
                    schema_version TEXT NOT NULL DEFAULT '1.0',
                    correlation_id TEXT,
                    entregas_totales INTEGER NOT NULL DEFAULT 1,
                    primera_recepcion_utc TEXT NOT NULL,
                    ultima_entrega_utc TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    UNIQUE(fuente, event_id)
                );

                CREATE TABLE IF NOT EXISTS deliveries_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fuente TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    redelivered INTEGER NOT NULL DEFAULT 0,
                    es_duplicado INTEGER NOT NULL DEFAULT 0,
                    estado_broker TEXT NOT NULL,
                    detalle TEXT,
                    registrado_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recommendation_traces (
                    request_id TEXT PRIMARY KEY,
                    usuario TEXT,
                    contexto TEXT NOT NULL,
                    superficie TEXT NOT NULL,
                    limite INTEGER NOT NULL,
                    version_modelo TEXT NOT NULL,
                    modo TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    productos_json TEXT NOT NULL,
                    resultados_json TEXT NOT NULL,
                    exclusiones_json TEXT NOT NULL,
                    latencia_ms REAL NOT NULL,
                    reloj_usado_s REAL NOT NULL,
                    creado_utc TEXT NOT NULL
                );
                """
            )
    finally:
        conn.close()


def get_effective_now(conn: sqlite3.Connection) -> tuple[float, bool]:
    """Devuelve (timestamp_o_segundos_logicos, es_reloj_logico)."""
    row = conn.execute("SELECT enabled, current_s FROM sim_clock WHERE id = 1").fetchone()
    if row and int(row["enabled"]) == 1:
        return float(row["current_s"]), True
    return time.time(), False


def set_logical_clock(enabled: bool, current_s: float = 0.0, sqlite_path: Optional[str] = None) -> Dict[str, Any]:
    conn = get_connection(sqlite_path)
    try:
        with transaction(conn):
            conn.execute(
                "UPDATE sim_clock SET enabled = ?, current_s = ?, updated_at = ? WHERE id = 1",
                (1 if enabled else 0, float(current_s), utc_now_iso()),
            )
        return {"enabled": enabled, "current_s": float(current_s)}
    finally:
        conn.close()


def reset_simulation_state(enable_logical_clock: bool = True, current_s: float = 0.0, sqlite_path: Optional[str] = None) -> None:
    conn = get_connection(sqlite_path)
    try:
        with transaction(conn):
            conn.execute("DELETE FROM inventory_state;")
            conn.execute("DELETE FROM inventory_rejections;")
            conn.execute("DELETE FROM events_log;")
            conn.execute("DELETE FROM deliveries_log;")
            conn.execute("DELETE FROM recommendation_traces;")
            conn.execute(
                "UPDATE sim_clock SET enabled = ?, current_s = ?, updated_at = ? WHERE id = 1",
                (1 if enable_logical_clock else 0, float(current_s), utc_now_iso()),
            )
    finally:
        conn.close()


def seed_demo_inventory(productos: List[str], sqlite_path: Optional[str] = None, force: bool = False) -> int:
    """Inicializa inventario simulado de demostración solo si está vacío o si force=True."""
    conn = get_connection(sqlite_path)
    try:
        with transaction(conn):
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM inventory_state").fetchone()
            if count_row and int(count_row["cnt"]) > 0 and not force:
                return 0
            now_s, _ = get_effective_now(conn)
            now_iso = utc_now_iso()
            inserted = 0
            for idx, prod in enumerate(productos, start=1):
                # Dejar P17 agotado solo si se solicita en simulación; en semilla demo todos activos excepto ejemplo
                unidades = 0 if prod == "P999" else (5 + (idx % 20))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO inventory_state
                    (producto, revision, unidades, activo, elegible, observado_s, fuente, ultimo_evento_id, actualizado_utc)
                    VALUES (?, ?, ?, 1, 1, ?, 'seed_simulado', ?, ?)
                    """,
                    (str(prod), 1, unidades, now_s, f"seed-{prod}", now_iso),
                )
                inserted += 1
            return inserted
    finally:
        conn.close()


def apply_event_atomic(
    payload: Dict[str, Any],
    catalog_categories: Dict[str, str],
    redelivered: bool = False,
    sqlite_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Aplica un evento del broker dentro de una única transacción SQLite:
    - Registra la entrega física en deliveries_log.
    - Deduplica lógicamente mediante UNIQUE(fuente, event_id) en events_log.
    - Si es nuevo y es de fuente 'stock', valida revisión por producto (no sobrescribir con revisión tardía).
    - Nunca renueva vigencia ante una reentrega del broker.
    """
    fuente = str(payload.get("fuente", "")).strip()
    event_id = str(payload.get("id", "")).strip()
    tipo = str(payload.get("tipo") or fuente).strip()
    producto = str(payload.get("producto")).strip() if payload.get("producto") else None

    if not fuente or not event_id:
        raise ValueError("Evento inválido: fuente e id son obligatorios")

    raw_cat = payload.get("categoria")
    if raw_cat and str(raw_cat).strip():
        categoria = str(raw_cat).strip()
        categoria_origen = "evento"
    elif producto and producto in catalog_categories:
        # Enriquecer desde catálogo autorizado, marcando explícitamente su origen
        categoria = catalog_categories[producto]
        categoria_origen = "catalogo_autorizado"
    else:
        categoria = "no_informada"
        categoria_origen = "ausente"

    now_iso = utc_now_iso()
    conn = get_connection(sqlite_path)
    try:
        with transaction(conn):
            effective_now, is_logical = get_effective_now(conn)
            hecho_s = payload.get("hecho_s")
            if hecho_s is None:
                hecho_s = effective_now
            else:
                hecho_s = float(hecho_s)

            recepcion_s = payload.get("recepcion_s")
            if recepcion_s is not None:
                recepcion_s = float(recepcion_s)
            elif is_logical:
                recepcion_s = effective_now

            revision = int(payload["revision"]) if payload.get("revision") is not None else None
            unidades = int(payload["unidades"]) if payload.get("unidades") is not None else None

            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO events_log (
                    fuente, event_id, tipo, producto, usuario, sesion,
                    categoria, categoria_origen, revision, unidades,
                    hecho_s, recepcion_s, fecha_hecho, schema_version,
                    correlation_id, entregas_totales, primera_recepcion_utc,
                    ultima_entrega_utc, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    fuente,
                    event_id,
                    tipo,
                    producto,
                    payload.get("usuario"),
                    payload.get("sesion"),
                    categoria,
                    categoria_origen,
                    revision,
                    unidades,
                    hecho_s,
                    recepcion_s,
                    payload.get("fecha_hecho"),
                    str(payload.get("schema_version", "1.0")),
                    payload.get("correlation_id"),
                    now_iso,
                    now_iso,
                    json.dumps(payload, ensure_ascii=False),
                ),
            )

            es_nuevo = cursor.rowcount == 1
            estado_stock = "no_aplica"

            if not es_nuevo:
                conn.execute(
                    """
                    UPDATE events_log
                    SET entregas_totales = entregas_totales + 1,
                        ultima_entrega_utc = ?
                    WHERE fuente = ? AND event_id = ?
                    """,
                    (now_iso, fuente, event_id),
                )
                conn.execute(
                    """
                    INSERT INTO deliveries_log (fuente, event_id, redelivered, es_duplicado, estado_broker, detalle, registrado_utc)
                    VALUES (?, ?, ?, 1, 'persistido_deduplicado', 'Entrega repetida ignorada en efecto lógico', ?)
                    """,
                    (fuente, event_id, 1 if redelivered else 0, now_iso),
                )
                return {
                    "fuente": fuente,
                    "id": event_id,
                    "es_nuevo": False,
                    "es_duplicado": True,
                    "estado_stock": "deduplicado",
                    "categoria": categoria,
                    "categoria_origen": categoria_origen,
                }

            # Evento lógico nuevo: aplicar efecto si corresponde a inventario
            if fuente == "stock" and producto:
                if revision is None or unidades is None:
                    raise ValueError("Evento de stock requiere revision y unidades")
                activo = 1 if payload.get("activo", True) else 0
                elegible = 1 if payload.get("elegible", True) else 0
                current_inv = conn.execute(
                    "SELECT revision, unidades FROM inventory_state WHERE producto = ?",
                    (producto,),
                ).fetchone()

                if current_inv is not None and int(current_inv["revision"]) >= revision:
                    estado_stock = "rechazado_revision_tardia"
                    conn.execute(
                        """
                        INSERT INTO inventory_rejections
                        (fuente, event_id, producto, revision_recibida, revision_vigente, unidades_recibidas, motivo, recepcion_s, hecho_s, registrado_utc)
                        VALUES (?, ?, ?, ?, ?, ?, 'revision_tardia', ?, ?, ?)
                        """,
                        (
                            fuente,
                            event_id,
                            producto,
                            revision,
                            int(current_inv["revision"]),
                            unidades,
                            recepcion_s,
                            hecho_s,
                            now_iso,
                        ),
                    )
                else:
                    estado_stock = "actualizado"
                    conn.execute(
                        """
                        INSERT INTO inventory_state
                        (producto, revision, unidades, activo, elegible, observado_s, fuente, ultimo_evento_id, actualizado_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(producto) DO UPDATE SET
                            revision = excluded.revision,
                            unidades = excluded.unidades,
                            activo = excluded.activo,
                            elegible = excluded.elegible,
                            observado_s = excluded.observado_s,
                            fuente = excluded.fuente,
                            ultimo_evento_id = excluded.ultimo_evento_id,
                            actualizado_utc = excluded.actualizado_utc
                        """,
                        (producto, revision, unidades, activo, elegible, hecho_s, fuente, event_id, now_iso),
                    )

            conn.execute(
                """
                INSERT INTO deliveries_log (fuente, event_id, redelivered, es_duplicado, estado_broker, detalle, registrado_utc)
                VALUES (?, ?, ?, 0, 'persistido_nuevo', ?, ?)
                """,
                (fuente, event_id, 1 if redelivered else 0, f"Efecto único aplicado ({estado_stock})", now_iso),
            )
            return {
                "fuente": fuente,
                "id": event_id,
                "es_nuevo": True,
                "es_duplicado": False,
                "estado_stock": estado_stock,
                "categoria": categoria,
                "categoria_origen": categoria_origen,
            }
    finally:
        conn.close()


def save_recommendation_trace(trace: Dict[str, Any], sqlite_path: Optional[str] = None) -> None:
    conn = get_connection(sqlite_path)
    try:
        with transaction(conn):
            conn.execute(
                """
                INSERT OR REPLACE INTO recommendation_traces (
                    request_id, usuario, contexto, superficie, limite,
                    version_modelo, modo, backend, productos_json,
                    resultados_json, exclusiones_json, latencia_ms,
                    reloj_usado_s, creado_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace["request_id"],
                    trace.get("usuario"),
                    trace["contexto"],
                    trace["superficie"],
                    int(trace["limite"]),
                    trace["version_modelo"],
                    trace["modo"],
                    trace["backend"],
                    json.dumps(trace["productos"], ensure_ascii=False),
                    json.dumps(trace["resultados"], ensure_ascii=False),
                    json.dumps(trace["exclusiones"], ensure_ascii=False),
                    float(trace["latencia_ms"]),
                    float(trace["reloj_usado_s"]),
                    utc_now_iso(),
                ),
            )
    finally:
        conn.close()
