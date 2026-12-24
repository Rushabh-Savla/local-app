#!/usr/bin/env bash
# Disposable PostgreSQL + real backend handlers; internal network cannot reach production.
set -euo pipefail
CLIENT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_DIR="${ANNOTATION_BACKEND_CHECKOUT:-/home/easemyai/datanexus-progress-fix}/backend"
RESULTS_DIR="${PROGRESS_RESULTS_DIR:-$CLIENT_DIR/qa/progress-evidence}"
SUFFIX="$(date +%s)-$$"
NETWORK="local-progress-$SUFFIX"
DATABASE="local-progress-db-$SUFFIX"
RUNNER="local-progress-tests-$SUFFIX"
WHEELS="$(mktemp -d)"
mkdir -p "$RESULTS_DIR"
cleanup() {
    docker rm -f "$RUNNER" "$DATABASE" >/dev/null 2>&1 || true
    docker network rm "$NETWORK" >/dev/null 2>&1 || true
    rm -rf "$WHEELS"
}
trap cleanup EXIT
python3 -m pip download --dest "$WHEELS" 'pytest==8.3.5' 'pytest-asyncio==0.25.3' 'watchdog==6.0.0'
docker network create --internal "$NETWORK" >/dev/null
docker run -d --name "$DATABASE" --network "$NETWORK" --network-alias progress-db \
    --tmpfs /var/lib/postgresql/data:rw -e POSTGRES_HOST_AUTH_METHOD=trust \
    -e POSTGRES_DB=test_local_annotation_progress postgres:16-alpine >/dev/null
for attempt in {1..30}; do
    if docker exec "$DATABASE" pg_isready -U postgres -d test_local_annotation_progress >/dev/null 2>&1; then break; fi
    sleep 1
done
docker run --rm --name "$RUNNER" --network "$NETWORK" \
    -v "$BACKEND_DIR:/backend:ro" -v "$CLIENT_DIR:/client:ro" -v "$WHEELS:/wheels:ro" -v "$RESULTS_DIR:/results" \
    -w /backend -e APP_ENV=test -e PYTHONDONTWRITEBYTECODE=1 \
    -e DATABASE_URL=postgresql+psycopg://postgres@progress-db:5432/test_local_annotation_progress \
    -e TEST_DATABASE_URL=postgresql+psycopg://postgres@progress-db:5432/test_local_annotation_progress \
    -e REDIS_URL=redis://127.0.0.1:1/15 -e PYTHONPATH=/tmp/testdeps:/backend:/client \
    -e ANNOTATION_DISPOSABLE_BACKEND=/backend \
    --entrypoint /bin/sh unified_platform-api -ec '
        python -m pip install --target /tmp/testdeps --no-index --find-links /wheels pytest pytest-asyncio watchdog
        /app/.venv/bin/python -m alembic upgrade head
        /app/.venv/bin/python -m pytest -q -p no:cacheprovider /client/tests/test_progress_backend.py --junitxml=/results/backend.xml
    '
