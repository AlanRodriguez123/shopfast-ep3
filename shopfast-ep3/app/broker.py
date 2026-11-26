"""Cliente RabbitMQ: topología durable con DLQ y confirmación del productor."""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional

import pika
from pika.exceptions import AMQPError
import requests

from app.config import get_settings


def build_connection_params() -> pika.ConnectionParameters:
    settings = get_settings()
    credentials = pika.PlainCredentials(settings.rabbitmq_user, settings.rabbitmq_pass)
    return pika.ConnectionParameters(
        host=settings.rabbitmq_host,
        port=settings.rabbitmq_port,
        virtual_host=settings.rabbitmq_vhost,
        credentials=credentials,
        heartbeat=30,
        blocked_connection_timeout=5,
        connection_attempts=3,
        retry_delay=1.0,
    )


def declare_topology(channel: pika.adapters.blocking_connection.BlockingChannel) -> None:
    settings = get_settings()
    dlx_name = f"{settings.rabbitmq_queue}.dlx"
    channel.exchange_declare(exchange=dlx_name, exchange_type="direct", durable=True)
    channel.queue_declare(queue=settings.rabbitmq_dlq, durable=True)
    channel.queue_bind(queue=settings.rabbitmq_dlq, exchange=dlx_name, routing_key=settings.rabbitmq_dlq)

    channel.queue_declare(
        queue=settings.rabbitmq_queue,
        durable=True,
        arguments={
            "x-dead-letter-exchange": dlx_name,
            "x-dead-letter-routing-key": settings.rabbitmq_dlq,
        },
    )


def publish_event(payload: Dict[str, Any]) -> bool:
    """
    Publica un mensaje persistente con confirmación síncrona del productor (publisher confirms).
    Lanza excepción si RabbitMQ no confirma recepción.
    """
    settings = get_settings()
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    conn = pika.BlockingConnection(build_connection_params())
    try:
        channel = conn.channel()
        declare_topology(channel)
        channel.confirm_delivery()
        properties = pika.BasicProperties(
            delivery_mode=2,  # mensaje persistente en disco
            content_type="application/json",
            headers={"x-retry-count": 0, "schema_version": str(payload.get("schema_version", "1.0"))},
        )
        channel.basic_publish(
            exchange="",
            routing_key=settings.rabbitmq_queue,
            body=body,
            properties=properties,
            mandatory=True,
        )
        return True
    finally:
        if conn.is_open:
            conn.close()


def check_broker_health() -> Dict[str, Any]:
    settings = get_settings()
    started = time.perf_counter()
    try:
        conn = pika.BlockingConnection(build_connection_params())
        try:
            ch = conn.channel()
            q = ch.queue_declare(queue=settings.rabbitmq_queue, passive=True)
            main_count = q.method.message_count
            try:
                dlq = ch.queue_declare(queue=settings.rabbitmq_dlq, passive=True)
                dlq_count = dlq.method.message_count
            except AMQPError:
                dlq_count = 0
        finally:
            conn.close()
        return {
            "status": "up",
            "host": settings.rabbitmq_host,
            "queue": settings.rabbitmq_queue,
            "messages_ready": main_count,
            "dlq": settings.rabbitmq_dlq,
            "dlq_messages": dlq_count,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
    except Exception as exc:
        return {
            "status": "down",
            "host": settings.rabbitmq_host,
            "error": str(exc),
        }


def get_management_queue_details() -> Optional[Dict[str, Any]]:
    settings = get_settings()
    try:
        resp = requests.get(
            f"{settings.rabbitmq_management_url}/api/queues",
            auth=(settings.rabbitmq_user, settings.rabbitmq_pass),
            timeout=2.0,
        )
        if resp.status_code == 200:
            queues = resp.json()
            return {
                q["name"]: {
                    "messages": q.get("messages", 0),
                    "messages_ready": q.get("messages_ready", 0),
                    "messages_unacknowledged": q.get("messages_unacknowledged", 0),
                    "consumers": q.get("consumers", 0),
                    "durable": q.get("durable", False),
                }
                for q in queues
            }
    except Exception:
        pass
    return None
