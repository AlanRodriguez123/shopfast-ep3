# ShopFast EP3 — Parte 2: Arquitectura, API, Broker, Inventario y Trazabilidad

Implementación funcional de la Parte 2 de **ShopFast EP3**, integrando el modelo ya entrenado (`models/shopfast_modelo.joblib`, versión `shopfast-lr-1.0`, sin reentrenar ni modificar su contrato) con FastAPI, RabbitMQ real con DLQ, consumidor Python idempotente, SQLite compartido en modo WAL, adaptador comercial de inventario simulado de solo lectura, controles de seguridad, TLS local y dashboard interactivo.

---

## 1. Estructura del proyecto

```text
shopfast-ep3/
├── app/
│   ├── config.py          # Configuración por variables de entorno (.env)
│   ├── db.py              # SQLite WAL + busy_timeout, transacciones atómicas y reloj lógico
│   ├── security.py        # Autenticación Bearer/X-API-Key, bloqueo de PII y rate limiting
│   ├── inventory.py       # Adaptador comercial simulado (lotes <=500, cuota 25/s, TTL 300s)
│   ├── inference.py       # Carga única de Joblib, fallback baseline, rollback y adaptador SageMaker
│   ├── broker.py          # RabbitMQ durable + DLQ + publisher confirms
│   ├── worker.py          # Consumidor idempotente UNIQUE(fuente, id), ACK post-commit, reintentos/DLQ
│   ├── main.py            # API FastAPI + Swagger OpenAPI + Dashboard HTML
│   └── static/index.html  # Dashboard web funcional
├── models/                # Paquete ShopFast_EP3_Modelo.zip preservado y extraído
├── data/                  # incidente.csv y catalogo.csv
├── tests/
│   ├── test_unit_rules.py     # Pruebas unitarias (paridad modelo, inventario, seguridad, deduplicación)
│   ├── test_integration.py    # Pruebas E2E reales (API + RabbitMQ + Worker + SQLite + TLS + caída pre-ACK)
│   ├── replay_incidente.py    # Reproducción de incidente.csv y variante AVA con reloj lógico
│   └── locustfile.py          # Pruebas de carga para Integrante 03
├── Dockerfile             # Python 3.13-slim + dependencias exactas de requirements_modelo.txt
├── compose.yaml           # Servicios locales: rabbitmq, api y worker (puertos en 127.0.0.1)
├── monitoring/            # Prometheus y dashboard provisionado de Grafana
├── requirements.txt
└── .env.example           # Plantilla de configuración (el .env real queda excluido de Git)
```

---

## 2. Arranque reproducible con Docker Compose

1. Crear `.env` a partir de la plantilla (obligatorio). Reemplazar los valores de ejemplo por secretos propios; generar tres tokens distintos de al menos 32 caracteres y no versionar `.env`:
   ```powershell
   Copy-Item .env.example .env
   ```
2. Levantar los servicios:
   ```powershell
   docker compose up --build -d
   docker compose ps
   docker compose logs -f api worker
   ```
3. Interfaces locales (enlazadas exclusivamente a `127.0.0.1`):
   - **Dashboard**: http://localhost:8000 (y TLS local en https://localhost:8443 con certificado de desarrollo autofirmado)
   - **Swagger / OpenAPI**: http://localhost:8000/docs
   - **Panel RabbitMQ**: http://localhost:15672 (credenciales definidas en `.env` / `RABBITMQ_USER` y `RABBITMQ_PASS`)
   - **Grafana**: http://localhost:3000 (usuario `GRAFANA_USER`; dashboard `ShopFast - Operacion` provisionado automáticamente)
   - **Prometheus**: http://localhost:9090
   - **Métricas FastAPI**: http://localhost:8000/metrics
4. Para detener sin perder persistencia SQLite ni RabbitMQ:
   ```powershell
   docker compose down
   ```

---

## 3. CI/CD y despliegue EC2

GitHub Actions valida cada push y cada pull request hacia `main`: construye el stack, levanta los servicios y ejecuta las pruebas unitarias y de integración. Un push exitoso a `main` además copia la aplicación por SSH y ejecuta `docker compose up --build -d` en EC2.

Configurar estos secretos en **Settings → Secrets and variables → Actions**:

- `EC2_HOST`: IP pública o nombre DNS de la instancia.
- `EC2_USER`: usuario SSH con acceso a Docker y permiso de escritura en `/opt/shopfast`.
- `EC2_SSH_KEY`: clave privada SSH de despliegue.
- `EC2_KNOWN_HOSTS`: clave de host verificada de EC2 (entrada de `known_hosts`; comprobar su huella antes de guardarla).

Preparar una vez la instancia con Docker Engine y el complemento Docker Compose, crear `/opt/shopfast` con permisos para el usuario de despliegue y dejar un `.env` válido en ese directorio. Se puede partir de `.env.example`; no se copia ni sobrescribe durante los despliegues. La instancia debe permitir la conexión SSH desde el runner de GitHub Actions. No se debe abrir Prometheus ni Grafana al público: sus puertos están enlazados a loopback. Para acceder remotamente, usar un túnel SSH (por ejemplo, `ssh -L 3000:127.0.0.1:3000 -L 9090:127.0.0.1:9090 usuario@host`).

## 4. Estado de AWS / SageMaker y limitaciones declaradas

- **Estado actual**: Despliegue en **contingencia local Docker** por ausencia de credenciales/cuenta AWS autorizada en este entorno.
- **Adaptador preparado**: `app/inference.py` incluye soporte configurable mediante `INFERENCE_BACKEND=sagemaker`, `SAGEMAKER_ENDPOINT_NAME`, `AWS_REGION` y emisión opcional de métricas a CloudWatch (`CLOUDWATCH_ENABLED=true`).
- **Transparencia**: Mientras no exista cuenta/rol IAM autorizado, `GET /health` informa explícitamente `"Contingencia local activa (sin cuenta/permisos AWS SageMaker configurados)"` y no se reporta ni simula infraestructura cloud inexistente.
- **Adaptador de inventario**: Claramente identificado como `simulated_readonly` (`adaptador_inventario: "simulado_solo_lectura"`), respetando lotes de hasta `500` productos, cuota configurable (`25` req/s por defecto), comparación de revisión por producto y vigencia máxima de `300 s` desde la observación original.

---

## 5. Pruebas y reproducción del incidente

### Pruebas unitarias (dentro del contenedor `api`)
```powershell
docker compose exec api pytest -v tests/test_unit_rules.py
```

### Pruebas de integración reales (API + RabbitMQ + Worker + SQLite + TLS + caída antes de ACK)
```powershell
docker compose exec api pytest -v tests/test_integration.py
```

### Reproducción de `incidente.csv` (reloj lógico en segundos)
```powershell
docker compose exec api python tests/replay_incidente.py
```

### Variante AVA (reemplazar `N` por el número asignado por el docente; identificar cualquier `N` provisional como tal)
```powershell
docker compose exec api python tests/replay_incidente.py --ava-n 4
```

### Carga con Locust (para Integrante 03)
```powershell
pip install locust
locust -f tests/locustfile.py --host http://127.0.0.1:8000
```

---

## 6. Resumen de contratos API

- `GET /health` y `GET /ready`: estado de API, modelo (`shopfast-lr-1.0` / rollback `shopfast-baseline-0.9`), SQLite WAL y RabbitMQ.
- `POST /v1/recommendations`: requiere `Authorization: Bearer <API_AUTH_TOKEN>`. Recibe `usuario` (seudonimizado o `null`), `contexto`, `superficie`, `limite` (1–10). Devuelve `request_id`, `version_modelo`, `modo` (`personalizado` | `alternativo` | `vacio`), `productos` (IDs string ordenados por score desc / producto asc) y conteo/detalle de `exclusiones`.
- `POST /v1/events`: requiere `Authorization: Bearer <API_AUTH_TOKEN>`. Valida `fuente`, `id`, `tipo`, `producto`, `usuario`/`sesion`, `schema_version` y `correlation_id`. Confirma HTTP `202` únicamente tras confirmación síncrona del broker RabbitMQ.
- `GET /v1/traces/{request_id}` y `GET /v1/state`: consulta de trazas correlacionadas, estado de inventario, eventos deduplicados (`UNIQUE(fuente, event_id)`), entregas y rechazos de revisión.

### Autorización del ET

- `ADMIN_AUTH_TOKEN`: administración, simulación y todas las operaciones. Las pruebas de integración y replay utilizan este rol en un entorno de pruebas.
- `API_AUTH_TOKEN`: recomendaciones, eventos comerciales y consultas de estado. Locust usa este rol.
- `DASHBOARD_READ_TOKEN`: consultas de estado y trazas, sin escrituras.
- `GET /v1/auth/me`: devuelve el rol autenticado. Sin token: 401; token inválido o permisos insuficientes: 403. Los endpoints `/health`, `/ready`, `/docs` y la interfaz HTML siguen siendo públicos.
- Usar HTTPS para accesos remotos. No compartir el token administrativo con consumidores. Los tokens representan roles compartidos, no identidades individuales.
