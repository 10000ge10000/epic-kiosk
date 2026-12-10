#!/usr/bin/env bash
# 安全部署：暂停取任务 → 等领取进程空闲 → 构建 → 重启 web/worker → 校验版本 → 恢复。
#
# 等待空闲超时时直接退出（非 0），不会打断正在结账的任务；暂停标记也会撤销。
# 用法：scripts/safe_deploy.sh [--skip-check] [--idle-timeout 秒]
set -euo pipefail
cd "$(dirname "$0")/.."

IDLE_TIMEOUT=900
SKIP_CHECK=0
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:18000/health/version}"
PAUSE_KEY="breaker:proxy_pool"

while [ $# -gt 0 ]; do
    case "$1" in
        --skip-check) SKIP_CHECK=1 ;;
        --idle-timeout) IDLE_TIMEOUT="$2"; shift ;;
        *) echo "未知参数: $1" >&2; exit 2 ;;
    esac
    shift
done

redis_cli() { docker compose exec -T redis redis-cli "$@"; }
claim_processes() { docker compose top worker 2>/dev/null | grep -c '[a]pp/deploy.py' || true; }

if [ "$SKIP_CHECK" -eq 0 ]; then
    ./scripts/predeploy_check.sh
fi

GIT_SHA="$(git rev-parse --short HEAD)$(git diff --quiet HEAD -- . ':!data' 2>/dev/null || echo -dirty)"
BUILD_TIME="$(date -u +%FT%TZ)"
export GIT_SHA BUILD_TIME
echo "构建 web/worker: ${GIT_SHA} ${BUILD_TIME}"
docker compose build web worker

# 已有真实熔断时不覆盖、也不在结束时删除。
PAUSED_BY_US=0
if [ "$(redis_cli EXISTS "$PAUSE_KEY" | tr -d '\r')" = "0" ]; then
    redis_cli SET "$PAUSE_KEY" deploy_pause EX $((IDLE_TIMEOUT + 600)) >/dev/null
    PAUSED_BY_US=1
fi
release_pause() {
    if [ "$PAUSED_BY_US" -eq 1 ]; then
        redis_cli DEL "$PAUSE_KEY" >/dev/null || true
    fi
}
trap release_pause EXIT

echo "等待领取进程空闲（最长 ${IDLE_TIMEOUT}s）..."
deadline=$(( $(date +%s) + IDLE_TIMEOUT ))
while :; do
    n="$(claim_processes)"
    [ "$n" = "0" ] && break
    if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "仍有 ${n} 个领取进程在运行，放弃本次部署（未重启）" >&2
        exit 3
    fi
    sleep 10
done

docker compose up -d web worker

for _ in $(seq 1 30); do
    version="$(curl -fsS "$HEALTH_URL" 2>/dev/null || true)"
    if printf '%s' "$version" | grep -q "\"build_time\":\"${BUILD_TIME}\""; then
        echo "部署完成: ${version}"
        exit 0
    fi
    sleep 2
done
echo "新版本未在 ${HEALTH_URL} 生效，请检查容器日志" >&2
exit 4
