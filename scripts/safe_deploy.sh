#!/usr/bin/env bash
# 更新现有实例。新安装使用 install.sh。本脚本不重建或重启 Redis。
set -euo pipefail
cd "$(dirname "$0")/.."

IDLE_TIMEOUT=900
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:18000/health/version}"
while (($#)); do
    case "$1" in
        --idle-timeout) IDLE_TIMEOUT="${2:?缺少超时秒数}"; shift 2 ;;
        *) echo "不支持的参数 $1" >&2; exit 2 ;;
    esac
done
[[ "$IDLE_TIMEOUT" =~ ^[1-9][0-9]{0,4}$ ]] || { echo "超时秒数无效" >&2; exit 2; }
git diff --quiet HEAD -- || { echo "存在未提交修改，拒绝覆盖线上版本" >&2; exit 2; }

redis_cli() { docker compose exec -T redis redis-cli --raw "$@" | tr -d '\r'; }
running_image() {
    local container
    container="$(docker compose ps -q "$1")"
    [[ -n "$container" ]] || return 1
    docker inspect --format '{{.Image}}' "$container"
}
GIT_SHA="$(git rev-parse --short HEAD)"
BUILD_TIME="$(date -u +%FT%TZ)"
export GIT_SHA BUILD_TIME
old_web="$(running_image web)"
old_worker="$(running_image worker)"
previous="rollback-$(date -u +%Y%m%d%H%M%S)"
docker image tag "$old_web" "epic-kiosk-web:$previous"
docker image tag "$old_worker" "epic-kiosk-worker:$previous"
echo "Web 和 Worker 已保留回滚镜像 $previous"

# 独立发布锁。构建期间继续处理任务，切换前才暂停取队列。
owner="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
release() {
    redis_cli EVAL 'if redis.call("GET",KEYS[1])==ARGV[1] then return redis.call("DEL",KEYS[1]) end return 0' \
        1 "$1" "$owner" >/dev/null
}
if [[ "$(redis_cli SET deploy:lock "$owner" NX EX "$((IDLE_TIMEOUT + 7200))")" != OK ]]; then
    echo "无法获取发布锁" >&2
    exit 3
fi
switching=0
built=0
cleanup() {
    local rc=$?
    trap - EXIT
    set +e
    if ((rc != 0 && built == 1)); then
        echo "更新失败，恢复本地镜像标签" >&2
        if docker image tag "$old_web" epic-kiosk-web:local &&
           docker image tag "$old_worker" epic-kiosk-worker:local; then
            if ((switching == 1)); then
                docker compose up -d --no-deps --no-build --wait --wait-timeout 180 web worker &&
                    [[ "$(running_image web)" == "$old_web" && "$(running_image worker)" == "$old_worker" ]] &&
                    echo "已恢复两个旧容器并通过健康检查" ||
                    echo "回滚未通过健康检查，请立即核对容器状态" >&2
            fi
        else
            echo "恢复镜像标签失败，请按保留的镜像核对状态" >&2
        fi
    fi
    release deploy:pause || echo "暂停标志释放失败，将按 TTL 到期" >&2
    release deploy:lock || echo "发布锁释放失败，将按 TTL 到期" >&2
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
built=1
docker compose build web worker
new_web="$(docker image inspect --format '{{.Id}}' epic-kiosk-web:local)"
new_worker="$(docker image inspect --format '{{.Id}}' epic-kiosk-worker:local)"
WEB_IMAGE="$new_web" WORKER_IMAGE="$new_worker" ./scripts/predeploy_check.sh
if [[ "$(redis_cli SET deploy:pause "$owner" NX EX "$((IDLE_TIMEOUT + 600))")" != OK ]]; then
    echo "无法暂停队列，退出" >&2
    exit 3
fi

idle() {
    local processes count
    processes="$(docker compose top worker)" || return 1
    [[ -n "$processes" && "$processes" != *app/deploy.py* ]] || return 1
    [[ "$(redis_cli EXISTS active_task:info)" == 0 ]] || return 1
    # 不能只查进程。旧 Worker 可能还在取队列或已开始收尾。
    count="$(docker compose exec -T web python3 -c '
import os, sqlite3
path = os.path.join(os.environ.get("DATA_DIR", "/app/data"), "kiosk.db")
with sqlite3.connect("file:" + path + "?mode=ro", uri=True) as conn:
    print(conn.execute("SELECT count(*) FROM task_runs WHERE state=?", ("running",)).fetchone()[0])
')" || return 1
    [[ "$count" == 0 ]]
}
deadline=$((SECONDS + IDLE_TIMEOUT))
while ! idle; do
    if ((SECONDS >= deadline)); then
        echo "等待任务空闲超时，未重启容器" >&2
        exit 3
    fi
    remaining=$((deadline - SECONDS))
    if ((remaining > 0)); then sleep "$((remaining < 5 ? remaining : 5))"; fi
done
[[ "$(redis_cli GET deploy:lock)" == "$owner" && "$(redis_cli GET deploy:pause)" == "$owner" ]]
[[ "$(git rev-parse --short HEAD)" == "$GIT_SHA" ]]
[[ "$(docker image inspect --format '{{.Id}}' epic-kiosk-web:local)" == "$new_web" ]]
[[ "$(docker image inspect --format '{{.Id}}' epic-kiosk-worker:local)" == "$new_worker" ]]
git diff --quiet HEAD --
switching=1
docker compose up -d --no-deps --no-build --wait --wait-timeout 180 web worker
[[ "$(running_image web)" == "$new_web" && "$(running_image worker)" == "$new_worker" ]]
curl --max-time 8 -fsS "$HEALTH_URL" | python3 -c '
import json, os, sys, tomllib
with open("pyproject.toml", "rb") as f:
    version = tomllib.load(f)["project"]["version"]
expected = {"version": version, "git_sha": os.environ["GIT_SHA"], "build_time": os.environ["BUILD_TIME"]}
actual = json.load(sys.stdin)
if not all(actual.get(key)==value for key,value in expected.items()):
    raise SystemExit("线上版本与构建信息不符")
print("已验证版本", version, expected["git_sha"])
'
echo "Web 和 Worker 健康检查通过"
