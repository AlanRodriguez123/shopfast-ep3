"""Reproducción automatizada de data/incidente.csv y su variante AVA por tiempo de recepción."""

from __future__ import annotations

import argparse
import csv
import os
from pathlib import Path
import time

import httpx


BASE_URL = os.getenv("SHOPFAST_API_URL", "http://127.0.0.1:8000")
TOKEN = os.getenv("API_AUTH_TOKEN", "shopfast-ep3-local-dev-token")
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def wait_until_persisted(client: httpx.Client, expected_unique_events: int, expected_total_deliveries: int, timeout_s: float = 15.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = client.get(f"{BASE_URL}/v1/state?limit=100", headers=HEADERS)
        r.raise_for_status()
        data = r.json()
        m = data["metricas"]
        if m["eventos_unicos"] >= expected_unique_events and m["entregas_totales"] >= expected_total_deliveries:
            return data
        time.sleep(0.25)
    raise RuntimeError(
        f"Timeout esperando persistencia (esperado unique>={expected_unique_events}, entregas>={expected_total_deliveries})"
    )


def main():
    parser = argparse.ArgumentParser(description="Replay de incidente.csv con reloj lógico en segundos.")
    parser.add_argument("--ava-n", type=int, default=None, help="Número N de equipo AVA para ejecutar la variante (opcional).")
    parser.add_argument("--csv-path", type=str, default=str(Path(__file__).resolve().parent.parent / "data" / "incidente.csv"))
    args = parser.parse_args()

    rows = []
    with open(args.csv_path, "r", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            rows.append(
                {
                    "recepcion_s": float(raw["recepcion_s"]),
                    "hecho_s": float(raw["hecho_s"]),
                    "fuente": raw["fuente"].strip(),
                    "id": raw["id"].strip(),
                    "producto": raw["producto"].strip() or None,
                    "revision": int(raw["revision"]) if raw["revision"].strip() else None,
                    "unidades": int(raw["unidades"]) if raw["unidades"].strip() else None,
                    "usuario": raw["usuario"].strip() or None,
                    "tipo": raw["tipo"].strip() or raw["fuente"].strip(),
                }
            )

    if args.ava_n is not None:
        extra_e19 = 1 + (args.ava_n % 3)
        delay_s41 = args.ava_n % 7
        print(f"[VARIANTE AVA] N={args.ava_n} (provisional si no ha sido asignado por docente)")
        print(f"  -> Se agregan {extra_e19} copias de web/e19 y se retrasa stock/s41 en +{delay_s41} s.")
        for idx in range(extra_e19):
            rows.append(
                {
                    "recepcion_s": 5.5 + idx * 0.1,
                    "hecho_s": 3.0,
                    "fuente": "web",
                    "id": "e19",
                    "producto": "P17",
                    "revision": None,
                    "unidades": None,
                    "usuario": "U7",
                    "tipo": "clic",
                }
            )
        for r in rows:
            if r["fuente"] == "stock" and r["id"] == "s41":
                r["recepcion_s"] += delay_s41
        rows.sort(key=lambda x: x["recepcion_s"])

    with httpx.Client(timeout=10.0) as client:
        client.post(f"{BASE_URL}/v1/simulation/reset?enable_logical_clock=true&current_s=0", headers=HEADERS).raise_for_status()
        seen_logical_ids = set()
        deliveries_sent = 0

        for idx, row in enumerate(rows, start=1):
            t_rec = row["recepcion_s"]
            client.post(
                f"{BASE_URL}/v1/simulation/clock",
                headers=HEADERS,
                json={"enabled": True, "current_s": t_rec},
            ).raise_for_status()

            if row["fuente"] == "consulta":
                rec = client.post(
                    f"{BASE_URL}/v1/recommendations",
                    headers=HEADERS,
                    json={
                        "usuario": row["usuario"],
                        "contexto": "movil",
                        "superficie": "inicio",
                        "limite": 10,
                        "request_id": f"replay-{row['id']}",
                    },
                )
                rec.raise_for_status()
                body = rec.json()
                print(
                    f"\n[+{t_rec:.1f}s] CONSULTA ({row['id']}) | modo={body['modo']} | "
                    f"productos={body['productos']} | exclusiones={body['exclusiones']}"
                )
                continue

            payload = {
                "fuente": row["fuente"],
                "id": row["id"],
                "tipo": row["tipo"],
                "hecho_s": row["hecho_s"],
                "recepcion_s": row["recepcion_s"],
                "producto": row["producto"],
                "usuario": row["usuario"],
                "revision": row["revision"],
                "unidades": row["unidades"],
                "correlation_id": f"incidente-{row['id']}",
            }
            resp = client.post(f"{BASE_URL}/v1/events", headers=HEADERS, json=payload)
            resp.raise_for_status()
            seen_logical_ids.add((row["fuente"], row["id"]))
            deliveries_sent += 1

            state = wait_until_persisted(client, len(seen_logical_ids), deliveries_sent)
            inv_map = {i["producto"]: i for i in state["inventario"]}
            p17 = inv_map.get("P17")
            p28 = inv_map.get("P28")
            print(
                f"[+{t_rec:.1f}s] {row['fuente']}/{row['id']} (hecho={row['hecho_s']}s) | "
                f"unicos={state['metricas']['eventos_unicos']} entregas={state['metricas']['entregas_totales']} | "
                f"P17={p17['unidades'] if p17 else None}(rev {p17['revision'] if p17 else None}) | "
                f"P28={p28['unidades'] if p28 else None}(rev {p28['revision'] if p28 else None}) | "
                f"rechazos={len(state['rechazos_inventario'])}"
            )

        # Verificación intermedia en +10s/+12s y estado final
        final_state = client.get(f"{BASE_URL}/v1/state?limit=50", headers=HEADERS).json()
        print("\n--- RESUMEN FINAL ---")
        print(f"Eventos únicos persistidos: {final_state['metricas']['eventos_unicos']}")
        print(f"Entregas totales procesadas: {final_state['metricas']['entregas_totales']}")
        print(f"Rechazos de inventario: {final_state['rechazos_inventario']}")
        e20 = next((e for e in final_state["eventos"] if e["event_id"] == "e20"), None)
        print(f"Evento e20 categoría: {e20['categoria'] if e20 else None} (origen={e20['categoria_origen'] if e20 else None})")


if __name__ == "__main__":
    main()
