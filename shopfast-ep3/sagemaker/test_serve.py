"""
Pruebas del servidor de inferencia SageMaker.
Se ejecutan DENTRO del contenedor con el modelo montado en /opt/ml/model:
  docker run --rm -v $(pwd)/models:/opt/ml/model -e MODEL_DIR=/opt/ml/model \
    shopfast-ep3-sagemaker:local python -m pytest /opt/program/test_serve.py -v
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# El contenedor tiene el modelo en MODEL_DIR (montado desde models/).
# En tests locales fuera del contenedor, apuntar manualmente con:
#   MODEL_DIR=./models pytest sagemaker/test_serve.py
MODEL_DIR = Path(os.environ.get("MODEL_DIR", "/opt/ml/model"))

# serve.py está en el mismo directorio que este test dentro del contenedor
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Forzar que serve.py recoja MODEL_DIR del entorno antes de importar
os.environ["MODEL_DIR"] = str(MODEL_DIR)

import serve  # noqa: E402  (importar tras setear env)


@pytest.fixture(autouse=True)
def ensure_model_loaded():
    """Garantiza que el modelo esté cargado antes de cada test."""
    if not serve._model_ready:
        serve._load_model()
    if not serve._model_ready:
        pytest.skip(f"Modelo no disponible en {MODEL_DIR} – montar el volumen con -v")


@pytest.fixture()
def client():
    serve.app.config["TESTING"] = True
    with serve.app.test_client() as c:
        yield c


def test_ping_returns_200(client):
    r = client.get("/ping")
    assert r.status_code == 200


def test_invocations_returns_scores(client):
    catalog_path = MODEL_DIR / "catalogo_shopfast.csv"
    import pandas as pd
    df = pd.read_csv(catalog_path).head(12)
    df["usuario"] = "U166"
    df["contexto"] = "movil"
    payload = df[["usuario", "contexto", "producto", "categoria", "precio_usd"]].to_dict(orient="records")

    r = client.post("/invocations", data=json.dumps(payload), content_type="application/json")
    assert r.status_code == 200
    body = r.get_json()
    assert isinstance(body, list) and len(body) > 0
    assert all("producto" in item and "score" in item for item in body)


def test_invocations_parity_with_ejemplo_inferencia(client):
    """Paridad exacta con resultado_inferencia.csv (misma entrada que ejemplo_inferencia.csv)."""
    import pandas as pd
    ejemplo = pd.read_csv(MODEL_DIR / "ejemplo_inferencia.csv")
    esperado = pd.read_csv(MODEL_DIR / "resultado_inferencia.csv")

    r = client.post(
        "/invocations",
        data=ejemplo.to_json(orient="records"),
        content_type="application/json",
    )
    assert r.status_code == 200
    body = r.get_json()
    scored = (
        pd.DataFrame(body)
        .sort_values(by=["score", "producto"], ascending=[False, True])
        .head(10)
        .reset_index(drop=True)
    )
    assert scored["producto"].tolist() == esperado["producto"].astype(str).tolist()
    for got, exp in zip(scored["score"].tolist(), esperado["score"].tolist()):
        assert abs(got - exp) < 1e-9


def test_invocations_bad_content_type(client):
    r = client.post("/invocations", data="not json", content_type="text/plain")
    assert r.status_code == 415


def test_invocations_missing_columns(client):
    r = client.post(
        "/invocations",
        data=json.dumps([{"producto": "P1"}]),
        content_type="application/json",
    )
    assert r.status_code == 400


def test_invocations_empty_list(client):
    r = client.post("/invocations", data=json.dumps([]), content_type="application/json")
    assert r.status_code == 400
