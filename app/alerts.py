"""低噪声告警：只在状态变化时发送，同类 1 小时冷却，另出每日摘要。

ALERT_WEBHOOK_URL 未配置时只写日志。消息里不放账号、IP 等隐私内容。
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timezone

ALERT_COOLDOWN_SECONDS = 3600
ALERT_STATE_TTL_SECONDS = 7 * 86400
WORKER_STALL_SECONDS = 180
ZERO_SUCCESS_SECONDS = 36 * 3600


def _hours_until(ends_at: str | None, now: datetime) -> float | None:
    if not ends_at:
        return None
    try:
        return (datetime.fromisoformat(ends_at.replace("Z", "+00:00")) - now).total_seconds() / 3600
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def evaluate_conditions(snapshot: dict, now: datetime | None = None) -> dict[str, tuple[bool, str]]:
    now = now or datetime.now(timezone.utc)
    progress = snapshot.get("cycle_progress") or {}
    done, total = int(progress.get("done") or 0), int(progress.get("total") or 0)
    unavailable = int(progress.get("unavailable") or 0)
    incomplete = total > 0 and done + unavailable < total
    hours_left = _hours_until(progress.get("ends_at"), now)
    heartbeat = snapshot.get("heartbeat_age_seconds")
    success_age = snapshot.get("last_success_age_seconds")
    # 新周期先给调度和执行留出窗口，完全没有成功记录也能发出停滞告警。
    cycle_age = progress.get("age_seconds")
    observed_age = success_age if cycle_age is None else (
        cycle_age if success_age is None else min(cycle_age, success_age)
    )
    in_window = incomplete and hours_left is not None and hours_left > 0
    return {
        "proxy_breaker": (bool(snapshot.get("proxy_breaker_open")), "代理池熔断已打开，领取暂停"),
        "worker_stalled": (
            heartbeat is None or heartbeat > WORKER_STALL_SECONDS,
            "worker 心跳停滞",
        ),
        "zero_success": (
            incomplete and observed_age is not None and observed_age > ZERO_SUCCESS_SECONDS,
            f"超过 {ZERO_SUCCESS_SECONDS // 3600} 小时没有确认入库，周期进度 {done}/{total}",
        ),
        "cycle_deadline_24h": (
            in_window and hours_left < 24,
            f"周期距截止不足 24 小时，进度 {done}/{total}",
        ),
        "cycle_deadline_6h": (
            in_window and hours_left < 6,
            f"周期距截止不足 6 小时，进度 {done}/{total}",
        ),
    }


def send_alert(message: str) -> bool:
    print(f"ALERT {message}")
    url = os.getenv("ALERT_WEBHOOK_URL", "").strip()
    if not url:
        return False
    body = json.dumps({"text": f"[epic-kiosk] {message}"}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=10):
            return True
    except Exception as exc:
        print(f"Alert delivery failed: type={type(exc).__name__}")
        return False


def run_alert_checks(redis_client, snapshot: dict, now: datetime | None = None, sender=send_alert) -> list[str]:
    now = now or datetime.now(timezone.utc)
    sent: list[str] = []
    for name, (active, message) in evaluate_conditions(snapshot, now).items():
        state_key = f"alert:state:{name}"
        was_active = bool(redis_client.get(state_key))
        if active == was_active:
            continue
        if active:
            redis_client.set(state_key, "1", ex=ALERT_STATE_TTL_SECONDS)
            # 抖动时状态照常翻转，但冷却期内不重复发送。
            if redis_client.set(f"alert:cooldown:{name}", "1", nx=True, ex=ALERT_COOLDOWN_SECONDS):
                sender(message)
                sent.append(name)
        else:
            redis_client.delete(state_key)
            sender(f"已恢复：{message}")
            sent.append(f"{name}:recovered")

    digest_key = f"alert:digest:{now.strftime('%Y%m%d')}"
    if redis_client.set(digest_key, "1", nx=True, ex=2 * 86400):
        progress = snapshot.get("cycle_progress") or {}
        success_age = snapshot.get("last_success_age_seconds")
        success_text = "无记录" if success_age is None else f"{success_age // 3600} 小时前"
        sender(
            f"每日摘要：周期进度 {progress.get('done', 0)}/{progress.get('total', 0)}，"
            f"最近确认入库 {success_text}"
        )
        sent.append("digest")
    return sent
