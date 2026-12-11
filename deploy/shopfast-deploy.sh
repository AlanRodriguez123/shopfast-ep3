#!/usr/bin/env bash

set -Eeuo pipefail

REPO="/home/ubuntu/shopfast-ep3"
APP="$REPO/shopfast-ep3"
STATE="/var/lib/shopfast-deploy"
PROJECT="shopfast-ep3"
REMOTE="https://github.com/AlanRodriguez123/shopfast-ep3.git"

MODE="${1:---deploy}"

log() {
    printf '[%s] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"
}

if [[ "$MODE" != "--deploy" && "$MODE" != "--check" ]]; then
    log "Argumento no reconocido."
    exit 1
fi

exec 9>"$STATE/deploy.lock"

if ! flock -n 9; then
    log "Ya existe un despliegue en ejecucion."
    exit 0
fi

cd "$REPO"

if [[ -f "$STATE/pending" ]]; then
    log "Existe un despliegue interrumpido. Revisar antes de continuar."
    exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
    log "Repositorio de produccion con cambios locales. Despliegue cancelado."
    exit 1
fi

if [[ ! -s "$APP/.env" ]]; then
    log "No existe un .env de produccion valido."
    exit 1
fi

git check-ignore -q shopfast-ep3/.env

CURRENT="$(git rev-parse HEAD)"

log "Commit actual: $CURRENT"
log "Consultando rama main..."

GIT_TERMINAL_PROMPT=0 \
    git -c credential.helper= fetch --no-tags \
    "$REMOTE" refs/heads/main

TARGET="$(git rev-parse FETCH_HEAD)"

log "Commit remoto: $TARGET"

if [[ "$CURRENT" == "$TARGET" ]]; then
    log "Produccion ya esta actualizada."
    exit 0
fi

if ! git merge-base --is-ancestor "$CURRENT" "$TARGET"; then
    log "Historial divergente. Se requiere revision manual."
    exit 1
fi

if [[ -f "$STATE/failed" ]] && \
   [[ "$(cat "$STATE/failed")" == "$TARGET" ]]; then
    log "Este commit fallo anteriormente. No se reintentara automaticamente."
    exit 0
fi

if git cat-file -e "$TARGET:shopfast-ep3/.env" 2>/dev/null; then
    log "ERROR: el commit contiene un .env versionado."
    exit 1
fi

log "Verificando GitHub Actions..."

if CI_RUN="$(python3 - "$TARGET" <<'PY'
import json
import sys
import urllib.request

sha = sys.argv[1]

base = (
    "https://api.github.com/repos/"
    "AlanRodriguez123/shopfast-ep3"
)

def get(url):
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ShopFast-EC2-CD"
        }
    )
    with urllib.request.urlopen(request, timeout=20) as r:
        return json.load(r)

url = (
    base + "/actions/workflows/ci-cd.yml/runs"
    "?branch=main&event=push&per_page=10&head_sha=" + sha
)

runs = get(url)["workflow_runs"]

runs = [
    r for r in runs
    if r["head_sha"] == sha
    and r["head_branch"] == "main"
    and r["event"] == "push"
]

if not runs:
    sys.exit(3)

run = max(runs, key=lambda r: r["id"])

if run["status"] != "completed":
    sys.exit(3)

if run["conclusion"] != "success":
    sys.exit(3)

jobs = get(
    base + "/actions/runs/"
    + str(run["id"]) + "/jobs?filter=latest"
)["jobs"]

if not any(
    j["name"] == "Build and test"
    and j["conclusion"] == "success"
    for j in jobs
):
    sys.exit(3)

print(run["id"])
PY
)"; then
    log "CI aprobado. GitHub Actions run: $CI_RUN"
else
    RC=$?

    if [[ "$RC" == "3" ]]; then
        log "El commit todavia no tiene un CI exitoso."
        exit 0
    fi

    log "No fue posible verificar GitHub Actions."
    exit 1
fi

if [[ "$MODE" == "--check" ]]; then
    log "Modo comprobacion: commit autorizado."
    log "No se modificaron archivos ni contenedores."
    exit 0
fi

compose() {
    docker compose \
        --project-name "$PROJECT" \
        --project-directory "$APP" \
        --env-file "$APP/.env" \
        -f "$APP/compose.yaml" -f /etc/shopfast/compose.rabbitmq.yaml "$@"
}

deploy_stack() {
    compose config --quiet &&
    compose up -d --build --remove-orphans \
        --wait --wait-timeout 180
}

check_health() {
    curl -fsS --max-time 15 \
        http://127.0.0.1:8000/health |
        python3 -c '
import json, sys
data = json.load(sys.stdin)
sys.exit(0 if data.get("status") == "ok" else 1)
' &&
    curl -fsS --max-time 15 \
        --connect-to 3.15.194.230:443:127.0.0.1:443 \
        https://3.15.194.230/health >/dev/null
}

check_monitoring() {
    for attempt in $(seq 1 15); do
        if curl -fs --max-time 5 \
            'http://127.0.0.1:9090/api/v1/query?query=up' |
            python3 -c '
import json, sys
data = json.load(sys.stdin)
result = data.get("data", {}).get("result", [])
sys.exit(0 if any(
    float(r["value"][1]) == 1 for r in result
) else 1)
' &&
            curl -fs --max-time 5 \
                http://127.0.0.1:3000/api/health >/dev/null
        then
            log "Prometheus y Grafana operativos."
            return 0
        fi

        sleep 5
    done

    return 1
}

log "Iniciando despliegue de $TARGET"

printf '%s %s\n' "$CURRENT" "$TARGET" > "$STATE/pending"

if git switch --detach "$TARGET" &&
   deploy_stack &&
   check_health &&
   check_monitoring
then
    printf '%s\n' "$TARGET" > "$STATE/last_success"
    rm -f "$STATE/pending" "$STATE/failed"

    log "DEPLOY SUCCESS"
    log "Commit desplegado: $TARGET"
    log "GitHub Actions run: $CI_RUN"
    log "Health check: OK"

    compose ps

    exit 0
fi

log "DEPLOY FAILED. Iniciando rollback..."

if git switch --detach "$CURRENT" &&
   deploy_stack &&
   check_health
then
    printf '%s\n' "$TARGET" > "$STATE/failed"
    rm -f "$STATE/pending"

    log "ROLLBACK SUCCESS"
    log "Commit restaurado: $CURRENT"
else
    log "ROLLBACK FAILED. Se requiere intervencion manual."
fi

exit 1
