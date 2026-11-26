"""
Prueba de humo del Endpoint SageMaker en vivo (post-deploy).
Invocar: python sagemaker/smoke_test_endpoint.py
Requiere: pip install boto3 pandas
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import boto3
import pandas as pd

ENDPOINT_NAME = os.getenv("SAGEMAKER_ENDPOINT_NAME", "shopfast-ep3-endpoint")
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
PROJECT_ROOT = Path(__file__).resolve().parent.parent

def run_smoke_test():
    client = boto3.client("sagemaker-runtime", region_name=AWS_REGION)

    # Usar el mismo ejemplo_inferencia.csv del paquete para verificar paridad
    ejemplo = pd.read_csv(PROJECT_ROOT / "models" / "ejemplo_inferencia.csv")
    esperado = pd.read_csv(PROJECT_ROOT / "models" / "resultado_inferencia.csv")

    payload = ejemplo.to_dict(orient="records")
    print(f"[INFO] Invocando endpoint '{ENDPOINT_NAME}' en {AWS_REGION} con {len(payload)} candidatos...")

    resp = client.invoke_endpoint(
        EndpointName=ENDPOINT_NAME,
        ContentType="application/json",
        Body=json.dumps(payload).encode("utf-8"),
    )
    body = json.loads(resp["Body"].read().decode("utf-8"))
    scored = (
        pd.DataFrame(body)
        .sort_values(by=["score", "producto"], ascending=[False, True])
        .head(10)
        .reset_index(drop=True)
    )

    print(f"\nTop 10 recibido del endpoint:")
    print(scored[["producto", "score"]].to_string(index=False))

    print(f"\nTop 10 esperado (resultado_inferencia.csv):")
    print(esperado[["producto", "score"]].to_string(index=False))

    # Verificar paridad de ranking y scores
    got_prods = scored["producto"].astype(str).tolist()
    exp_prods = esperado["producto"].astype(str).tolist()
    assert got_prods == exp_prods, f"Ranking no coincide:\n  GOT: {got_prods}\n  EXP: {exp_prods}"
    for got, exp in zip(scored["score"].tolist(), esperado["score"].tolist()):
        assert abs(got - exp) < 1e-6, f"Score diferente: {got} vs {exp}"

    print(f"\n✅  Smoke test PASSED – endpoint '{ENDPOINT_NAME}' en paridad con resultado_inferencia.csv")

if __name__ == "__main__":
    run_smoke_test()
