"""Configuración centralizada mediante variables de entorno."""
 
from dataclasses import dataclass, field
import os
from pathlib import Path
 
 
BASE_DIR = Path(__file__).resolve().parent.parent
 
 
def _require_env(name: str) -> str:
    """Obtiene una variable obligatoria; falla con un mensaje claro si falta."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Falta la variable de entorno obligatoria {name}. "
            "Defínela en tu archivo .env (ver .env.example)."
        )
    return value
 
 
@dataclass(frozen=True)
class Settings:
    app_env: str = field(default_factory=lambda: os.getenv("APP_ENV", "development"))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
 
    # Seguridad
    api_auth_token: str = field(default_factory=lambda: _require_env("API_AUTH_TOKEN"))
    dashboard_read_token: str = field(default_factory=lambda: _require_env("DASHBOARD_READ_TOKEN"))
    rate_limit_per_min: int = field(default_factory=lambda: int(os.getenv("RATE_LIMIT_PER_MIN", "600")))
    tls_enabled: bool = field(default_factory=lambda: os.getenv("TLS_ENABLED", "true").lower() == "true")
 
    # SQLite
    sqlite_path: str = field(default_factory=lambda: os.getenv("SQLITE_PATH", str(BASE_DIR / "data_runtime" / "shopfast.db")))
    sqlite_busy_timeout_ms: int = field(default_factory=lambda: int(os.getenv("SQLITE_BUSY_TIMEOUT_MS", "5000")))
 
    # RabbitMQ
    rabbitmq_host: str = field(default_factory=lambda: os.getenv("RABBITMQ_HOST", "rabbitmq"))
    rabbitmq_port: int = field(default_factory=lambda: int(os.getenv("RABBITMQ_PORT", "5672")))
    rabbitmq_user: str = field(default_factory=lambda: os.getenv("RABBITMQ_USER", "shopfast"))
    rabbitmq_pass: str = field(default_factory=lambda: _require_env("RABBITMQ_PASS"))
    rabbitmq_vhost: str = field(default_factory=lambda: os.getenv("RABBITMQ_VHOST", "/"))
    rabbitmq_queue: str = field(default_factory=lambda: os.getenv("RABBITMQ_QUEUE", "shopfast.events"))
    rabbitmq_dlq: str = field(default_factory=lambda: os.getenv("RABBITMQ_DLQ", "shopfast.events.dlq"))
    rabbitmq_max_retries: int = field(default_factory=lambda: int(os.getenv("RABBITMQ_MAX_RETRIES", "3")))
    rabbitmq_management_url: str = field(default_factory=lambda: os.getenv("RABBITMQ_MANAGEMENT_URL", "http://rabbitmq:15672"))
 
    # Inferencia y modelo
    inference_backend: str = field(default_factory=lambda: os.getenv("INFERENCE_BACKEND", "local"))
    model_path: str = field(default_factory=lambda: os.getenv("MODEL_PATH", str(BASE_DIR / "models" / "shopfast_modelo.joblib")))
    model_version: str = field(default_factory=lambda: os.getenv("MODEL_VERSION", "shopfast-lr-1.0"))
    model_prev_version: str = field(default_factory=lambda: os.getenv("MODEL_PREV_VERSION", "shopfast-baseline-0.9"))
    catalog_path: str = field(default_factory=lambda: os.getenv("CATALOG_PATH", str(BASE_DIR / "models" / "catalogo_shopfast.csv")))
    inference_timeout_ms: int = field(default_factory=lambda: int(os.getenv("INFERENCE_TIMEOUT_MS", "400")))
 
    # AWS / SageMaker / CloudWatch
    aws_region: str = field(default_factory=lambda: os.getenv("AWS_REGION", "us-east-1"))
    sagemaker_endpoint_name: str = field(default_factory=lambda: os.getenv("SAGEMAKER_ENDPOINT_NAME", ""))
    cloudwatch_namespace: str = field(default_factory=lambda: os.getenv("CLOUDWATCH_NAMESPACE", "ShopFast/EP3"))
    cloudwatch_enabled: bool = field(default_factory=lambda: os.getenv("CLOUDWATCH_ENABLED", "false").lower() == "true")
 
    # Inventario (adaptador comercial simulado)
    inventory_adapter_mode: str = field(default_factory=lambda: os.getenv("INVENTORY_ADAPTER_MODE", "simulated_readonly"))
    inventory_ttl_seconds: int = field(default_factory=lambda: int(os.getenv("INVENTORY_TTL_SECONDS", "300")))
    inventory_batch_size: int = field(default_factory=lambda: int(os.getenv("INVENTORY_BATCH_SIZE", "500")))
    inventory_quota_rps: int = field(default_factory=lambda: int(os.getenv("INVENTORY_QUOTA_RPS", "25")))
    seed_demo_inventory: bool = field(default_factory=lambda: os.getenv("SEED_DEMO_INVENTORY", "true").lower() == "true")
 
 
def get_settings() -> Settings:
    return Settings()
 