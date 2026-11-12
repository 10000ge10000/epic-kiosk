#!/usr/bin/env bash
# 发布前门禁：全部通过才允许 docker compose build / up。
# py_compile 抓不到未定义名称，所以必须同时跑 ruff 的 F821。
set -euo pipefail
cd "$(dirname "$0")/.."

SOURCES=(main.py worker.py app)

python3 -m py_compile main.py worker.py app/*.py app/services/*.py

if command -v ruff >/dev/null 2>&1; then
    ruff check --select F821,F811,E9 "${SOURCES[@]}"
elif python3 -m ruff --version >/dev/null 2>&1; then
    python3 -m ruff check --select F821,F811,E9 "${SOURCES[@]}"
else
    echo "缺少 ruff：请先安装，未做静态检查不允许发布" >&2
    exit 1
fi

COMMON=(
    -v "$PWD/app:/app/app:ro" -v "$PWD/tests:/app/tests:ro"
    --tmpfs /app/data:uid=1002,gid=1002,size=64m
    --network none -w /app
    -e PYTHONPATH=/app:/app/app -e DATA_DIR=/app/data
    -e EPIC_CREDENTIAL_KEYS=9QKUvZF-uPSzD4suKpprhwUTUyoj5nrR9BgeJeAs5mM=
    -e INTERNAL_API_TOKEN=test
)

# test_security_queue 需要 fastapi，只能在 web 镜像跑。
WORKER_TESTS=()
for file in tests/test_*.py; do
    module="$(basename "$file" .py)"
    [ "$module" = "test_security_queue" ] || WORKER_TESTS+=("tests.$module")
done

docker run --rm "${COMMON[@]}" \
    -v "$PWD/worker.py:/app/worker.py:ro" -v "$PWD/scripts:/app/scripts:ro" \
    --tmpfs /usr/local/lib/python3.12/site-packages/hcaptcha_challenger/logs:uid=1002,gid=1002,size=16m \
    -e GEMINI_API_KEY=not_used \
    --entrypoint python3 epic-kiosk-worker:local \
    -m unittest "${WORKER_TESTS[@]}"

docker run --rm "${COMMON[@]}" \
    -v "$PWD/main.py:/app/main.py:ro" -e ENABLE_APSCHEDULER=false \
    --entrypoint python3 epic-kiosk-web:local -m unittest tests.test_security_queue

docker compose config -q
echo "预发布检查通过"
