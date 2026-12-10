import os
import time
import json
import redis
import subprocess
import requests
import re
import shutil
import glob
import socket
import selectors
import signal
import traceback
import queue
import threading
import hashlib
from contextlib import suppress
from pathlib import Path

from app.alerts import send_alert
from app.secure_store import (
    CredentialCipher,
    account_ref,
    connect,
    cycle_run_dispatch_status,
    load_task_context,
    mark_cycle_complete_if_ready,
    read_secret,
    record_game_result,
    safe_profile_path,
    task_cycle_is_active,
    task_run_is_terminal,
    update_task,
)

# Redis
redis_host = os.getenv("REDIS_HOST", "localhost")
REDIS_SOCKET_TIMEOUT_SECONDS = max(
    15, int(os.getenv("REDIS_SOCKET_TIMEOUT_SECONDS", "20"))
)
# BLPOP 的服务端等待时间是 10 秒，客户端 socket timeout 必须更长，
# 否则空闲队列时会把正常的 nil 等待误判成 TimeoutError。
r = redis.Redis(
    host=redis_host,
    port=6379,
    decode_responses=True,
    socket_connect_timeout=5,
    socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
)
WEB_BASE_URL = "http://web:8000"
WEB_API_URL = f"{WEB_BASE_URL}/api/report_game"
NUKE_API_URL = f"{WEB_BASE_URL}/api/nuke_account" # 核弹接口
INTERNAL_API_TOKEN = read_secret("INTERNAL_API_TOKEN", "INTERNAL_API_TOKEN_FILE")
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "kiosk.db"))
TASK_TIMEOUT_SECONDS = int(os.getenv("TASK_TIMEOUT_SECONDS", "900"))
TASK_SOFT_TIMEOUT_SECONDS = int(os.getenv("TASK_SOFT_TIMEOUT_SECONDS", "480"))
# 锁的存活时间只需覆盖「一次任务执行 + 最长一次延迟重试等待」，
# 而不是一整天。线上实测最长单次任务 2790 秒、绝大多数在 116 秒左右，
# 最长的延迟重试是 captcha 的 7200 秒。取 9000 秒留有余量。
# 此前的 86400 会把任何一次锁泄漏都放大成整整一天的账号不可用，
# 而系统里并没有任何解锁入口。
TASK_LOCK_SECONDS = int(os.getenv("TASK_LOCK_SECONDS", "9000"))
TASK_MIN_GAME_BUDGET_SECONDS = int(os.getenv("TASK_MIN_GAME_BUDGET_SECONDS", "180"))
BROWSER_TASK_CONCURRENCY = max(1, int(os.getenv("BROWSER_TASK_CONCURRENCY", "1")))
ORDER_HISTORY_FAILURE_COOLDOWN_SECONDS = max(
    0, int(os.getenv("ORDER_HISTORY_FAILURE_COOLDOWN_SECONDS", "60"))
)
PAGE_TIMEOUT_RETRY_DELAY_SECONDS = max(
    60, int(os.getenv("PAGE_TIMEOUT_RETRY_DELAY_SECONDS", "600"))
)

IMAGES_DIR = os.path.join(DATA_DIR, "images")
os.makedirs(IMAGES_DIR, exist_ok=True)

# 定义清理路径
PATHS_TO_CHECK = [
    os.path.join(DATA_DIR, "user_data"),
    "/app/app/volumes/user_data"
]

# ============================================================
# 🌐 WARP 代理配置
# 🌐 双层双池代理配置 (Tiered Dual-Pool Proxy)
# ============================================================
WARP_PROXY_HOST = os.getenv("WARP_PROXY_HOST", "epic-warp")
WARP_PROXY_START_PORT = int(os.getenv("WARP_PROXY_START_PORT", os.getenv("WARP_PROXY_PORT", "19000")))
WARP_PROXY_COUNT = max(1, int(os.getenv("WARP_PROXY_COUNT", "1")))
# 主代理池 (Primary: Cloudflare WARP 容器，优先使用干净原生出口)
WARP_PRIMARY_HOST = os.getenv("WARP_PRIMARY_HOST", os.getenv("WARP_PROXY_HOST", "zen-warp-1"))
WARP_PRIMARY_START_PORT = int(os.getenv("WARP_PRIMARY_START_PORT", os.getenv("WARP_PROXY_START_PORT", "19000")))
WARP_PRIMARY_COUNT = max(1, int(os.getenv("WARP_PRIMARY_COUNT", os.getenv("WARP_PROXY_COUNT", "16"))))

# 备用代理池 (Fallback: 机场多国商用代理池，当 WARP 全网受风控时无缝兜底)
WARP_FALLBACK_HOST = os.getenv("WARP_FALLBACK_HOST", "zen-airport-proxy")
WARP_FALLBACK_START_PORT = int(os.getenv("WARP_FALLBACK_START_PORT", "19025"))
WARP_FALLBACK_COUNT = max(1, int(os.getenv("WARP_FALLBACK_COUNT", "27")))
ENABLE_PROXY_FALLBACK_POOL = os.getenv("ENABLE_PROXY_FALLBACK_POOL", "true").lower() in ("true", "1", "yes", "on")


def _load_proxy_slots() -> list[dict]:
    """按 PROXY_POOLS_JSON 生成扁平槽位池。

    配置示例（按优先级排列）：
        [{"name":"warp","host":"zen-warp-1","start_port":19000,"count":16},
         {"name":"airport","host":"epic-airport-proxy","start_port":19200,"count":61}]
    未配置时返回空列表，保持旧版 primary/fallback 两段式逻辑。
    """
    raw = os.getenv("PROXY_POOLS_JSON", "").strip()
    if not raw:
        return []
    try:
        pools = json.loads(raw)
    except (TypeError, ValueError):
        print("PROXY_POOLS_JSON 解析失败，回退旧版双池配置")
        return []
    slots: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for pool in pools if isinstance(pools, list) else []:
        if not isinstance(pool, dict) or not bool(pool.get("enabled", True)):
            continue
        name = str(pool.get("name") or "proxy")
        host = str(pool.get("host") or "").strip()
        start = int(pool.get("start_port", 0))
        count = max(0, int(pool.get("count", 0)))
        if not host or count <= 0:
            continue
        for offset in range(count):
            key = (host, start + offset)
            if key in seen:
                continue
            seen.add(key)
            slots.append({"pool": name, "host": host, "port": start + offset})
    return slots


PROXY_SLOTS = _load_proxy_slots()
PROXY_SLOT_COUNT = len(PROXY_SLOTS)

# 保持原有单一变量兼容引用
WARP_PROXY_HOST = WARP_PRIMARY_HOST
WARP_PROXY_START_PORT = WARP_PRIMARY_START_PORT
WARP_PROXY_COUNT = WARP_PRIMARY_COUNT
WARP_CONTROL_URL_TEMPLATE = os.getenv("WARP_CONTROL_URL_TEMPLATE", "").strip()
WARP_CONTROL_RESTART_RETRIES = int(os.getenv("WARP_CONTROL_RESTART_RETRIES", "3"))
WARP_CONTROL_RESTART_BACKOFF_SECONDS = int(os.getenv("WARP_CONTROL_RESTART_BACKOFF_SECONDS", "5"))
WARP_CONTAINER_FALLBACK_RESTARTS = int(os.getenv("WARP_CONTAINER_FALLBACK_RESTARTS", "1"))
WARP_MAX_RETRIES = 5  # 最大重启次数
EPIC_TEST_URL = "https://store.epicgames.com/en-US/"
EPIC_TEST_TIMEOUT = 10  # 秒

# ============================================================
# 验证码失败恢复策略
# ============================================================
RETRY_QUEUE = "task_retry_queue"
SCHEDULED_TASK_QUEUE = "task_scheduled_queue"
COOKIE_INVALID_MAX_RETRIES = int(os.getenv("COOKIE_INVALID_MAX_RETRIES", "1"))
WARP_RESTART_COOLDOWN_SECONDS = int(os.getenv("WARP_RESTART_COOLDOWN_SECONDS", "300"))
TASK_SPACING_SECONDS = int(os.getenv("TASK_SPACING_SECONDS", "10"))
PID_WARN_THRESHOLD = int(os.getenv("PID_WARN_THRESHOLD", "250"))
ZOMBIE_WARN_THRESHOLD = int(os.getenv("ZOMBIE_WARN_THRESHOLD", "1"))
RESIDUAL_PROCESS_PATTERNS = (
    "app/deploy.py",
    "xvfb-run",
    "Xvfb",
    "firefox",
    "camoufox",
    "playwright",
)
_sigchld_seen = False
WORKER_METRICS: dict[str, int] = {
    "page_goto_timeout_total": 0,
    "unhandled_asyncio_future_total": 0,
}


def _metric_inc(name: str, value: int = 1) -> None:
    WORKER_METRICS[name] = WORKER_METRICS.get(name, 0) + value


def task_redis_key(run_id: str, field: str) -> str:
    return f"task:{run_id}:{field}"


def set_task_feedback(
    task_data: dict,
    *,
    status: str | None = None,
    result: str | None = None,
    hint: str | None = None,
    state: str | None = None,
    error_type: str | None = None,
) -> None:
    run_id = task_data["run_id"]
    if status is not None:
        r.set(task_redis_key(run_id, "status"), status, ex=TASK_LOCK_SECONDS)
        ref = account_ref(task_data.get("email"))
        record_task_log(run_id, f"[acct-{ref}] {status}")
    if result is not None:
        r.set(task_redis_key(run_id, "result"), result, ex=TASK_LOCK_SECONDS)
    if hint is not None:
        r.set(task_redis_key(run_id, "hint"), hint, ex=TASK_LOCK_SECONDS)
    update_task(
        DB_PATH,
        run_id,
        state=state,
        error_type=error_type,
        status_message=status,
        hint=hint,
        retry_data=task_data.get("retry_data"),
    )


def redact_log_line(line: str, email: str = "", password: str = "") -> str:
    safe = line
    if email:
        safe = safe.replace(email, f"acct-{account_ref(email)}")
    if password:
        safe = safe.replace(password, "<redacted>")
    safe = re.sub(
        r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+",
        lambda m: f"acct-{account_ref(m.group(0))}",
        safe,
    )
    safe = re.sub(
        r"(?i)(authorization|api[_-]?key|cookie|token|password|secret)(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2<redacted>",
        safe,
    )
    safe = re.sub(r"\b[A-Za-z0-9_-]{80,}\b", "<token>", safe)
    safe = re.sub(r"http://(?:warp|\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}):\d+", "http://<proxy>", safe)
    return safe


def record_task_log(run_id: str, line: str) -> None:
    safe = redact_log_line(line)
    try:
        r.rpush(f"task:{run_id}:logs", safe)
        r.rpush("active_task:logs", safe)
        r.ltrim("active_task:logs", -100, -1)
        r.ltrim(f"task:{run_id}:logs", -200, -1)
        r.expire("active_task:logs", 1800)
        r.expire(f"task:{run_id}:logs", 1800)
    except Exception:
        pass


def _mark_sigchld(signum, frame):
    global _sigchld_seen
    _sigchld_seen = True


with suppress(Exception):
    signal.signal(signal.SIGCHLD, _mark_sigchld)


def _read_text(path: str, default: str = "unknown") -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip() or default
    except OSError:
        return default


def collect_process_metrics() -> dict[str, int]:
    """Return lightweight process counts for worker health logs."""
    process_count = 0
    zombie_count = 0
    with suppress(OSError):
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            process_count += 1
            status = _read_text(os.path.join(entry.path, "stat"), "")
            parts = status.split()
            if len(parts) > 2 and parts[2] == "Z":
                zombie_count += 1
    return {"process_count": process_count, "zombie_count": zombie_count}


def log_worker_runtime_health(prefix: str = "worker") -> dict[str, int]:
    metrics = collect_process_metrics()
    print(
        f"📊 [{prefix}] process_count={metrics['process_count']} "
        f"zombie_count={metrics['zombie_count']}"
    )
    if metrics["process_count"] >= PID_WARN_THRESHOLD:
        print(f"⚠️ [{prefix}] PID 数接近上限: {metrics['process_count']}/{PID_WARN_THRESHOLD}")
    if metrics["zombie_count"] >= ZOMBIE_WARN_THRESHOLD:
        print(f"⚠️ [{prefix}] 检测到 zombie 进程: {metrics['zombie_count']}")
    return metrics


def log_worker_boot_info() -> None:
    pid1_cmdline = _read_text("/proc/1/cmdline", "").replace("\x00", " ").strip()
    print(
        "🧭 Worker runtime: "
        f"pid={os.getpid()} ppid={os.getppid()} "
        f"pid1={pid1_cmdline or 'unknown'} "
        f"pids.max={_read_text('/sys/fs/cgroup/pids.max')} "
        f"cpu.max={_read_text('/sys/fs/cgroup/cpu.max')} "
        f"browser_task_concurrency={BROWSER_TASK_CONCURRENCY}"
    )
    log_worker_runtime_health("startup")


# 主循环存活标记。心跳线程只是"转发"这个值，绝不自己凭空刷新 ——
# 此前心跳是独立 daemon 线程无条件每 30 秒写一次，与主循环零耦合：
# 主循环卡死时心跳照常刷新，Docker healthcheck 一直绿灯，队列却再也不消费。
_MAIN_LOOP_TICK = time.monotonic()
_CURRENT_TASK_STARTED_AT: float | None = None
# 主循环空转一圈最多 10 秒（blpop timeout），给足余量
MAIN_LOOP_STALL_SECONDS = int(os.getenv("MAIN_LOOP_STALL_SECONDS", "120"))
# 单个任务的硬上限之上再留 10 分钟；超过即认为 run_task 自身卡死
TASK_STALL_SECONDS = int(os.getenv("TASK_STALL_SECONDS", str(TASK_TIMEOUT_SECONDS + 600)))


def _mark_main_loop_alive(task_started_at: float | None = ...) -> None:
    global _MAIN_LOOP_TICK, _CURRENT_TASK_STARTED_AT
    _MAIN_LOOP_TICK = time.monotonic()
    if task_started_at is not ...:
        _CURRENT_TASK_STARTED_AT = task_started_at


def _main_loop_stall_seconds() -> float:
    """返回主循环卡住的秒数；0 表示健康。"""
    now = time.monotonic()
    started = _CURRENT_TASK_STARTED_AT
    if started is not None:
        overrun = now - started - TASK_STALL_SECONDS
        return overrun if overrun > 0 else 0.0
    overrun = now - _MAIN_LOOP_TICK - MAIN_LOOP_STALL_SECONDS
    return overrun if overrun > 0 else 0.0


def worker_heartbeat_loop() -> None:
    warned = False
    while True:
        stalled = _main_loop_stall_seconds()
        if stalled > 0:
            # 不再刷新心跳，让它按 90 秒 TTL 自然过期，healthcheck 随之转红。
            # 与其谎报健康，不如让故障可见。
            if not warned:
                print(
                    f"Worker main loop appears stalled for {int(stalled)}s beyond budget; "
                    f"heartbeat withheld so healthcheck can turn red"
                )
                warned = True
        else:
            warned = False
            with suppress(Exception):
                r.set("worker:heartbeat", str(time.time()), ex=90)
        time.sleep(30)


def get_warp_index_for_email(email: str | None) -> int:
    total = PROXY_SLOT_COUNT or WARP_PROXY_COUNT
    if total <= 1:
        return 0
    seed = (email or "").strip().lower().encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    return int.from_bytes(digest[:4], "big") % total


def get_task_warp_index(task_data: dict) -> int:
    default_index = get_warp_index_for_email(task_data.get("email"))
    try:
        override = int(task_data.get("retry_data", {}).get("warp_index"))
    except (TypeError, ValueError):
        return default_index
    total = PROXY_SLOT_COUNT or WARP_PROXY_COUNT
    if total <= 0:
        return 0
    return override % total


def next_retry_warp_index(error_type: str, current_index: int) -> int:
    """与网络连接、页面超时、驱动断连或节点风控相关的所有错误，重试时一律自动轮换出口端口。"""
    rotatable_errors = {
        "network_timeout",
        "driver_crash",
        "page_timeout",
        "checkout_failed",
        "cloudflare_blocked",
    }
    total = PROXY_SLOT_COUNT or WARP_PROXY_COUNT
    if error_type not in rotatable_errors or total <= 1:
        return current_index
    return (current_index + 1) % total


_CURRENT_TASK_PROXY_URL: str = ""


def get_proxy_slot(idx: int) -> dict:
    if PROXY_SLOTS:
        return PROXY_SLOTS[int(idx) % len(PROXY_SLOTS)]
    return {
        "pool": "primary",
        "host": WARP_PRIMARY_HOST,
        "port": WARP_PRIMARY_START_PORT + int(idx),
    }


def get_warp_proxy_port(idx: int) -> int:
    return int(get_proxy_slot(idx)["port"])


def get_warp_proxy_url(idx: int) -> str:
    global _CURRENT_TASK_PROXY_URL
    if _CURRENT_TASK_PROXY_URL:
        return _CURRENT_TASK_PROXY_URL
    slot = get_proxy_slot(idx)
    return f"http://{slot['host']}:{slot['port']}"


def check_proxy_endpoint(host: str, port: int, timeout: int = 5) -> tuple[bool, str]:
    """
    检测指定代理端点 (host:port) 是否可用并获取其真实出口 IP。
    """
    proxy_url = f"http://{host}:{port}"
    proxies = {"http": proxy_url, "https": proxy_url}

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(min(4, timeout))
        result = sock.connect_ex((host, port))
        sock.close()

        if result != 0:
            return False, f"代理端口不可达: {host}:{port}"

        try:
            ip_resp = requests.get("https://api.ipify.org", proxies=proxies, timeout=timeout)
            if ip_resp.status_code == 200:
                ip = ip_resp.text.strip()
                return True, ip
            return False, f"IP 查询失败: {ip_resp.status_code}"
        except requests.exceptions.ProxyError:
            return False, "代理连接失败"
        except requests.exceptions.Timeout:
            return False, "代理超时"

    except socket.timeout:
        return False, "TCP 连接超时"
    except Exception as e:
        return False, str(e)[:50]


def check_warp_proxy(idx: int = 0) -> tuple[bool, str]:
    """检测指定槽位出口是否可用（保留向后兼容接口）。"""
    slot = get_proxy_slot(idx)
    return check_proxy_endpoint(slot["host"], int(slot["port"]))


def quick_probe_endpoint(host: str, port: int, timeout: float = 0.3) -> bool:
    """毫秒级快速探测代理端口 TCP 连通性。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((host, port)) == 0
    except Exception:
        return False


def quick_probe_proxy(idx: int, timeout: float = 0.5) -> bool:
    """毫秒级快速探测指定槽位代理端口 TCP 连通性。"""
    slot = get_proxy_slot(idx)
    return quick_probe_endpoint(slot["host"], int(slot["port"]), timeout)


def get_fast_healthy_proxy_index(preferred_idx: int, max_scan: int = 10) -> int:
    """从首选槽位开始快速探测，若异常则在毫秒级内自动顺延至下一个健康端口。"""
    total = PROXY_SLOT_COUNT or WARP_PRIMARY_COUNT
    if total <= 1:
        return 0
    if quick_probe_proxy(preferred_idx, timeout=0.5):
        return preferred_idx

    for step in range(1, min(max_scan, total)):
        candidate = (preferred_idx + step) % total
        if quick_probe_proxy(candidate, timeout=0.4):
            print(
                f"⚡ 端口 {get_warp_proxy_port(preferred_idx)} 异常，毫秒级快速顺延至健康出口: "
                f"{get_warp_proxy_port(candidate)} [index={candidate}]"
            )
            return candidate
    return preferred_idx


class ProxyReadinessResult(tuple):
    """同时兼容 tuple 解包 (is_ready, actual_index) 与条件判断 if ensure_warp_ready(...):"""
    def __new__(cls, is_ready: bool, actual_index: int, proxy_url: str = "", pool_name: str = "primary"):
        return super().__new__(cls, (bool(is_ready), int(actual_index)))

    def __init__(self, is_ready: bool, actual_index: int, proxy_url: str = "", pool_name: str = "primary"):
        self.proxy_url = proxy_url
        self.pool_name = pool_name

    def __bool__(self) -> bool:
        return self[0]

    @property
    def ready(self) -> bool:
        return self[0]

    @property
    def index(self) -> int:
        return self[1]


# 逐 IP 独立过期。此前是一个共享 set，每次写入都给整个 set 续期，
# 只要持续有新写入，任何 IP 都不会被放出来。
BLOCKED_EXIT_IP_PREFIX = "kiosk:blocked_exit_ip:"
BLOCKED_EXIT_HITS_PREFIX = "kiosk:blocked_exit_hits:"
BLOCKED_EXIT_BASE_TTL = 6 * 3600
BLOCKED_EXIT_MAX_TTL = 24 * 3600


def is_exit_ip_blocked(ip: str) -> bool:
    if not ip or not r:
        return False
    try:
        return bool(r.exists(f"{BLOCKED_EXIT_IP_PREFIX}{ip}"))
    except Exception:
        return False


def clear_blocked_exit_ips() -> None:
    """清理 Redis 中的出口 IP 风控黑名单。"""
    if not r:
        return
    with suppress(Exception):
        keys = list(r.scan_iter(match=f"{BLOCKED_EXIT_IP_PREFIX}*", count=100))
        keys += list(r.scan_iter(match=f"{BLOCKED_EXIT_HITS_PREFIX}*", count=100))
        if keys:
            r.delete(*keys)
        print("🧹 已重置出口 IP 风控黑名单")


# 代理池熔断：出口全部不可用时，继续取任务只会把重试预算烧光。
# 连续失败达到阈值后打开熔断，主循环暂停取任务；键过期即半开，
# worker 单线程，所以半开时天然只有 1 个任务探路，失败立刻再次打开并升级 TTL。
PROXY_BREAKER_KEY = "breaker:proxy_pool"
PROXY_BREAKER_FAILS_KEY = "breaker:proxy_pool:fails"
PROXY_BREAKER_LEVEL_KEY = "breaker:proxy_pool:level"
PROXY_BREAKER_THRESHOLD = 3
PROXY_BREAKER_TTLS = (300, 900, 1800, 3600)
PROXY_BREAKER_STATE_TTL = 86400
PROXY_BREAKER_POLL_SECONDS = 5


def proxy_breaker_open() -> bool:
    try:
        return bool(r.exists(PROXY_BREAKER_KEY))
    except Exception:
        return False


def record_proxy_pool_failure() -> None:
    try:
        fails = int(r.incr(PROXY_BREAKER_FAILS_KEY))
        r.expire(PROXY_BREAKER_FAILS_KEY, PROXY_BREAKER_STATE_TTL)
        if fails < PROXY_BREAKER_THRESHOLD:
            return
        level = int(r.incr(PROXY_BREAKER_LEVEL_KEY))
        r.expire(PROXY_BREAKER_LEVEL_KEY, PROXY_BREAKER_STATE_TTL)
        ttl = PROXY_BREAKER_TTLS[min(level, len(PROXY_BREAKER_TTLS)) - 1]
        r.set(PROXY_BREAKER_KEY, str(int(time.time())), ex=ttl)
        print(f"🚧 代理池熔断打开：连续失败 {fails} 次，暂停取任务 {ttl}s")
    except Exception as exc:
        print(f"Proxy breaker update failed: type={type(exc).__name__}")


def record_proxy_pool_success() -> None:
    try:
        if r.delete(PROXY_BREAKER_KEY, PROXY_BREAKER_FAILS_KEY, PROXY_BREAKER_LEVEL_KEY):
            print("✅ 代理池恢复，熔断已关闭")
    except Exception as exc:
        print(f"Proxy breaker reset failed: type={type(exc).__name__}")


def mark_exit_ip_blocked(ip: str) -> None:
    """重复命中时 TTL 翻倍：6h → 12h → 24h。"""
    if not ip or not r:
        return
    try:
        hits_key = f"{BLOCKED_EXIT_HITS_PREFIX}{ip}"
        hits = int(r.incr(hits_key))
        r.expire(hits_key, 2 * BLOCKED_EXIT_MAX_TTL)
        ttl_seconds = min(BLOCKED_EXIT_BASE_TTL * (2 ** (hits - 1)), BLOCKED_EXIT_MAX_TTL)
        r.set(f"{BLOCKED_EXIT_IP_PREFIX}{ip}", "1", ex=ttl_seconds)
        print(f"🛡️ 已将受风控出口 IP 加入避让黑名单 (TTL={ttl_seconds}s): {ip}")
    except Exception:
        pass


def block_current_exit_ip(warp_index: int) -> None:
    try:
        raw = r.get("metrics:warp:current")
        if not raw:
            raw = r.get(f"metrics:warp:{warp_index}")
        if raw:
            data = json.loads(raw)
            exit_ip = data.get("exit_ip")
            if exit_ip:
                mark_exit_ip_blocked(exit_ip)
    except Exception:
        pass


def _record_proxy_metric(idx: int, status: str, exit_ip: str, pool_name: str, port: int) -> None:
    with suppress(Exception):
        payload = json.dumps({
            "status": status,
            "exit_ip": exit_ip,
            "pool": pool_name,
            "port": port,
            "updated_at": int(time.time()),
        })
        r.set(f"metrics:warp:{idx}", payload, ex=300)
        r.set("metrics:warp:current", payload, ex=300)


def _ensure_proxy_slots_ready(preferred_index: int = 0) -> ProxyReadinessResult:
    """按扁平槽位顺序扫描多代理池，命中第一个未拉黑的可用出口。"""
    global _CURRENT_TASK_PROXY_URL
    total = len(PROXY_SLOTS)
    if total == 0:
        return ProxyReadinessResult(False, preferred_index, "", "none")
    scan_limit = min(max(1, int(os.getenv("PROXY_POOL_SCAN_LIMIT", "24"))), total)
    start = preferred_index % total
    last_reachable: tuple[int, dict, str] | None = None

    for step in range(scan_limit):
        idx = (start + step) % total
        slot = PROXY_SLOTS[idx]
        host, port = slot["host"], int(slot["port"])
        if not quick_probe_endpoint(host, port, timeout=0.4):
            continue
        success, info = check_proxy_endpoint(host, port, timeout=5)
        if not success:
            continue
        exit_ip = info
        last_reachable = (idx, slot, exit_ip)
        if is_exit_ip_blocked(exit_ip):
            print(
                f"⚠️ [{slot['pool']}] 出口 IP {exit_ip} 处于 Epic 风控黑名单，"
                f"顺延探测下一个端口... [{step + 1}/{scan_limit}]"
            )
            continue
        proxy_url = f"http://{host}:{port}"
        _CURRENT_TASK_PROXY_URL = proxy_url
        print(f"✅ [{slot['pool']}] 命中纯净出口 - IP: {exit_ip} ({host}:{port})")
        _record_proxy_metric(idx, "healthy", exit_ip, slot["pool"], port)
        return ProxyReadinessResult(True, idx, proxy_url, slot["pool"])

    if last_reachable:
        idx, slot, exit_ip = last_reachable
        proxy_url = f"http://{slot['host']}:{slot['port']}"
        _CURRENT_TASK_PROXY_URL = proxy_url
        print(
            f"⚠️ [{slot['pool']}] 连续轮换出口均处于风控记录中，"
            f"降级放行: {exit_ip} ({slot['host']}:{slot['port']})"
        )
        _record_proxy_metric(idx, "degraded", exit_ip, slot["pool"], int(slot["port"]))
        return ProxyReadinessResult(True, idx, proxy_url, f"{slot['pool']}_degraded")

    print("❌ 所有代理池健康探测均失败")
    _CURRENT_TASK_PROXY_URL = ""
    return ProxyReadinessResult(False, preferred_index, "", "none")


def ensure_warp_ready(preferred_index: int = 0) -> ProxyReadinessResult:
    """
    两级双池代理调度器 (Tiered Dual-Pool Router)：
    1. 优先在 WARP 主池中寻找未被 Epic 风控黑名单拦截的干净出口；
    2. 当 WARP 主池所有出口均落入风控黑名单或不可达时，自动无缝降级切换至机场备用池；
    3. 若备用池也全部落入黑名单，降级放行最佳历史出口兜底。
    """
    global _CURRENT_TASK_PROXY_URL
    if not os.getenv("HTTP_PROXY") and not os.getenv("HTTPS_PROXY"):
        print("ℹ️ Proxy is not configured; skip readiness check")
        _CURRENT_TASK_PROXY_URL = ""
        with suppress(Exception):
            r.set(
                f"metrics:warp:{preferred_index}",
                json.dumps({"status": "not_configured", "updated_at": int(time.time())}),
                ex=300,
            )
        return ProxyReadinessResult(True, preferred_index, "", "none")

    if PROXY_SLOTS:
        return _ensure_proxy_slots_ready(preferred_index)

    # ============================================================
    # 阶段 1: 优先扫描 WARP 主池 (Primary Pool: zen-warp-1:19000~19015)
    # ============================================================
    primary_host = WARP_PRIMARY_HOST
    primary_start = WARP_PRIMARY_START_PORT
    primary_count = WARP_PRIMARY_COUNT
    norm_idx = preferred_index % primary_count if primary_count > 0 else 0

    last_warp_ip = ""
    last_warp_idx = norm_idx
    last_warp_port = primary_start + norm_idx
    max_warp_scan = min(16, primary_count)

    for step in range(max_warp_scan):
        cand_idx = (norm_idx + step) % primary_count
        cand_port = primary_start + cand_idx

        # 毫秒级快速探测 TCP 端口
        if not quick_probe_endpoint(primary_host, cand_port, timeout=0.4):
            continue

        success, info = check_proxy_endpoint(primary_host, cand_port, timeout=5)
        if success:
            exit_ip = info
            last_warp_ip = exit_ip
            last_warp_idx = cand_idx
            last_warp_port = cand_port

            if is_exit_ip_blocked(exit_ip):
                print(f"⚠️ [主池 WARP] 出口 IP {exit_ip} 处于 Epic 风控黑名单，顺延探测下一个端口... [{step+1}/{max_warp_scan}]")
                continue

            # 命中纯净 WARP 出口！
            proxy_url = f"http://{primary_host}:{cand_port}"
            _CURRENT_TASK_PROXY_URL = proxy_url
            print(f"✅ [主池 WARP] 命中纯净出口 - IP: {exit_ip} ({primary_host}:{cand_port})")
            _record_proxy_metric(cand_idx, "healthy", exit_ip, "primary", cand_port)
            return ProxyReadinessResult(True, cand_idx, proxy_url, "primary")

    # ============================================================
    # 阶段 2: WARP 主池耗尽，自动无缝降级切换至机场备用池 (Fallback Pool)
    # ============================================================
    if ENABLE_PROXY_FALLBACK_POOL and WARP_FALLBACK_COUNT > 0:
        print(f"🚨 [主池 WARP] 所有可用出口均已被 Epic 风控拉黑或不可达，自动无缝降级切换至机场备用池 ({WARP_FALLBACK_HOST})...")
        fallback_host = WARP_FALLBACK_HOST
        fallback_start = WARP_FALLBACK_START_PORT
        fallback_count = WARP_FALLBACK_COUNT
        fb_start_idx = preferred_index % fallback_count
        max_fb_scan = min(27, fallback_count)

        last_fb_ip = ""
        last_fb_idx = fb_start_idx
        last_fb_port = fallback_start + fb_start_idx

        for step in range(max_fb_scan):
            cand_idx = (fb_start_idx + step) % fallback_count
            cand_port = fallback_start + cand_idx

            if not quick_probe_endpoint(fallback_host, cand_port, timeout=0.4):
                continue

            success, info = check_proxy_endpoint(fallback_host, cand_port, timeout=5)
            if success:
                exit_ip = info
                last_fb_ip = exit_ip
                last_fb_idx = cand_idx
                last_fb_port = cand_port

                if is_exit_ip_blocked(exit_ip):
                    print(f"⚠️ [备用池 机场] 出口 IP {exit_ip} 处于 Epic 风控黑名单，顺延探测下一个端口... [{step+1}/{max_fb_scan}]")
                    continue

                # 命中可用机场出口！
                proxy_url = f"http://{fallback_host}:{cand_port}"
                _CURRENT_TASK_PROXY_URL = proxy_url
                print(f"🛡️ [备用池 机场] 命中可用出口 - IP: {exit_ip} ({fallback_host}:{cand_port})")
                _record_proxy_metric(cand_idx, "healthy_fallback", exit_ip, "fallback", cand_port)
                return ProxyReadinessResult(True, cand_idx, proxy_url, "fallback")

        # 备用池所有出口也处于黑名单中，降级放行最近响应的机场出口
        if last_fb_ip:
            proxy_url = f"http://{fallback_host}:{last_fb_port}"
            _CURRENT_TASK_PROXY_URL = proxy_url
            print(f"⚠️ 连续轮换出口均处于风控记录中，降级放行机场备用出口: {last_fb_ip} ({last_fb_port})")
            _record_proxy_metric(last_fb_idx, "degraded_fallback", last_fb_ip, "fallback", last_fb_port)
            return ProxyReadinessResult(True, last_fb_idx, proxy_url, "fallback_degraded")

    # 若备用池未启用或无法连接，降级放行最近响应的 WARP 出口
    if last_warp_ip:
        proxy_url = f"http://{primary_host}:{last_warp_port}"
        _CURRENT_TASK_PROXY_URL = proxy_url
        print(f"⚠️ 连续轮换出口均处于风控记录中，降级放行 WARP 主池出口: {last_warp_ip} ({last_warp_port})")
        _record_proxy_metric(last_warp_idx, "degraded_primary", last_warp_ip, "primary", last_warp_port)
        return ProxyReadinessResult(True, last_warp_idx, proxy_url, "primary_degraded")

    print("❌ 所有代理池健康探测均失败")
    _CURRENT_TASK_PROXY_URL = ""
    with suppress(Exception):
        r.set(
            f"metrics:warp:{preferred_index}",
            json.dumps({"status": "unhealthy", "updated_at": int(time.time())}),
            ex=300,
        )
    return ProxyReadinessResult(False, preferred_index, "", "none")


def restart_warp_for_retry(email: str, reason: str, warp_index: int = 0) -> bool:
    """保留兼容桩：双池调度器自动维护连接与故障转移，无需外部重启。"""
    return True

def reset_profile_for_retry(profile_id: str, ref: str) -> int:
    """删除该账号的本地浏览器 profile，清理失效 Cookie/CSRF 状态。"""
    removed = 0
    for base_dir in PATHS_TO_CHECK:
        profile_path = safe_profile_path(base_dir, profile_id)
        if not os.path.exists(profile_path):
            continue
        if profile_path.is_symlink():
            print(f"Account {ref}: profile cleanup refused symlink")
            continue
        try:
            shutil.rmtree(profile_path)
            removed += 1
            print(f"Account {ref}: invalid profile removed")
        except Exception as exc:
            print(f"Account {ref}: profile cleanup failed error={type(exc).__name__}")
    return removed


DETERMINISTIC_FAILURE_THRESHOLD = int(os.getenv("DETERMINISTIC_FAILURE_THRESHOLD", "2"))


def register_failure_signature(task_data: dict, signature: str) -> bool:
    """同一账号在同一周期内重复出现同一确定性失败签名时停止重试并告警。

    返回 True 表示已终止该任务（调用方应直接返回）。
    """
    email = task_data.get("email", "")
    cycle_id = str(task_data.get("retry_data", {}).get("cycle_id", "") or "none")
    key = f"failsig:{account_ref(email)}:{cycle_id[:16]}:{signature}"
    try:
        count = int(r.incr(key))
        r.expire(key, 8 * 86400)
    except Exception as exc:
        print(f"Failure signature tracking unavailable: type={type(exc).__name__}")
        return False
    if count < DETERMINISTIC_FAILURE_THRESHOLD:
        return False
    set_task_feedback(
        task_data,
        status="❌ 同一流程失败重复出现，已停止自动重试",
        result="fail",
        hint=f"失败签名 {signature}，需排查页面流程后手动重排",
        state="manual_required",
        error_type="deterministic_failure",
    )
    print(f"Account {account_ref(email)}: deterministic failure signature={signature} count={count}")
    with suppress(Exception):
        # 同一签名 1 小时内只告警一次；消息不含账号信息。
        if r.set(f"alert:failsig:{signature}", "1", nx=True, ex=3600):
            send_alert(f"确定性失败 {signature} 重复出现，相关账号已停止自动重试，请排查")
    return True


def schedule_cookie_invalid_retry(task_data: dict) -> bool:
    email = task_data.get("email", "")
    ref = account_ref(email)
    retry_data = task_data.setdefault("retry_data", {})
    retry_count = int(retry_data.get("cookie_invalid", 0))
    if retry_count >= COOKIE_INVALID_MAX_RETRIES:
        set_task_feedback(
            task_data,
            status="❌ 登录状态失效，重试后仍失败",
            result="error_cookie_invalid",
            hint="本地登录态已清理但 Epic 仍拒绝登录，请稍后重新提交或联系管理员",
            state="failed",
            error_type="session_invalid",
        )
        print(f"Account {ref}: cookie retry limit reached")
        return False

    reset_profile_for_retry(task_data["profile_id"], ref)
    retry_data["cookie_invalid"] = retry_count + 1
    payload = json.dumps({"run_id": task_data["run_id"]}, ensure_ascii=True)
    r.rpush("task_queue", payload)
    r.setex(f"retry_pending:{task_data['run_id']}", TASK_TIMEOUT_SECONDS + 300, "cookie_invalid")
    set_task_feedback(
        task_data,
        status="🧹 登录状态失效，已清理本地 Cookie 并立即重试",
        result="retry_scheduled",
        hint="系统已清理该账号本地浏览器 profile，正在重新登录",
        state="queued",
        error_type="session_invalid",
    )
    print(f"Account {ref}: cookie retry queued attempt={retry_count + 1}")
    return True


def schedule_failure_retry(task_data: dict, error_type: str, warp_index: int | None = None) -> bool:
    """把可恢复失败放入 Redis 延迟队列，并限制重试次数和节奏。"""
    email = task_data.get("email", "")
    # 注意：这张表是硬编码的，不读环境变量。
    # 此前 compose、.env.example 和 README 都在维护
    # CAPTCHA_FAILURE_MAX_RETRIES / *_RETRY_DELAY_SECONDS /
    # NETWORK_FAILURE_MAX_RETRIES / *_RETRY_DELAY_SECONDS 这四个变量，
    # 但 worker.py 把它们读进常量后从不使用 —— 运维照着文档改配置、
    # 重建 2.84GB 的镜像，行为却纹丝不动。这四个变量已一并删除。
    # 如需调整重试策略，直接改这里的元组：(最大重试次数, 延迟秒数, 中文标签)。
    policies = {
        # Epic 判 token 无效，与账号无关，重试即可能通过。延迟必须短：
        # retry_delay 期间 retry_pending 存在，主循环 finally 就不删 task_lock，
        # 用户会看到「该账号有任务正在执行中」而无法重新提交。120s 只锁约 2 分钟。
        "captcha_invalid": (1, 120, "验证码被 Epic 拒绝"),
        # 登录表单未变可交互，多为邮箱步骤 hCaptcha 门禁。同样必须短延迟。
        "login_page_timeout": (1, 180, "登录页面未能正常加载"),
        "captcha_failed": (1, 7200, "验证码失败"),
        "captcha_unsolved": (1, 7200, "验证码未能识别"),
        "provider_timeout": (2, (900, 3600), "验证码服务暂时不可用"),
        "network_timeout": (2, (600, 1800), "网络连接超时"),
        "driver_crash": (2, (600, 1800), "浏览器驱动断连"),
        "page_timeout": (1, PAGE_TIMEOUT_RETRY_DELAY_SECONDS, "页面导航超时"),
        "task_deadline": (1, 900, "任务软期限已到"),
        # 结账确认失败（Mechanism C）：
        # 优化为 3 次退避重试：第 1 次 180s（3分钟），第 2 次 300s（5分钟），第 3 次 600s（10分钟）
        # 每次重试均自动轮换代理出口（next_retry_warp_index），大幅提高最终捡漏与入库成功率
        "checkout_failed": (3, (180, 300, 600), "结账确认失败"),
        # Cloudflare 5秒盾拦截（节点风控）：2分钟后换新端口重试
        "cloudflare_blocked": (2, (120, 600), "Cloudflare 5秒盾拦截"),
        # 出口不可用是基础设施问题，与账号无关：长退避等它恢复，不算账号失败。
        "proxy_unavailable": (8, (300, 600, 900, 1800, 1800, 3600, 3600, 3600), "网络代理不可用"),
    }
    if error_type not in policies:
        return False

    max_retries, delays, label = policies[error_type]
    retry_data = task_data.setdefault("retry_data", {})
    retry_count = int(retry_data.get(error_type, 0))

    if retry_count >= max_retries:
        set_task_feedback(
            task_data,
            status=f"❌ {label}，已达重试上限",
            result="fail",
            hint=f"{label}多次发生，请稍后手动重试",
            state="manual_required" if "captcha" in error_type else "failed",
            error_type=error_type,
        )
        return False

    if warp_index is None:
        warp_index = get_warp_index_for_email(email)
    if error_type in {"network_timeout", "driver_crash"}:
        restart_warp_for_retry(email, label, warp_index)

    retry_data[error_type] = retry_count + 1
    retry_data["warp_index"] = next_retry_warp_index(error_type, warp_index)
    retry_delay = delays[min(retry_count, len(delays) - 1)] if isinstance(delays, tuple) else delays
    run_at = int(time.time() + retry_delay)
    payload = json.dumps({"run_id": task_data["run_id"]}, ensure_ascii=True)
    r.zadd(RETRY_QUEUE, {payload: run_at})
    r.setex(f"retry_pending:{task_data['run_id']}", retry_delay + TASK_TIMEOUT_SECONDS + 300, error_type)
    set_task_feedback(
        task_data,
        status=f"⏳ {label}，{max(1, retry_delay // 60)} 分钟后重试 [{retry_count + 1}/{max_retries}]",
        result="retry_scheduled",
        hint="系统已安排延迟重试",
        state="deferred",
        error_type=error_type,
    )
    print(f"Account {account_ref(email)}: retry scheduled type={error_type} delay={retry_delay}s")
    return True


def move_due_retry_tasks(limit: int = 10) -> int:
    """把到期的延迟任务移动到主队列。"""
    now = int(time.time())
    due_tasks = r.zrangebyscore(RETRY_QUEUE, 0, now, start=0, num=limit)
    moved = 0
    for payload in due_tasks:
        if r.zrem(RETRY_QUEUE, payload):
            r.rpush("task_queue", payload)
            moved += 1
            try:
                task_data = json.loads(payload)
                run_id = task_data["run_id"]
                r.delete(f"retry_pending:{run_id}")
                update_task(DB_PATH, run_id, state="queued")
                print(f"Delayed retry queued: run_id={run_id}")
            except Exception:
                print("🚦 [延迟重试] 任务已重新入队")
    return moved


def move_due_scheduled_tasks(limit: int = 10) -> int:
    now = int(time.time())
    due_tasks = r.zrangebyscore(SCHEDULED_TASK_QUEUE, 0, now, start=0, num=limit)
    moved = 0
    for payload in due_tasks:
        if not r.zrem(SCHEDULED_TASK_QUEUE, payload):
            continue
        run_id = ""
        lock_key = ""
        try:
            run_id = str(json.loads(payload)["run_id"])
            email, _cycle_id = cycle_run_dispatch_status(DB_PATH, run_id)
            lock_key = f"task_lock:{account_ref(email)}"
            if not r.set(lock_key, "queued", nx=True, ex=TASK_LOCK_SECONDS):
                r.zadd(SCHEDULED_TASK_QUEUE, {payload: now + 60})
                continue
            update_task(DB_PATH, run_id, state="queued")
            r.rpush("task_queue", json.dumps({"run_id": run_id}, ensure_ascii=True))
            moved += 1
        except RuntimeError:
            if run_id:
                with suppress(Exception):
                    update_task(
                        DB_PATH,
                        run_id,
                        state="failed",
                        error_type="cycle_obsolete",
                        status_message="周免周期已变化，旧任务已取消",
                    )
        except Exception as exc:
            if lock_key:
                r.delete(lock_key)
            if run_id:
                with suppress(Exception):
                    update_task(DB_PATH, run_id, state="scheduled")
            r.zadd(SCHEDULED_TASK_QUEUE, {payload: now + 60})
            print(f"Scheduled task dispatch deferred: type={type(exc).__name__}")
    return moved


print("👷 Worker V28 (WARP Retry Guard) 启动！")

def clean_filename(title):
    return re.sub(r'[\\/*?:"<>|]', "", title).replace(" ", "_").lower()

def clean_game_title_for_search(title):
    title = re.sub(r"(?i)\s+(goty|edition|director's cut|remastered|digital deluxe).*", "", title)
    return title.strip()

def fetch_steam_cover(game_title):
    search_title = clean_game_title_for_search(game_title)
    try:
        url = f"https://store.steampowered.com/api/storesearch/?term={search_title}&l=english&cc=US"
        resp = requests.get(url, timeout=5)
        data = resp.json()
        if data.get('total') > 0 and data.get('items'):
            app_id = data['items'][0]['id']
            return f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{app_id}/library_600x900.jpg"
    except Exception as exc: print(f"Steam cover lookup failed: {type(exc).__name__}")
    return None

def scrape_and_download_image(game_title):
    print(f"🖼️ 刮削海报: 《{game_title}》")
    filename = f"{clean_filename(game_title)}.jpg"
    save_path = os.path.join(IMAGES_DIR, filename)
    if os.path.exists(save_path): return filename
    img_url = fetch_steam_cover(game_title)
    if not img_url:
        safe_name = game_title.replace(" ", "+")
        img_url = f"https://ui-avatars.com/api/?name={safe_name}&background=1e293b&color=3b82f6&size=512&length=2&font-size=0.33&bold=true"
    try:
        headers = {'User-Agent': 'Mozilla/5.0'}
        img_data = requests.get(img_url, headers=headers, timeout=10).content
        if len(img_data) > 1000:
            with open(save_path, 'wb') as f:
                f.write(img_data)
            return filename
    except Exception as exc: print(f"Cover download failed: {type(exc).__name__}")
    return None

def report_success(email, game_title, run_id=None):
    """
    向 Web 后端上报游戏领取成功记录

    包含重试机制（最多3次），避免因网络波动导致记录丢失

    ⚠️ 重要：内部 API 调用必须禁用代理，否则会被 WARP 拦截导致 503 错误
    """
    filename = scrape_and_download_image(game_title)

    # 显式禁用代理，确保内部服务请求不被 WARP 拦截
    no_proxy = {"http": None, "https": None}
    headers = {"Authorization": f"Bearer {INTERNAL_API_TOKEN}"}

    for attempt in range(3):
        try:
            resp = requests.post(WEB_API_URL, json={
                "email": email,
                "game_title": game_title,
                "image_filename": filename or "default.png",
                "run_id": run_id,
            }, headers=headers, timeout=5, proxies=no_proxy)
            resp.raise_for_status()

            result = resp.json()
            status = result.get("status", "unknown")

            if status == "recorded":
                print(f"Game recorded: account={account_ref(email)} title={game_title}")
                return True
            elif status == "skipped":
                print(f"Game already recorded: account={account_ref(email)} title={game_title}")
                return True
            else:
                print(f"⚠️ 入库返回异常: {status} (尝试 {attempt+1}/3)")

        except requests.exceptions.RequestException as e:
            print(f"❌ 入库请求失败: {e} (尝试 {attempt+1}/3)")

        # 重试前等待
        if attempt < 2:
            time.sleep(1)

    print(f"Game report abandoned: account={account_ref(email)} title={game_title}")
    return False


def clean_tmp_runtime_artifacts() -> None:
    """清理单次任务留下的 /tmp 验证码临时切片与 Playwright/Xvfb 孤儿目录，防止撑爆 tmpfs"""
    import glob, shutil
    hcaptcha_dir = Path("/tmp/hcaptcha")
    if hcaptcha_dir.exists():
        for item in hcaptcha_dir.iterdir():
            try:
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item, ignore_errors=True)
                elif item.is_file() and not item.is_symlink():
                    item.unlink(missing_ok=True)
            except Exception:
                pass
    for pattern in ["/tmp/playwright-artifacts-*", "/tmp/xvfb-run.*"]:
        for p in glob.glob(pattern):
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p, ignore_errors=True)
            except Exception:
                pass

def clean_user_profile(profile_id):
    """普通瘦身优化"""
    for base_dir in PATHS_TO_CHECK:
        profile_path = safe_profile_path(base_dir, profile_id)
        if not os.path.exists(profile_path): continue
        if profile_path.is_symlink():
            continue
        
        folders_to_nuke = ["cache2", "startupCache", "thumbnails", "datareporting", "shader-cache", "crashes", "minidumps", "saved-telemetry-pings", "storage/default"]
        files_to_nuke = ["favicon*", "places.sqlite*", "formhistory.sqlite*", "webappsstore.sqlite*", "content-prefs.sqlite*", "*.log", "SiteSecurityServiceState.txt"]
        
        for folder in folders_to_nuke:
            try: shutil.rmtree(os.path.join(profile_path, folder))
            except Exception: pass  # 单个目录删不掉不影响整体瘦身
        for pattern in files_to_nuke:
            for f in glob.glob(os.path.join(profile_path, pattern)):
                try: os.remove(f)
                except Exception: pass  # 单个文件删不掉不影响整体瘦身

def nuke_account_immediately(email: str, profile_id: str) -> None:
    """
    等待浏览器退出后，请求 Web 删除账号，并安全清理当前 UUID profile。

    内部 API 调用必须禁用代理，否则会被 WARP 拦截导致 503 错误。
    """
    ref = account_ref(email)
    print(f"Invalid account cleanup requested: account={ref}")

    # 浏览器进程可能仍持有 profile 文件，先给进程退出留出时间。
    print("Waiting for browser process exit (5s)")
    time.sleep(5)

    # 显式禁用代理，确保内部服务请求不被 WARP 拦截
    no_proxy = {"http": None, "https": None}
    headers = {"Authorization": f"Bearer {INTERNAL_API_TOKEN}"}

    # 已存在账号由 Web 根据数据库保存的 profile_id 删除；响应正文可能含敏感信息，不记录。
    try:
        res = requests.post(
            NUKE_API_URL,
            json={"email": email},
            headers=headers,
            timeout=5,
            proxies=no_proxy,
        )
        print(f"Account {ref}: backend cleanup status={res.status_code}")
    except requests.RequestException as exc:
        print(f"Account {ref}: backend cleanup failed error={type(exc).__name__}")

    # 新账号尚未写入 accounts 时 Web 会拒绝删除，只清理本次任务绑定的 UUID profile。
    for base_dir in PATHS_TO_CHECK:
        target_dir = safe_profile_path(base_dir, profile_id)
        if not target_dir.exists():
            continue
        if target_dir.is_symlink():
            print(f"Account {ref}: local cleanup refused symlink")
            continue
        try:
            shutil.rmtree(target_dir)
            print(f"Account {ref}: local profile removed")
        except OSError as exc:
            print(f"Account {ref}: local cleanup failed error={type(exc).__name__}")

def is_verbose_traceback(line):
    """
    过滤掉冗长的 Python 堆栈跟踪行和 Playwright 调试信息
    """
    verbose_patterns = [
        # rich 格式输出
        line.startswith("│"),
        line.startswith("└"),
        line.startswith("├"),
        # Python 追踪
        line.startswith("File \""),
        line.startswith("Traceback "),
        line.startswith("asyncio.run"),
        line.startswith("return await"),
        line.startswith("return runner.run"),
        line.startswith("return self."),
        line.startswith("return call"),
        line.startswith("raise "),
        line.startswith("self._loop"),
        line.startswith("self.run_forever"),
        line.startswith("self._run_once"),
        line.startswith("do = await"),
        line.startswith("result = await"),
        line.startswith("has_cart_items"),
        line.startswith("await execute_browser_tasks"),
        line.startswith("await agent.collect_epic_games"),
        line.startswith("await self.epic_games"),
        line.startswith("> File"),
        # 对象表示
        "<function " in line,
        "<" in line and ">" in line and "object at" in line,
        "AsyncRetrying" in line,
        "RetryCallState" in line,
        "RetryError" in line,
        "Future at" in line,
        "self._context.run" in line,
        "handle._run()" in line,
        # Playwright 调试信息
        "locator resolved to" in line,
        "attempting click action" in line,
        "waiting for element" in line,
        "element is not enabled" in line,
        "retrying click action" in line,
        line.startswith("- waiting"),
        line.startswith("- element"),
        line.startswith("- retrying"),
        line.startswith("- locator"),
        "waiting 20ms" in line,
        "waiting 100ms" in line,
        "waiting 500ms" in line,
        "× waiting" in line,
        line.startswith("Call log:"),
        # hsw 脚本注入详细错误
        "@debugger eval code" in line,
        "eval code line" in line,
        "evaluate@debugger" in line,
    ]
    return any(verbose_patterns)

# 日志汉化映射
LOG_TRANSLATIONS = {
    "Wait for captcha response timeout": "验证码响应超时",
    "Challenge success": "验证码通过",
    "An error occurred while injecting hsw script": "脚本注入错误（可忽略）",
    "is read-only": "（只读错误，已忽略）",
    "invalid_account_credentials": "账号或密码错误",
    "errors.com.epicgames.account.invalid_account_credentials": "账号或密码错误",
    "two_factor_authentication.required": "该账号需要两步验证",
    "errorCode": "错误码",
    "errorMessage": "错误信息",
}

# ============================================================
# 🔥 错误类型映射
# 将 ErrorType 映射为用户友好的中文提示和操作建议
# ============================================================
ERROR_TYPE_MESSAGES = {
    # 成功
    "success": {
        "status": "✅ 操作成功",
        "hint": None,  # 无需额外提示
    },
    # 账号或密码错误
    "invalid_credentials": {
        "status": "❌ 密码错误",
        "hint": "请检查密码后重新托管",
        "nuke": True,  # 需要删除账号
    },
    # 邮箱未注册（多为邮箱填错）
    "email_not_found": {
        "status": "❌ 邮箱未注册 Epic 账号",
        "hint": "Epic 提示这个邮箱没有账号，请核对邮箱拼写后重新托管",
        "nuke": True,
    },
    # 账号被锁定
    "account_locked": {
        "status": "❌ 账号被锁定",
        "hint": "请登录 Epic 官网解锁账号",
        "nuke": True,
    },
    # EULA 协议处理失败
    "eula_failed": {
        "status": "⚠️ 需要手动接受协议",
        "hint": "请登录 Epic 官网同意服务条款后重新托管",
        "nuke": False,  # 不删除账号，保留 Cookie
    },
    # 验证码识别失败
    "captcha_failed": {
        "status": "⚠️ 验证码识别困难",
        "hint": "系统已停止本次高风险验证码会话，请稍后重试或联系管理员人工处理",
        "nuke": False,
    },
    "provider_timeout": {
        "status": "⚠️ 验证码服务暂时不可用",
        "hint": "系统将切换供应商并延迟重试，无需重复提交",
        "nuke": False,
    },
    "captcha_unsolved": {
        "status": "⚠️ 验证码未能自动完成",
        "hint": "系统仅会低频补跑一次，仍失败时需要人工处理",
        "nuke": False,
    },
    # Epic 收到 token 但判定无效，与账号本身无关
    "captcha_invalid": {
        "status": "⚠️ 验证码被 Epic 拒绝",
        "hint": "Epic 判定本次验证码无效，系统会在约 2 分钟后自动重试一次，无需重复提交",
        "nuke": False,
    },
    # 登录表单未按预期变为可交互，多为邮箱步骤的 hCaptcha 门禁
    "login_page_timeout": {
        "status": "⚠️ 登录页面未能正常加载",
        "hint": "Epic 登录页的验证码门禁挡住了提交按钮，与账号密码无关。系统会在约 3 分钟后自动重试一次，无需重复提交",
        "nuke": False,
    },
    # 验证码需要人工处理
    "captcha_manual_required": {
        "status": "⚠️ 需要人工完成验证码",
        "hint": "Epic 连续给出系统解不了的验证码（如拖拽连线题），系统已停止自动重试以避免账号风控，请联系管理员人工完成一次登录",
        "nuke": False,
    },
    # 验证码已通过，但 Epic 结账结果无法可靠确认
    "checkout_failed": {
        "status": "❌ 无法确认游戏已入库",
        "hint": "Epic 结账页面可能已更新，请稍后重试并检查游戏库",
        "nuke": False,
    },
    # 登录超时
    "login_timeout": {
        "status": "⚠️ 登录超时",
        "hint": "网络波动，请稍后重试",
        "nuke": False,
    },
    # 网络超时
    "network_timeout": {
        "status": "⚠️ 网络连接超时",
        "hint": "Epic 服务可能不可用，请稍后重试",
        "nuke": False,
    },
    # 浏览器驱动断连，通常是 Playwright/Camoufox 与 Epic 页面或代理状态不稳定
    "driver_crash": {
        "status": "⚠️ 浏览器驱动断连",
        "hint": "系统会稍后自动重试；若频繁出现，请联系管理员查看 Worker 日志",
        "nuke": False,
    },
    "page_timeout": {
        "status": "⚠️ 页面导航超时",
        "hint": "本次任务已停止重复点击，系统将在稍后低频重试",
        "nuke": False,
    },
    "cloudflare_blocked": {
        "status": "🛡️ 节点被 Cloudflare 拦截 (5秒盾)",
        "hint": "出口节点被 Epic/Cloudflare 临时拦截，系统已自动顺延切换至全新节点重试",
        "nuke": False,
    },
    # 账号开启了两步验证
    "two_factor_required": {
        "status": "❌ 该账号开启了两步验证",
        "hint": "自动化无法完成邮箱验证码环节。请在 Epic 账户设置 → 密码与安全中关闭两步验证后重新托管",
        # 不设 nuke：两步验证是用户可以自行关闭的，不该因此删掉账号。
        # 该类型也不在任何重试策略集合里，所以会直接终止，不会每个周期都撞一次。
        "nuke": False,
    },
    # Cookie 无效（下次执行时会自动重新登录，无需删除）
    "cookie_invalid": {
        "status": "⚠️ 登录已过期，请重新提交任务",
        "hint": "系统会自动用存储的密码重新登录",
        "nuke": False,  # 不删除账号，下次执行会自动重新登录
    },
    # 未知错误
    "unknown": {
        "status": "❌ 未知错误",
        "hint": "请联系管理员查看日志",
        "nuke": False,
    },
    # ===== 游戏收集相关错误 =====
    # 所有游戏已在库中（这是成功状态）
    "all_owned": {
        "status": "✅ 所有游戏已在库中",
        "hint": None,
    },
    # 未知错误（游戏收集阶段）
    "unknown_error": {
        "status": "❌ 游戏领取失败",
        "hint": "请稍后重试或联系管理员",
        "nuke": False,
    },
}

def translate_log(line):
    """汉化关键日志消息"""
    for en, zh in LOG_TRANSLATIONS.items():
        if en in line:
            # 对于特定错误，只保留汉化后的简短消息
            if "is read-only" in line:
                return "⚠️ 脚本注入警告（已忽略）"
            if "@debugger" in line:
                return None  # 完全过滤掉
            if "errorCode" in line:
                # 提取错误码
                import re
                match = re.search(r'"errorCode":\s*"([^"]+)"', line)
                if match:
                    code = match.group(1)
                    if "invalid_account_credentials" in code:
                        return "❌ 登录失败：账号或密码错误"
                return line
    return line


def parse_game_result_line(line: str) -> tuple[str, str] | None:
    if "GAME_RESULT:" not in line:
        return None
    payload = line.split("GAME_RESULT:", 1)[1].strip()
    game_result = json.loads(payload)
    title = str(game_result["title"]).strip()
    status = str(game_result["status"]).strip()
    if not title or status not in {"claimed", "owned", "failed", "deferred", "unconfirmed"}:
        raise ValueError("invalid game result payload")
    return title, status


def summarize_game_results(game_results: dict[str, str]) -> tuple[list[str], list[str], list[str]]:
    successful = [
        title for title, status in game_results.items() if status in {"claimed", "owned"}
    ]
    claimed = [title for title, status in game_results.items() if status == "claimed"]
    failed = [
        title
        for title, status in game_results.items()
        if status in {"failed", "deferred", "unconfirmed"}
    ]
    return successful, claimed, failed


def iter_process_output(process: subprocess.Popen, timeout_seconds: int):
    """Yield output without allowing a silent child process to run forever."""
    if os.name == "nt":
        yield from _iter_process_output_windows(process, timeout_seconds)
        return

    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    deadline = time.monotonic() + timeout_seconds

    try:
        while True:
            if time.monotonic() >= deadline:
                terminate_process_group(process)
                raise subprocess.TimeoutExpired(process.args, timeout_seconds)

            events = selector.select(timeout=1)
            if events:
                line = process.stdout.readline()
                if line:
                    yield line
                    continue

            if process.poll() is not None:
                # 子进程已退出，但管道里可能还有缓冲数据。这里必须受 deadline 约束：
                # 若 camoufox/xvfb 留下了仍持有管道写端的孙进程，
                # 无界的 `for line in process.stdout` 会永远阻塞，
                # 而外层的 deadline 检查在 while 循环里，根本轮不到执行。
                while time.monotonic() < deadline:
                    if not selector.select(timeout=1):
                        break
                    line = process.stdout.readline()
                    if not line:
                        break
                    yield line
                else:
                    print("Worker drain timed out; residual pipe holder suspected")
                break
    finally:
        selector.close()


def _iter_process_output_windows(process: subprocess.Popen, timeout_seconds: int):
    """Windows pipes are not selectable, so read stdout from a small helper thread."""
    output_queue: queue.Queue[str | None] = queue.Queue()

    def read_stdout() -> None:
        try:
            for line in process.stdout:
                output_queue.put(line)
        finally:
            output_queue.put(None)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout_seconds
    stdout_closed = False

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            terminate_process_group(process)
            raise subprocess.TimeoutExpired(process.args, timeout_seconds)

        try:
            line = output_queue.get(timeout=min(0.2, remaining))
        except queue.Empty:
            if process.poll() is not None and stdout_closed:
                break
            continue

        if line is None:
            stdout_closed = True
            if process.poll() is not None:
                break
            continue

        yield line


def terminate_process_group(process: subprocess.Popen, grace_seconds: int = 5) -> None:
    """Terminate the browser task and every child process it spawned."""
    if process.poll() is not None:
        return

    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        with suppress(Exception):
            process.wait(timeout=grace_seconds)
            return
        with suppress(Exception):
            process.kill()
            process.wait(timeout=grace_seconds)
        return

    try:
        process_group_id = os.getpgid(process.pid)
        if process_group_id != os.getpgrp():
            os.killpg(process_group_id, signal.SIGTERM)
        else:
            process.terminate()
    except ProcessLookupError:
        return

    with suppress(Exception):
        process.wait(timeout=grace_seconds)
        return

    with suppress(ProcessLookupError):
        process_group_id = os.getpgid(process.pid)
        if process_group_id != os.getpgrp():
            os.killpg(process_group_id, signal.SIGKILL)
        else:
            process.kill()

    with suppress(Exception):
        process.wait(timeout=grace_seconds)


def reap_child_processes() -> int:
    """Reap orphaned children adopted by worker after browser shutdown."""
    global _sigchld_seen
    reaped = 0
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        except InterruptedError:
            continue
        if pid == 0:
            break
        reaped += 1
    if reaped:
        print(f"🧹 已回收孤儿子进程: {reaped}")
    _sigchld_seen = False
    return reaped


def _iter_process_rows() -> list[dict[str, str | int]]:
    try:
        output = subprocess.check_output(
            ["ps", "-eo", "pid=,ppid=,stat=,comm=,args="],
            text=True,
            timeout=5,
        )
    except Exception as exc:
        print(f"⚠️ 无法读取进程列表: {exc}")
        return []

    rows = []
    for line in output.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        pid, ppid, stat, comm, args = parts
        with suppress(ValueError):
            rows.append(
                {
                    "pid": int(pid),
                    "ppid": int(ppid),
                    "stat": stat,
                    "comm": comm,
                    "args": args,
                }
            )
    return rows


def _residual_browser_pids() -> list[int]:
    current_pid = os.getpid()
    pids = []
    for row in _iter_process_rows():
        pid = int(row["pid"])
        if pid in {0, 1, current_pid}:
            continue
        if "Z" in str(row["stat"]):
            continue
        command_text = f"{row['comm']} {row['args']}"
        if any(pattern in command_text for pattern in RESIDUAL_PROCESS_PATTERNS):
            pids.append(pid)
    return sorted(set(pids), reverse=True)


def cleanup_residual_browser_processes(grace_seconds: int = 3) -> int:
    """Terminate leftover browser/Xvfb processes after a task finishes."""
    pids = _residual_browser_pids()
    if not pids:
        return 0

    print(f"🧹 检测到浏览器残留进程: {pids}")
    for pid in pids:
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if not _residual_browser_pids():
            break
        time.sleep(0.2)

    survivors = _residual_browser_pids()
    for pid in survivors:
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)

    reaped = reap_child_processes()
    killed_count = len(pids)
    print(f"🧹 浏览器残留清理完成: signaled={killed_count} reaped={reaped}")
    return killed_count


def run_task(task_data):
    run_id = task_data["run_id"]
    email = task_data.get("email")
    password = task_data.get("password")
    profile_id = task_data["profile_id"]
    mode = task_data.get("mode")
    ref = account_ref(email)
    started_at = time.monotonic()

    warp_index = get_task_warp_index(task_data)
    warp_port = get_warp_proxy_port(warp_index)
    print(f"Task started: run_id={run_id} mode={mode} account={ref} warp={warp_index}:{warp_port}")

    task_info = {
        "run_id": run_id,
        "account_ref": ref,
        "started_at": int(time.time()),
        "mode": mode or "claim",
    }
    with suppress(Exception):
        r.set("active_task:info", json.dumps(task_info, ensure_ascii=False), ex=TASK_LOCK_SECONDS)
        r.delete("active_task:logs")
        start_line = f"[acct-{ref}] 🚀 任务启动 (模式: {'账号验证' if mode == 'verify' else '周免领取'})"
        record_task_log(run_id, start_line)

    set_task_feedback(task_data, status="🚀 初始化环境...", state="running")

    # ============================================================
    # 🌐 代理检测与毫秒级快速顺延选优 (WARP 主池优先 -> 机场备用池降级)
    # ============================================================
    proxy_res = ensure_warp_ready(warp_index)
    is_ready, warp_index = proxy_res[0], proxy_res[1]
    active_proxy_url = getattr(proxy_res, "proxy_url", "") or get_warp_proxy_url(warp_index)

    if not is_ready:
        record_proxy_pool_failure()
        scheduled = schedule_failure_retry(task_data, "proxy_unavailable", warp_index)
        print(f"Task deferred={scheduled}: run_id={run_id} error=proxy_unavailable")
        with suppress(Exception):
            r.delete("active_task:info")
        return
    record_proxy_pool_success()

    env = os.environ.copy()
    env["EPIC_EMAIL"] = email
    env["EPIC_PASSWORD"] = password
    env["EPIC_PROFILE_ID"] = profile_id
    if mode == "verify":
        env["EPIC_VERIFY_ONLY"] = "1"
    target_games = task_data.get("retry_data", {}).get("target_games")
    if isinstance(target_games, list) and target_games:
        env["EPIC_TARGET_GAMES_JSON"] = json.dumps(target_games, ensure_ascii=False)
    env["TASK_SOFT_DEADLINE_EPOCH"] = str(time.time() + TASK_SOFT_TIMEOUT_SECONDS)
    disk = shutil.disk_usage(DATA_DIR)
    disk_percent = disk.used * 100 / disk.total if disk.total else 0
    if disk_percent >= 80:
        print(f"Disk usage warning: percent={disk_percent:.1f}")
    if disk_percent >= 85:
        env["EPIC_DISABLE_DEBUG_ARTIFACTS"] = "1"
    env["ENABLE_APSCHEDULER"] = "false"
    env["HTTP_PROXY"] = active_proxy_url
    env["HTTPS_PROXY"] = active_proxy_url

    cmd = ["xvfb-run", "-a", "python3", "app/deploy.py"]

    is_login_success = False
    has_critical_error = False
    is_fatal_failure = False
    is_already_owned = False
    collection_completed = False
    game_results: dict[str, str] = {}
    failure_signatures: list[str] = []
    discovered_games: list[str] = []

    # 🔥 新增：记录最终的错误类型
    final_error_type = None

    process = None
    try:
        process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=env, text=True, encoding="utf-8", errors="replace",
            bufsize=1, start_new_session=True
        )

        for line in iter_process_output(process, TASK_TIMEOUT_SECONDS):
            line = line.strip()
            if not line: continue

            # 过滤掉冗长的堆栈跟踪
            if is_verbose_traceback(line):
                continue

            # 汉化关键日志
            translated = translate_log(line)
            if translated is None:
                continue  # 完全过滤
            if translated:
                line = translated
            safe_line = redact_log_line(line, email, password)
            log_entry = f"[acct-{ref}] {safe_line}"
            print(log_entry)
            record_task_log(run_id, log_entry)

            # ============================================================
            # 🔥 新增：解析错误类型（格式: ❌ ERROR_TYPE:xxx）
            # ============================================================
            if "ERROR_TYPE:" in line:
                match = re.search(r"ERROR_TYPE:(\w+)", line)
                if match:
                    error_type = match.group(1)
                    final_error_type = error_type
                    print(f"🔍 检测到错误类型: {error_type}")

                    # 根据错误类型设置状态
                    if error_type in ERROR_TYPE_MESSAGES:
                        error_info = ERROR_TYPE_MESSAGES[error_type]
                        set_task_feedback(
                            task_data,
                            status=error_info["status"],
                            result=f"error_{error_type}",
                            hint=error_info.get("hint"),
                            error_type=error_type,
                        )

                        # 如果需要删除账号
                        if error_info.get("nuke"):
                            is_fatal_failure = True

                    continue

            # 解析最终错误类型（格式: ❌ FINAL_ERROR:xxx）
            if "FINAL_ERROR:" in line:
                match = re.search(r"FINAL_ERROR:(\w+)", line)
                if match:
                    final_error_type = match.group(1)
                    print(f"🔍 最终错误类型: {final_error_type}")
                continue

            # ============================================================
            # 🔥 新增：解析游戏收集错误（格式: ❌ GAME_ERROR:xxx）
            # ============================================================
            if "GAME_ERROR:" in line:
                match = re.search(r"GAME_ERROR:(\w+)", line)
                if match:
                    game_error = match.group(1)
                    if game_error == "unknown_error" and final_error_type in {
                        "driver_crash",
                        "page_timeout",
                    }:
                        game_error = final_error_type
                    final_error_type = game_error
                    print(f"🎮 检测到游戏收集错误: {game_error}")

                    # 根据错误类型设置状态
                    if game_error in ERROR_TYPE_MESSAGES:
                        error_info = ERROR_TYPE_MESSAGES[game_error]
                        set_task_feedback(
                            task_data,
                            status=error_info["status"],
                            result=f"game_error_{game_error}",
                            hint=error_info.get("hint"),
                            error_type=game_error,
                        )

                        # 如果需要删除账号
                        if error_info.get("nuke"):
                            is_fatal_failure = True

                    continue

            if "FAILURE_SIGNATURE:" in line:
                match = re.search(r"FAILURE_SIGNATURE:([\w:.-]+)", line)
                if match:
                    failure_signatures.append(match.group(1))
                    print(f"🔍 失败签名: {match.group(1)}")

            if "GAME_RESULT:" in line:
                try:
                    title, status = parse_game_result_line(line)
                    game_results[title] = status
                    record_game_result(DB_PATH, run_id, title, status)
                    print(f"🎮 游戏结果: {title} -> {status}")
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    print(f"⚠️ 无法解析游戏结果: {exc}")
                continue

            # 🛑 致命错误 A: 无法获取 Cookie
            if "context cookies is not available" in line:
                set_task_feedback(
                    task_data,
                    status="❌ 登录失败：无效账号",
                    result="fail",
                    state="failed",
                    error_type="invalid_account",
                )
                is_fatal_failure = True
                terminate_process_group(process)
                nuke_account_immediately(email, profile_id)
                return

            # 🛑 致命错误 B: 密码错误（兼容旧日志格式）
            if "invalid_account_credentials" in line or "账号或密码错误" in line:
                set_task_feedback(
                    task_data,
                    status="❌ 密码错误",
                    result="fail",
                    state="failed",
                    error_type="invalid_credentials",
                )
                terminate_process_group(process)
                nuke_account_immediately(email, profile_id)
                return

            if "Could not find Place Order button" in line:
                set_task_feedback(task_data, status="⚠️ 找不到下单按钮")
                has_critical_error = True

            if "Page.goto: Timeout" in line or re.search(r"Page\.goto: Timeout \d+ms exceeded", line):
                final_error_type = "page_timeout"
                _metric_inc("page_goto_timeout_total")
                set_task_feedback(task_data, status="⚠️ 页面导航超时，稍后低频重试")
                has_critical_error = True
            elif "Timeout 30000ms exceeded" in line:
                set_task_feedback(task_data, status="⚠️ 操作超时，重试中...")
                has_critical_error = True

            if (
                "Connection closed while reading from the driver" in line
                or "playwright/driver" in line
                or "target page, context or browser has been closed" in line.lower()
                or "targetclosederror" in line.lower()
            ):
                final_error_type = "driver_crash"
                set_task_feedback(task_data, status="⚠️ 浏览器驱动断连，准备延迟重试")

            # 验证码超时
            if "captcha response timeout" in line.lower() or "验证码响应超时" in line:
                set_task_feedback(task_data, status="⚠️ 验证码超时，重试中...")

            # 验证码成功
            if "Challenge success" in line or "验证码通过" in line:
                set_task_feedback(task_data, status="✅ 验证码通过")

            if "Already in the library" in line or "游戏已在库中" in line:
                is_already_owned = True
                has_critical_error = False  # 游戏已在库中，清除错误标记
                set_task_feedback(task_data, status="ℹ️ 游戏已在库中")

            # 游戏领取成功，清除错误标记
            if "任务完成" in line or "领取成功" in line:
                has_critical_error = False
                collection_completed = True

            if "所有周免游戏已在库中" in line:
                is_already_owned = True
                collection_completed = True

            # 登录成功识别（匹配多种日志格式）
            if "Authentication completed" in line or "already logged in" in line or "Epic Games 已登录" in line or "✅ 登录成功" in line:
                set_task_feedback(task_data, status="✅ 登录成功")
                is_login_success = True

            if '"title":' in line:
                try:
                    match = re.search(r'"title":\s*"([^"]+)"', line)
                    if match:
                        game_name = match.group(1)
                        set_task_feedback(task_data, status=f"🎁 发现: {game_name}")
                        if game_name not in discovered_games:
                            discovered_games.append(game_name)
                        scrape_and_download_image(game_name)
                except Exception as exc:
                    print(f"⚠️ 解析游戏标题失败: {exc}")

        return_code = process.wait(timeout=10)

        # 正常结束，执行常规瘦身
        clean_user_profile(profile_id)

        # 先把本轮已经领到的游戏入库，再判断是否要早退重试。
        # 此前下面三个早退分支都排在 report_success 之前就 return，于是走重试路径时
        # 本轮明明已经领到手的游戏不会写进 logs 表 —— docker-compose.yml 里那个
        # CLAIM_HISTORY_OFFSET（注释写着"用于补偿因入库 API 失效丢失的历史记录"）
        # 就是在给这个缺口打补丁。入库本身是幂等的（/api/report_game 先查后插、
        # record_game_result 用 ON CONFLICT），提前执行不会产生重复记录。
        successful_games, claimed_games, failed_games = summarize_game_results(game_results)
        report_failures = []
        for game_title in successful_games:
            if not report_success(email, game_title, run_id):
                report_failures.append(game_title)

        if failure_signatures and not successful_games and not is_fatal_failure:
            if register_failure_signature(task_data, failure_signatures[-1]):
                return

        if final_error_type == "cookie_invalid" and not is_fatal_failure:
            schedule_cookie_invalid_retry(task_data)
            return

        if final_error_type in {"network_timeout", "driver_crash"} and not is_fatal_failure:
            schedule_failure_retry(task_data, final_error_type, warp_index)
            return

        # captcha_invalid / login_page_timeout 同属"与账号无关、重试即可能通过"，
        # 一并走延迟重试。注意：只往 policies 加条目是不够的 —— 必须同时出现在
        # 这里的调度集合里，否则 schedule_failure_retry 根本不会被调用。
        if final_error_type in {
            "provider_timeout",
            "captcha_failed",
            "captcha_unsolved",
            "captcha_invalid",
            "login_page_timeout",
            "cloudflare_blocked",
        } and not is_fatal_failure:
            if final_error_type == "cloudflare_blocked":
                block_current_exit_ip(warp_index)
            schedule_failure_retry(task_data, final_error_type, warp_index)
            return

        if final_error_type == "page_timeout" and not is_fatal_failure:
            schedule_failure_retry(task_data, "page_timeout", warp_index)
            return

        if return_code != 0 and not final_error_type:
            final_error_type = "unknown"

        # 全部失败（无成功游戏）：Mechanism C 非确定性，值得低频补跑一次。
        # 此前这类账号 final_error_type=checkout_failed，但下面的调度集合
        # 不含它，于是直接落 manual_required，游戏永久丢失。这里补上覆盖。
        # schedule_failure_retry 对 checkout_failed 的策略是 (1, 1800)，最多一次，
        # 不会无限重试放大 WARP 负载。
        # 这里不拉黑出口：结账失败可能是账号侧原因（如 unconfirmed），不算 IP 级证据。
        if not successful_games and failed_games and not is_fatal_failure:
            retry_task = dict(task_data)
            retry_task["retry_data"] = dict(task_data.get("retry_data", {}))
            retry_task["retry_data"]["target_games"] = failed_games
            if schedule_failure_retry(retry_task, "checkout_failed", warp_index):
                return

        if successful_games:
            if failed_games or report_failures or (
                final_error_type and final_error_type not in {"success", "all_owned"}
            ):
                failure_parts = failed_games + report_failures
                failure_detail = ", ".join(failure_parts) or final_error_type
                partial_retry_count = int(task_data.setdefault("retry_data", {}).get("partial", 0))
                if failed_games and not report_failures and partial_retry_count < 1:
                    retry_task = dict(task_data)
                    retry_task["retry_data"] = dict(task_data["retry_data"])
                    retry_task["retry_data"]["partial"] = partial_retry_count + 1
                    retry_task["retry_data"]["target_games"] = failed_games
                    if schedule_failure_retry(retry_task, "checkout_failed"):
                        set_task_feedback(
                            retry_task,
                            status="⚠️ 部分游戏领取失败，已安排自动补跑",
                            result="retry_scheduled",
                            hint=f"已成功记录本轮已领取游戏，失败游戏稍后自动补跑: {failure_detail}",
                            state="deferred",
                            error_type="checkout_failed",
                        )
                        return
                set_task_feedback(
                    task_data,
                    status="⚠️ 部分游戏领取失败",
                    result="error_unknown_error",
                    hint=f"失败详情: {failure_detail}",
                    state="failed",
                    error_type=final_error_type or "checkout_failed",
                )
            elif failed_games:
                deferred_only = all(
                    game_results.get(title) == "deferred" for title in failed_games
                )
                if deferred_only:
                    retry_task = dict(task_data)
                    retry_task["retry_data"] = dict(task_data.get("retry_data", {}))
                    retry_task["retry_data"]["target_games"] = failed_games
                    if schedule_failure_retry(retry_task, "task_deadline", warp_index):
                        return
                set_task_feedback(
                    task_data,
                    status="⚠️ 领取结果无法确认",
                    result="unconfirmed",
                    hint="未确认的游戏已保留明细，请稍后人工复核",
                    state="manual_required",
                    error_type="unconfirmed",
                )
            elif not mark_cycle_complete_if_ready(DB_PATH, run_id):
                set_task_feedback(
                    task_data,
                    status="⚠️ 本周期游戏尚未全部确认",
                    result="unconfirmed",
                    hint="只有本周期全部周免均为已领取或已拥有才会标记完成",
                    state="manual_required",
                    error_type="cycle_incomplete",
                )
            elif claimed_games:
                set_task_feedback(
                    task_data,
                    status=f"🎉 已领取 {len(claimed_games)} 个游戏",
                    result="success_new",
                    state="succeeded",
                )
            else:
                set_task_feedback(
                    task_data,
                    status="✅ 任务完成（已在库中）",
                    result="success_owned",
                    state="succeeded",
                )
            return

        if final_error_type and final_error_type not in {"success", "all_owned"}:
            error_info = ERROR_TYPE_MESSAGES.get(final_error_type, ERROR_TYPE_MESSAGES["unknown"])
            set_task_feedback(
                task_data,
                status=error_info["status"],
                result=f"error_{final_error_type}",
                hint=error_info.get("hint"),
                state="failed",
                error_type=final_error_type,
            )
            return

        # Backward-compatible fallback for older deploy output.
        if collection_completed and discovered_games and not has_critical_error:
            for game_title in discovered_games:
                report_success(email, game_title, run_id)
            if not mark_cycle_complete_if_ready(DB_PATH, run_id):
                set_task_feedback(
                    task_data,
                    status="⚠️ 本周期游戏尚未全部确认",
                    result="unconfirmed",
                    state="manual_required",
                    error_type="cycle_incomplete",
                )
                return
            set_task_feedback(task_data, status="🎉 领取成功！", result="success_new", state="succeeded")
            return

        if is_already_owned and not has_critical_error:
            if not mark_cycle_complete_if_ready(DB_PATH, run_id):
                set_task_feedback(
                    task_data,
                    status="⚠️ 本周期游戏尚未全部确认",
                    result="unconfirmed",
                    state="manual_required",
                    error_type="cycle_incomplete",
                )
                return
            set_task_feedback(
                task_data,
                status="✅ 任务完成（已在库中）",
                result="success_owned",
                state="succeeded",
            )
            return

        if mode == 'verify':
            if is_login_success and not is_fatal_failure and not has_critical_error:
                set_task_feedback(
                    task_data,
                    status="✅ 验证通过",
                    result="success",
                    state="succeeded",
                )
            else:
                set_task_feedback(
                    task_data,
                    status="❌ 验证失败",
                    result="fail",
                    state="failed",
                    error_type=final_error_type or "verification_failed",
                )
        else:
            set_task_feedback(
                task_data,
                status="❌ 未能确认领取结果",
                result="fail",
                state="failed",
                error_type=final_error_type or "unconfirmed",
            )

    except subprocess.TimeoutExpired:
        print(f"Task hard timeout: run_id={run_id} limit={TASK_TIMEOUT_SECONDS}s")
        schedule_failure_retry(task_data, "task_deadline", warp_index)
    except Exception as e:
        print(f"Task error: run_id={run_id} type={type(e).__name__}")
        traceback.print_exc()
        set_task_feedback(
            task_data,
            status="❌ 系统错误",
            result="fail",
            state="failed",
            error_type="system_error",
        )
    finally:
        if process and process.poll() is None:
            terminate_process_group(process)
        cleanup_residual_browser_processes()
        reap_child_processes()
        # 清理失败不能影响任务结果：这里抛异常会被 main_loop 当成任务失败，
        # 进而把已成功的任务改写成 failed。
        try:
            clean_tmp_runtime_artifacts()
        except Exception as exc:
            print(f"Runtime artifact cleanup failed: type={type(exc).__name__}")
        runtime_metrics = log_worker_runtime_health(f"after_task:{ref}")
        duration = time.monotonic() - started_at
        print(
            "worker_metric "
            f"browser_task_duration_seconds={duration:.3f} "
            f"browser_process_count={runtime_metrics['process_count']} "
            f"page_goto_timeout_total={WORKER_METRICS['page_goto_timeout_total']} "
            f"unhandled_asyncio_future_total={WORKER_METRICS['unhandled_asyncio_future_total']}"
        )
        with suppress(Exception):
            r.delete("active_task:info")
            fin_line = f"[acct-{ref}] 🏁 任务执行完成"
            record_task_log(run_id, fin_line)

            task_status = r.get(task_redis_key(run_id, "status")) or "completed"
            last_task = {
                "run_id": run_id,
                "account_ref": ref,
                "mode": mode or "claim",
                "finished_at": int(time.time()),
                "duration_seconds": round(duration, 1),
                "status": task_status,
            }
            r.set("last_task:info", json.dumps(last_task, ensure_ascii=False), ex=86400)

def main_loop():
    log_worker_boot_info()
    print(f"Worker version: git_sha={os.getenv('GIT_SHA', 'unknown')} build_time={os.getenv('BUILD_TIME', 'unknown')}")
    with suppress(Exception):
        from app.secure_store import reconcile_stale_running_tasks
        reconciled = reconcile_stale_running_tasks(DB_PATH)
        if reconciled > 0:
            print(f"🧹 启动自愈：已将 {reconciled} 个异常中断的历史 running 任务标记为 failed")
    cipher = CredentialCipher.from_environment()
    threading.Thread(target=worker_heartbeat_loop, name="worker-heartbeat", daemon=True).start()
    while True:
        _mark_main_loop_alive()
        if _sigchld_seen:
            reap_child_processes()
        move_due_scheduled_tasks()
        move_due_retry_tasks()
        if proxy_breaker_open():
            # 只暂停取任务；到期队列照常搬运，排队的任务等熔断关闭后再跑。
            time.sleep(PROXY_BREAKER_POLL_SECONDS)
            continue
        try:
            task = r.blpop("task_queue", timeout=10)
        except (redis.exceptions.TimeoutError, redis.exceptions.ConnectionError) as exc:
            # Redis 短暂不可读时保活 worker，不让 supervisor 反复重启浏览器容器。
            # 关闭连接池后下一轮会自动建立新连接；不丢队列数据。
            print(f"Redis queue poll transient failure: {type(exc).__name__}")
            with suppress(Exception):
                r.close()
            time.sleep(1)
            continue
        if task:
            _, data_json = task
            task_data = None
            run_id = None
            try:
                payload = json.loads(data_json)
                run_id = payload["run_id"]
                context = load_task_context(DB_PATH, cipher, run_id)
                task_data = {
                    "run_id": context.run_id,
                    "email": context.email,
                    "password": context.password,
                    "profile_id": context.profile_id,
                    "mode": context.mode,
                    "attempt": context.attempt,
                    "retry_data": context.retry_data,
                }
                if not task_cycle_is_active(DB_PATH, context.retry_data):
                    update_task(
                        DB_PATH,
                        run_id,
                        state="failed",
                        error_type="cycle_obsolete",
                        status_message="周免周期已变化，旧任务已取消",
                    )
                    r.delete(f"task_lock:{context.account_ref}")
                    task_data = None
                    continue
                if task_run_is_terminal(DB_PATH, run_id):
                    # 终态任务不会被合法地重新入队；残留条目（如重启修复后仍留在队列里的）
                    # 直接丢弃，避免同一账号被重复执行、终态被覆盖。
                    print(f"Skip terminal task from queue: run_id={run_id}")
                    task_data = None
                    continue
                # retry_pending 的语义统一为「重试已排期但尚未开始执行」。
                # 此前只有 move_due_retry_tasks 会删它，而 schedule_cookie_invalid_retry
                # 是直接 rpush 到 task_queue、不经过延迟队列的，于是该键永远留着，
                # 下面 finally 里的判定就永远不删 task_lock —— 账号被锁死 TASK_LOCK_SECONDS。
                r.delete(f"retry_pending:{run_id}")
                r.setex(f"task_lock:{context.account_ref}", TASK_LOCK_SECONDS, "running")
                _mark_main_loop_alive(time.monotonic())
                try:
                    run_task(task_data)
                finally:
                    _mark_main_loop_alive(None)
            except Exception as exc:
                print(f"Task context load failed: type={type(exc).__name__}")
                if run_id:
                    with suppress(Exception):
                        update_task(
                            DB_PATH,
                            run_id,
                            state="failed",
                            error_type="task_context_unavailable",
                            status_message="任务上下文不可用",
                        )
                    with suppress(Exception), connect(DB_PATH) as conn:
                        row = conn.execute(
                            "SELECT email FROM task_runs WHERE run_id=?", (run_id,)
                        ).fetchone()
                        if row:
                            r.delete(f"task_lock:{account_ref(row['email'])}")
            finally:
                if task_data:
                    run_id = task_data["run_id"]
                    if not r.exists(f"retry_pending:{run_id}"):
                        r.delete(f"task_lock:{account_ref(task_data['email'])}")
            if TASK_SPACING_SECONDS > 0:
                time.sleep(TASK_SPACING_SECONDS)
            reap_child_processes()
        else:
            reap_child_processes()
            time.sleep(0.1)

if __name__ == "__main__":
    main_loop()
