#!/usr/bin/env bash
# 容器统一使用临时数据、临时密钥、隔离网络，不挂载业务数据。
set -euo pipefail
cd "$(dirname "$0")/.."

suites=(test_integrity test_worker_lifecycle test_safety test_api_contracts test_queue_delivery worker_image_checks)
for suite in "${suites[@]}"; do
    test -s "tests/$suite.py" || { echo "缺少回归测试 tests/$suite.py" >&2; exit 1; }
done
python3 -m py_compile app/services/epic_games_service.py worker.py
sources=(main.py worker.py app/*.py app/services/*.py app/services/captcha/*.py scripts/*.py)
for suite in "${suites[@]}"; do sources+=("tests/$suite.py"); done
python3 -m py_compile "${sources[@]}"
if command -v ruff >/dev/null; then
    ruff check --select F821,F811,E9 "${sources[@]}"
else
    python3 -m ruff check --select F821,F811,E9 "${sources[@]}"
fi
for script in install.sh scripts/*.sh; do bash -n "$script"; done

compose=(docker compose)
if [[ ! -e .env ]]; then compose+=(--env-file .env.example); fi
"${compose[@]}" config -q
web="${WEB_IMAGE:-epic-kiosk-web:local}"
worker="${WORKER_IMAGE:-epic-kiosk-worker:local}"
redis_image="$("${compose[@]}" config --images | grep -E '^redis[:@]' | head -1)"
for image in "$worker" "$web" "$redis_image"; do
    docker image inspect "$image" >/dev/null || { echo "缺少本地测试镜像 $image" >&2; exit 1; }
done

EPIC_CREDENTIAL_KEYS="$(python3 -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
INTERNAL_API_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe())')"
export EPIC_CREDENTIAL_KEYS INTERNAL_API_TOKEN
common=(
    --rm --network none --user 1002:1002 --read-only
    -v "$PWD/tests:/app/tests:ro" -v "$PWD/templates:/app/templates:ro"
    -v "$PWD/worker.py:/app/worker.py:ro" -v "$PWD/main.py:/app/main.py:ro"
    -v "$PWD/pyproject.toml:/app/pyproject.toml:ro"
    --tmpfs /app/data:uid=1002,gid=1002,size=64m --tmpfs /tmp:mode=1777,size=128m
    -w /app -e PYTHONPATH=/app:/app/app -e PYTHONDONTWRITEBYTECODE=1 -e DATA_DIR=/app/data
    -e EPIC_CREDENTIAL_KEYS -e INTERNAL_API_TOKEN -e ENABLE_APSCHEDULER=false
    -e ALERT_WEBHOOK_URL= --entrypoint python3
)
# 切勿把 app/volumes 随源码绑定进测试容器。
for source in app/{alerts,queue_ops,secure_store,utils,safety}.py app/services/captcha/solver.py; do
    common+=(-v "$PWD/$source:/app/$source:ro")
done
run_suite() {
    local image="$1" suite="$2"
    shift 2
    docker run "${common[@]}" "$@" "$image" -m unittest discover -s tests -p "$suite.py"
}
for suite in test_integrity test_worker_lifecycle test_safety; do
    run_suite "$worker" "$suite"
done
run_suite "$web" test_api_contracts

# 使用镜像自带源码验证安装结果。此处不挂载 app，不读写本机浏览器资料。
docker run --rm --network none --user 1002:1002 --read-only \
    -v "$PWD/tests:/app/tests:ro" \
    --tmpfs /app/data:uid=1002,gid=1002,size=64m --tmpfs /tmp:mode=1777,size=128m \
    --tmpfs /app/app/volumes:uid=1002,gid=1002,size=64m \
    --tmpfs /usr/local/lib/python3.12/site-packages/hcaptcha_challenger/logs:uid=1002,gid=1002,size=16m \
    -w /app -e PYTHONPATH=/app:/app/app -e PYTHONDONTWRITEBYTECODE=1 -e DATA_DIR=/app/data \
    -e EPIC_CREDENTIAL_KEYS -e INTERNAL_API_TOKEN -e ENABLE_APSCHEDULER=false \
    -e GEMINI_API_KEY=not_used -e HOME=/tmp -e MPLCONFIGDIR=/tmp/matplotlib -e ALERT_WEBHOOK_URL= \
    --entrypoint python3 "$worker" -m unittest discover -s tests -p worker_image_checks.py

# 临时 Redis 只监听独立匿名卷中的 Unix socket，容器退出时 Docker 自动回收卷。
test_redis="$(docker run --rm -d --network none -v /test-redis --tmpfs /data:size=16m \
    --entrypoint redis-server "$redis_image" --port 0 --save '' --appendonly no \
    --unixsocket /test-redis/kiosk-test.sock --unixsocketperm 777)"
trap 'docker stop "$test_redis" >/dev/null' EXIT
for i in {1..20}; do
    if docker exec "$test_redis" redis-cli -s /test-redis/kiosk-test.sock ping 2>/dev/null | grep -q PONG; then
        break
    fi
    sleep 0.25
done
run_suite "$worker" test_queue_delivery --volumes-from "$test_redis" \
    -e KIOSK_TEST_REDIS_SOCKET=/test-redis/kiosk-test.sock
echo "预发布检查通过"
