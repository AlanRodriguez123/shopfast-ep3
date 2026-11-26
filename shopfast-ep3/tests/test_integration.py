"""Pruebas de integración E2E contra el stack vivo (API + RabbitMQ + Worker + SQLite + TLS)."""

from __future__ import annotations

import os
import time
import uuid

import httpx


BASE_URL = os.getenv("SHOPFAST_API_URL", "http://127.0.0.1:8000")
TLS_URL = os.getenv("SHOPFAST_TLS_URL", "https://127.0.0.1:8443")
TOKEN = os.getenv("API_AUTH_TOKEN", "shopfast-ep3-local-dev-token")
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def wait_for_event_in_state(client: httpx.Client, fuente: str, event_id: str, min_deliveries: int = 1, timeout_s: float = 15.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        resp = client.get(f"{BASE_URL}/v1/state?limit=50", headers=HEADERS)
        if resp.status_code == 200:
            data = resp.json()
            for ev in data["eventos"]:
                if ev["fuente"] == fuente and ev["event_id"] == event_id and ev["entregas_totales"] >= min_deliveries:
                    return ev, data
        time.sleep(0.4)
    raise AssertionError(f"Timeout esperando evento ({fuente}, {event_id}) con entregas >= {min_deliveries}")


def test_live_stack_e2e_and_tls():
    with httpx.Client(timeout=10.0) as client:
        # 1. Health & seed
        h = client.get(f"{BASE_URL}/health")
        assert h.status_code == 200
        health_data = h.json()
        assert health_data["modelo"]["cargado"] is True
        assert health_data["broker"]["status"] == "up"

        # 2. Verificar TLS local en puerto 8443 (certificado self-signed dev)
        with httpx.Client(verify=False, timeout=10.0) as tls_client:
            htls = tls_client.get(f"{TLS_URL}/health")
            assert htls.status_code == 200

        client.post(f"{BASE_URL}/v1/simulation/seed", headers=HEADERS).raise_for_status()

        # 3. T11: Invocar recomendación y correlacionar request_id
        req_id = f"it-{uuid.uuid4().hex[:8]}"
        rec = client.post(
            f"{BASE_URL}/v1/recommendations",
            headers=HEADERS,
            json={"usuario": "U166", "contexto": "movil", "superficie": "inicio", "limite": 10, "request_id": req_id},
        )
        assert rec.status_code == 200
        rec_body = rec.json()
        assert rec_body["request_id"] == req_id
        assert rec_body["modo"] == "personalizado"
        assert len(rec_body["productos"]) == 10

        trace = client.get(f"{BASE_URL}/v1/traces/{req_id}", headers=HEADERS)
        assert trace.status_code == 200
        assert trace.json()["request_id"] == req_id

        # 4. T05: Evento repetido por RabbitMQ -> 2 entregas, 1 fila lógica
        ev_id = f"e-int-{uuid.uuid4().hex[:6]}"
        ev_payload = {
            "fuente": "web",
            "id": ev_id,
            "tipo": "clic",
            "producto": rec_body["productos"][0],
            "usuario": "U166",
            "correlation_id": req_id,
        }
        r1 = client.post(f"{BASE_URL}/v1/events", headers=HEADERS, json=ev_payload)
        r2 = client.post(f"{BASE_URL}/v1/events", headers=HEADERS, json=ev_payload)
        assert r1.status_code == 202
        assert r2.status_code == 202

        ev_row, _ = wait_for_event_in_state(client, "web", ev_id, min_deliveries=2)
        assert ev_row["entregas_totales"] == 2

        # 5. T06: Caída controlada del worker tras commit y antes de ACK -> redelivery por RabbitMQ
        crash_id = f"e-crash-{uuid.uuid4().hex[:6]}"
        r_crash = client.post(
            f"{BASE_URL}/v1/events",
            headers=HEADERS,
            json={
                "fuente": "web",
                "id": crash_id,
                "tipo": "clic",
                "producto": rec_body["productos"][0],
                "usuario": "U166",
                "correlation_id": req_id,
                "simular_caida_antes_ack": True,
            },
        )
        assert r_crash.status_code == 202
        crash_row, _ = wait_for_event_in_state(client, "web", crash_id, min_deliveries=2, timeout_s=30.0)
        assert crash_row["entregas_totales"] >= 2

        # 6. T09: Rollback a versión previa identificable y restauración
        sw_prev = client.post(f"{BASE_URL}/v1/model/version", headers=HEADERS, json={"version": "shopfast-baseline-0.9"})
        assert sw_prev.status_code == 200
        rec_prev = client.post(f"{BASE_URL}/v1/recommendations", headers=HEADERS, json={"usuario": "U166", "contexto": "movil"})
        assert rec_prev.json()["version_modelo"] == "shopfast-baseline-0.9"
        assert rec_prev.json()["modo"] == "alternativo"
        client.post(f"{BASE_URL}/v1/model/version", headers=HEADERS, json={"version": "shopfast-lr-1.0"}).raise_for_status()
