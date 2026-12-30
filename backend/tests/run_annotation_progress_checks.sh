#!/usr/bin/env bash
# Disposable HTTP/PostgreSQL/filesystem verification. Never loads a production .env.
set -euo pipefail
BACKEND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RESULTS_DIR="${PROGRESS_RESULTS_DIR:-$BACKEND_DIR/../docs/implementation/evidence}"
TEST_IMAGE="${PROGRESS_TEST_IMAGE:-unified_platform-api}"
TEST_SUFFIX="$(date +%s)-$$"
TEST_NETWORK="annotation-progress-$TEST_SUFFIX"
TEST_DB="annotation-progress-db-$TEST_SUFFIX"
TEST_RUNNER="annotation-progress-runner-$TEST_SUFFIX"
TEST_WHEELS="$(mktemp -d)"
mkdir -p "$RESULTS_DIR"
cleanup() {
    docker rm -f "$TEST_RUNNER" "$TEST_DB" >/dev/null 2>&1 || true
    docker network rm "$TEST_NETWORK" >/dev/null 2>&1 || true
    rm -rf "$TEST_WHEELS"
}
trap cleanup EXIT
python -m pip download --dest "$TEST_WHEELS" 'pytest==8.3.5' 'pytest-asyncio==0.25.3'
docker network create --internal "$TEST_NETWORK" >/dev/null
docker run -d --name "$TEST_DB" --network "$TEST_NETWORK" --network-alias progress-db \
    --tmpfs /var/lib/postgresql/data:rw -e POSTGRES_HOST_AUTH_METHOD=trust \
    -e POSTGRES_DB=test_annotation_progress postgres:16-alpine >/dev/null
for attempt in {1..30}; do
    if docker exec "$TEST_DB" pg_isready -U postgres -d test_annotation_progress >/dev/null 2>&1; then break; fi
    sleep 1
done
docker run --rm --name "$TEST_RUNNER" --network "$TEST_NETWORK" \
    -v "$BACKEND_DIR:/workspace:ro" -v "$TEST_WHEELS:/wheels:ro" -v "$RESULTS_DIR:/results" \
    -w /workspace -e APP_ENV=test -e PYTHONDONTWRITEBYTECODE=1 \
    -e DATABASE_URL=postgresql+psycopg://postgres@progress-db:5432/test_annotation_progress \
    -e TEST_DATABASE_URL=postgresql+psycopg://postgres@progress-db:5432/test_annotation_progress \
    -e REDIS_URL=redis://127.0.0.1:1/15 -e PYTHONPATH=/tmp/progressdeps:/workspace \
    --entrypoint /bin/sh "$TEST_IMAGE" -ec '
        python -m pip install --target /tmp/progressdeps --no-index --find-links /wheels pytest pytest-asyncio
        /app/.venv/bin/python -m alembic upgrade head
        /app/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_cross_device_progress.py tests/test_progress_migration.py --junitxml=/results/annotation-progress.xml
    '
