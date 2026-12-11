"""Pruebas unitarias de contrato del modelo, reglas de inventario, deduplicación, seguridad y fallback."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient
import pandas as pd
import pytest

from app.config import BASE_DIR
from app.db import apply_event_atomic, get_connection, init_db, reset_simulation_state, seed_demo_inventory, set_logical_clock
from app.inference import InferenceEngine
from app.inventory import SimulatedCommercialInventoryAdapter
from app.main import app


import secrets


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_shopfast.db")
    monkeypatch.setenv("SQLITE_PATH", db_file)
    monkeypatch.setenv("SEED_DEMO_INVENTORY", "false")
    init_db(db_file)
    return db_file


def test_model_parity_with_ejemplo_inferencia():
    """Verifica que la inferencia local coincide exactamente con resultado_inferencia.csv del paquete."""
    engine = InferenceEngine()
    ejemplo = pd.read_csv(BASE_DIR / "models" / "ejemplo_inferencia.csv")
    esperado = pd.read_csv(BASE_DIR / "models" / "resultado_inferencia.csv")

    scored = engine.inferencia_mod.puntuar_candidatos(ejemplo, engine.artefacto, modo="candidato")
    scored = scored.sort_values(by=["score", "producto"], ascending=[False, True]).head(10).reset_index(drop=True)

    assert scored["producto"].tolist() == esperado["producto"].astype(str).tolist()
    for got, exp in zip(scored["score"].tolist(), esperado["score"].tolist()):
        assert got == pytest.approx(exp, abs=1e-9)


def test_inventory_rules_ttl_revision_and_partial_omission(isolated_db):
    """T02/T03/T04: stock cero, revisión tardía s41<s42, vencimiento >300s y omisión parcial."""
    reset_simulation_state(enable_logical_clock=True, current_s=0.0, sqlite_path=isolated_db)
    cat = {"P17": "audio", "P28": "movil"}

    # +0s: s40a P17=8 rev 40, s40b P28=6 rev 40
    apply_event_atomic({"fuente": "stock", "id": "s40a", "tipo": "stock", "producto": "P17", "revision": 40, "unidades": 8, "hecho_s": 0}, cat, sqlite_path=isolated_db)
    apply_event_atomic({"fuente": "stock", "id": "s40b", "tipo": "stock", "producto": "P28", "revision": 40, "unidades": 6, "hecho_s": 0}, cat, sqlite_path=isolated_db)

    # +8s: s42 P17=0 rev 42
    set_logical_clock(True, 8.0, sqlite_path=isolated_db)
    r8 = apply_event_atomic({"fuente": "stock", "id": "s42", "tipo": "stock", "producto": "P17", "revision": 42, "unidades": 0, "hecho_s": 7}, cat, sqlite_path=isolated_db)
    assert r8["estado_stock"] == "actualizado"

    # +10s: s41 P17=4 rev 41 llega tarde -> rechazada
    set_logical_clock(True, 10.0, sqlite_path=isolated_db)
    r10 = apply_event_atomic({"fuente": "stock", "id": "s41", "tipo": "stock", "producto": "P17", "revision": 41, "unidades": 4, "hecho_s": 5}, cat, sqlite_path=isolated_db)
    assert r10["estado_stock"] == "rechazado_revision_tardia"

    conn = get_connection(isolated_db)
    row_p17 = conn.execute("SELECT revision, unidades FROM inventory_state WHERE producto = 'P17'").fetchone()
    conn.close()
    assert row_p17["revision"] == 42
    assert row_p17["unidades"] == 0

    adapter = SimulatedCommercialInventoryAdapter(quota_rps=25, batch_size=500, ttl_seconds=300)
    df = pd.DataFrame([
        {"producto": "P17", "score": 0.9, "categoria": "audio", "precio_usd": 29},
        {"producto": "P28", "score": 0.8, "categoria": "movil", "precio_usd": 216},
        {"producto": "P16", "score": 0.7, "categoria": "movil", "precio_usd": 292},
    ])

    # A +10s: P28 es elegible, P17 stock_cero, P16 desconocido
    res10 = adapter.filter_candidates(df, sqlite_path=isolated_db)
    assert [x["producto"] for x in res10["eligible"]] == ["P28"]
    assert res10["exclusion_counts"]["stock_cero"] == 1
    assert res10["exclusion_counts"]["desconocido"] == 1

    # Omisión parcial de P28 en respuesta de inventario (T04): tampoco se recomienda
    res_omitted = adapter.filter_candidates(df, sqlite_path=isolated_db, omit_products=["P28"])
    assert res_omitted["eligible"] == []

    # A +315s: P28 vence (>300 s desde hecho_s=0)
    set_logical_clock(True, 315.0, sqlite_path=isolated_db)
    res315 = adapter.filter_candidates(df, sqlite_path=isolated_db)
    assert res315["eligible"] == []
    assert res315["exclusion_counts"]["vencido"] >= 1


def test_deduplication_and_missing_category(isolated_db):
    """T05: mismo (fuente, id) no duplica efecto lógico y registra entregas totales."""
    reset_simulation_state(enable_logical_clock=True, current_s=4.0, sqlite_path=isolated_db)
    cat = {"P17": "audio"}

    ev1 = apply_event_atomic({"fuente": "web", "id": "e19", "tipo": "clic", "producto": "P17", "usuario": "U7", "hecho_s": 3}, cat, sqlite_path=isolated_db)
    ev2 = apply_event_atomic({"fuente": "web", "id": "e19", "tipo": "clic", "producto": "P17", "usuario": "U7", "hecho_s": 3}, cat, redelivered=True, sqlite_path=isolated_db)
    ev3 = apply_event_atomic({"fuente": "web", "id": "e20", "tipo": "impresion", "producto": "P999", "usuario": "U8", "hecho_s": 11}, cat, sqlite_path=isolated_db)

    assert ev1["es_nuevo"] is True
    assert ev2["es_duplicado"] is True
    assert ev3["categoria"] == "no_informada"
    assert ev3["categoria_origen"] == "ausente"

    conn = get_connection(isolated_db)
    row = conn.execute("SELECT entregas_totales FROM events_log WHERE fuente='web' AND event_id='e19'").fetchone()
    total_rows = conn.execute("SELECT COUNT(*) AS c FROM events_log").fetchone()["c"]
    total_deliveries = conn.execute("SELECT COUNT(*) AS c FROM deliveries_log").fetchone()["c"]
    conn.close()
    assert row["entregas_totales"] == 2
    assert total_rows == 2
    assert total_deliveries == 3


def test_api_security_cold_start_fallback_and_timeout(isolated_db, monkeypatch):
    """T01/T07/T08/T09/T12: auth, anti-PII, cold-start, rollback, fallback y timeout de inventario."""
    for key in ("API_AUTH_TOKEN", "DASHBOARD_READ_TOKEN", "ADMIN_AUTH_TOKEN"):
        monkeypatch_token = secrets.token_hex(32)
        # Set by fixture monkeypatch for isolation.
        monkeypatch.setenv(key, monkeypatch_token)
    AUTH_HEADERS = {"Authorization": f"Bearer {os.environ['ADMIN_AUTH_TOKEN']}"}
    with TestClient(app) as client:
        seed_demo_inventory([f"P{i}" for i in range(1, 81)], force=True, sqlite_path=isolated_db)
        set_logical_clock(False, 0.0, sqlite_path=isolated_db)

        # T08: Sin auth -> 401
        r_unauth = client.post("/v1/recommendations", json={"contexto": "movil"})
        assert r_unauth.status_code == 401

        # T08: PII en usuario -> 422
        r_pii = client.post("/v1/recommendations", headers=AUTH_HEADERS, json={"usuario": "juan.perez@mail.com", "contexto": "movil"})
        assert r_pii.status_code == 422

        # T01 & T07: Cold start (usuario null), límite 10, IDs string
        r_cold = client.post("/v1/recommendations", headers=AUTH_HEADERS, json={"usuario": None, "contexto": "movil", "superficie": "inicio", "limite": 10})
        assert r_cold.status_code == 200
        body = r_cold.json()
        assert body["modo"] == "personalizado"
        assert len(body["productos"]) == 10
        assert all(isinstance(p, str) for p in body["productos"])

        # T09: Versión incompatible -> fallback seguro a baseline
        r_incompat = client.post("/v1/recommendations", headers=AUTH_HEADERS, json={"usuario": "U166", "contexto": "movil", "modelo_version": "shopfast-v99-bad"})
        assert r_incompat.status_code == 200
        assert r_incompat.json()["modo"] == "alternativo"
        assert r_incompat.json()["version_modelo"] == "shopfast-baseline-0.9"

        # T12: Timeout de inventario -> respuesta vacía segura
        r_timeout = client.post("/v1/recommendations", headers=AUTH_HEADERS, json={"usuario": "U166", "contexto": "movil", "simular_timeout_inventario": True})
        assert r_timeout.status_code == 200
        assert r_timeout.json()["modo"] == "vacio"
        assert r_timeout.json()["productos"] == []

        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert "http_requests_total" in metrics.text

def test_role_permissions(isolated_db, monkeypatch):
    """Separate read, operation and administrative privileges; never use production secrets."""
    roles = {role: secrets.token_hex(32) for role in ('admin', 'operator', 'observer')}
    for role, name in [('admin','ADMIN_AUTH_TOKEN'), ('operator','API_AUTH_TOKEN'), ('observer','DASHBOARD_READ_TOKEN')]:
        monkeypatch.setenv(name, roles[role])
    headers = {role: {'Authorization': 'Bearer ' + token} for role, token in roles.items()}
    published = []
    monkeypatch.setattr('app.main.publish_event', lambda raw: published.append(raw))
    monkeypatch.setattr('app.main.check_broker_health', lambda: {'status': 'up'})
    monkeypatch.setattr('app.main.get_management_queue_details', lambda: {})
    with TestClient(app) as client:
        assert client.get('/v1/auth/me').status_code == 401
        assert client.get('/v1/auth/me', headers={'Authorization':'Bearer invalid'}).status_code == 403
        for role, header in headers.items():
            assert client.get('/v1/auth/me', headers=header).json() == {'role': role}
            assert client.get('/v1/state', headers=header).status_code == 200
        assert client.get('/v1/auth/me', headers={'X-API-Key': roles['observer']}).json() == {'role':'observer'}
        rec = {'usuario':'U166', 'contexto':'movil'}
        event = {'fuente':'web','id':'rbac-test','tipo':'clic','producto':'P1','usuario':'U166'}
        assert client.post('/v1/recommendations', headers=headers['observer'], json=rec).status_code == 403
        assert client.post('/v1/events', headers=headers['observer'], json=event).status_code == 403
        assert client.post('/v1/simulation/seed', headers=headers['admin']).status_code == 200
        assert client.post('/v1/recommendations', headers=headers['operator'], json=rec).status_code == 200
        assert client.post('/v1/events', headers=headers['operator'], json=event).status_code == 202
        for role in ('operator','observer'):
            for path, payload in [('/v1/simulation/seed', {}),('/v1/simulation/reset', {}),('/v1/simulation/clock', {'enabled':True}),('/v1/model/version', {'version':'shopfast-baseline-0.9'})]:
                assert client.post(path, headers=headers[role], json=payload).status_code == 403
        for extra in ({'simular_fallo_inferencia':True}, {'simular_timeout_inventario':True}, {'omitir_productos_inventario':['P1']}, {'modelo_version':'shopfast-baseline-0.9'}):
            assert client.post('/v1/recommendations', headers=headers['operator'], json={**rec,**extra}).status_code == 403
        for extra in ({'simular_caida_antes_ack':True}, {'fuente':'stock','tipo':'stock','revision':2,'unidades':0}, {'hecho_s':1}):
            assert client.post('/v1/events', headers=headers['operator'], json={**event,**extra}).status_code == 403
        assert len(published) == 1
        assert client.post('/v1/model/version', headers=headers['admin'], json={'version':'shopfast-baseline-0.9'}).status_code == 200
        assert client.post('/v1/model/version', headers=headers['admin'], json={'version':'shopfast-lr-1.0'}).status_code == 200
