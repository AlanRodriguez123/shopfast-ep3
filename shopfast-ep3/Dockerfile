FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

WORKDIR /app

# Herramientas mínimas: openssl para certificado TLS de desarrollo local y curl para healthcheck
RUN apt-get update && apt-get install -y --no-install-recommends \
    openssl \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY models/requirements_modelo.txt /app/models/requirements_modelo.txt
COPY requirements.txt /app/requirements.txt

RUN pip install --upgrade pip && pip install -r /app/requirements.txt

COPY app/ /app/app/
COPY models/ /app/models/
COPY data/ /app/data/
COPY tests/ /app/tests/
COPY pytest.ini /app/pytest.ini

RUN mkdir -p /app/data_runtime /app/certs && \
    openssl req -x509 -newkey rsa:2048 -nodes \
      -keyout /app/certs/key.pem \
      -out /app/certs/cert.pem \
      -days 30 \
      -subj "/CN=localhost"

# Usuario no-root con permisos mínimos sobre directorios de runtime
RUN useradd -m -u 10001 shopfast && \
    chown -R shopfast:shopfast /app/data_runtime /app/certs /app/app /app/models /app/data /app/tests

USER shopfast

EXPOSE 8000 8443

CMD ["bash", "-c", "python -c 'from app.db import init_db; init_db()' && uvicorn app.main:app --host 0.0.0.0 --port 8000 & uvicorn app.main:app --host 0.0.0.0 --port 8443 --ssl-keyfile /app/certs/key.pem --ssl-certfile /app/certs/cert.pem & wait -n"]
