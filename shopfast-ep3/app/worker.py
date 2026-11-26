"""Consumidor RabbitMQ: valida, persiste en SQLite con deduplicación atómica y hace ACK solo tras commit."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
from typing import Dict

import pandas as pd
import pika
from pika.exceptions import AMQPConnectionError, AMQPError

from app.broker import build_connection_params, declare_topology
from app.config import get_settings
from app.db import apply_event_atomic, init_db


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] worker: %(message)s",
)
logger = logging.getLogger("shopfast.worker")

_running = True


def _handle_sigterm(signum, frame):
    global _running
    logger.info("Señal %s recibida; cerrando consumidor limpiamente.", signum)
    _running = False


signal.signal(signal.SIGTERM, _handle_sigterm)
signal.signal(signal.SIGINT, _handle_sigterm)


def load_catalog_categories() -> Dict[str, str]:
    settings = get_settings()
    df = pd.read_csv(settings.catalog_path)
    df["producto"] = df["producto"].astype(str)
    df["categoria"] = df["categoria"].astype(str)
    return dict(zip(df["producto"], df["categoria"]))


def process_delivery(channel, method, properties, body: bytes, catalog_categories: Dict[str, str]) -> None:
    settings = get_settings()
    headers = (properties.headers or {}) if properties else {}
    retry_count = int(headers.get("x-retry-count", 0))

    try:
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("El payload del evento debe ser un objeto JSON")
    except Exception as exc:
        logger.error("Mensaje malformado enviado a DLQ: %s", exc)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return

    try:
        result = apply_event_atomic(
            payload=payload,
            catalog_categories=catalog_categories,
            redelivered=bool(method.redelivered),
        )
        logger.info(
            "Evento persistido en SQLite | fuente=%s id=%s nuevo=%s duplicado=%s redelivered=%s stock=%s",
            result["fuente"],
            result["id"],
            result["es_nuevo"],
            result["es_duplicado"],
            bool(method.redelivered),
            result["estado_stock"],
        )

        # Demostración controlada T06: simular caída del worker DESPUÉS del commit SQLite y ANTES del ACK
        if payload.get("simular_caida_antes_ack") and not method.redelivered:
            logger.warning(
                "CRASH_SIMULATED_BEFORE_ACK para (%s, %s): commit realizado, terminando proceso antes de ACK.",
                result["fuente"],
                result["id"],
            )
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(1)

        # ACK estrictamente DESPUÉS del commit exitoso en SQLite
        channel.basic_ack(delivery_tag=method.delivery_tag)

    except ValueError as exc:
        logger.error("Error de validación de evento (%s); enviando a DLQ.", exc)
        channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)

    except Exception as exc:
        logger.exception("Error transitorio procesando evento (intento %s): %s", retry_count + 1, exc)
        if retry_count + 1 >= settings.rabbitmq_max_retries:
            logger.error("Máximo de reintentos alcanzado (%s); enviando a DLQ.", settings.rabbitmq_max_retries)
            channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        else:
            new_headers = dict(headers)
            new_headers["x-retry-count"] = retry_count + 1
            new_props = pika.BasicProperties(
                delivery_mode=2,
                content_type="application/json",
                headers=new_headers,
            )
            channel.basic_publish(
                exchange="",
                routing_key=settings.rabbitmq_queue,
                body=body,
                properties=new_props,
                mandatory=True,
            )
            channel.basic_ack(delivery_tag=method.delivery_tag)


def run_worker() -> None:
    settings = get_settings()
    init_db()
    catalog_categories = load_catalog_categories()
    logger.info("Worker iniciado. Esperando mensajes en cola '%s' (host=%s).", settings.rabbitmq_queue, settings.rabbitmq_host)

    backoff = 1.0
    while _running:
        connection = None
        try:
            connection = pika.BlockingConnection(build_connection_params())
            channel = connection.channel()
            declare_topology(channel)
            channel.basic_qos(prefetch_count=1)
            backoff = 1.0

            def _on_message(ch, method, properties, body):
                process_delivery(ch, method, properties, body, catalog_categories)

            channel.basic_consume(queue=settings.rabbitmq_queue, on_message_callback=_on_message, auto_ack=False)
            while _running and connection.is_open:
                connection.process_data_events(time_limit=1.0)
        except (AMQPConnectionError, AMQPError) as exc:
            logger.warning("Conexión RabbitMQ interrumpida (%s). Reintentando en %.1fs...", exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2.0, 15.0)
        except Exception as exc:
            logger.exception("Error inesperado en worker (%s). Reintentando en %.1fs...", exc, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2.0, 15.0)
        finally:
            if connection and connection.is_open:
                try:
                    connection.close()
                except Exception:
                    pass


if __name__ == "__main__":
    run_worker()
