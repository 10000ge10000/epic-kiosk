"""不依赖浏览器的结果校验和日志脱敏规则。"""

from __future__ import annotations

import re
from datetime import datetime, timezone


class PurchaseReviewRequired(RuntimeError):
    """商品或结账操作未明确标为免费，必须停止并由用户自行核对。"""


def free_offer(item: dict, now: datetime | None = None) -> dict | None:
    """同时检查活动时间和实际折后价。缺失、非数字、布尔值均不能作为零价证明。"""
    now = now or datetime.now(timezone.utc)
    try:
        amount = item["price"]["totalPrice"]["discountPrice"]
        if type(amount) is not int or amount != 0:
            return None
        groups = item["promotions"]["promotionalOffers"]
        if not isinstance(groups, list):
            return None
        for group in groups:
            for offer in group["promotionalOffers"]:
                setting = offer["discountSetting"]
                pct = setting["discountPercentage"]
                if setting["discountType"] != "PERCENTAGE" or type(pct) is not int or pct != 0:
                    continue
                start = datetime.fromisoformat(offer["startDate"])
                end = datetime.fromisoformat(offer["endDate"])
                if start <= now < end:
                    return offer
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return None


def check_free_action(label: str | None, *, checkout: bool = False) -> None:
    expected = "add to library" if checkout else "get"
    if not isinstance(label, str) or " ".join(label.casefold().split()) != expected:
        raise PurchaseReviewRequired("未确认免费操作，已停止。请在官方商店核对商品与价格。")


def driver_disconnected(error: Exception | str) -> bool:
    value = f"{type(error).__name__} {error}".casefold()
    return any(
        part in value
        for part in (
            "connection closed while reading from the driver",
            "browsercontext.close: connection closed",
            "target page, context or browser has been closed",
            "targetclosederror",
            "pageclosederror",
            "browserclosederror",
            "playwright/driver",
            "node.js v",
        )
    )


# 日志可同时来自请求头、URL、JSON 和异常文本。整段去掉认证头，避免只遮住 Bearer。
_HEADER = re.compile(
    r"""(?ix)["']?\b(?:proxy-authorization|authorization|set-cookie|cookie)["']?\s*[:=][^\r\n]*"""
)
_FIELD = re.compile(
    r"""(?ix)(?:["']?\b(?:[\w.-]{0,64}(?:api[_-]?key|token|password|passwd|secret|sessionid)|signature)["']?
        \s*[:=]\s*)(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,;&]+)"""
)
_URL = re.compile(r"""(?i)\b(?:https?|socks5h?)://[^\s"'<>]+""")
_EMAIL = re.compile(r"""(?i)[\w.!#$%&'*+/=?^_{|}~-]+@[\w.-]+\.[a-z]{2,63}""")
_LONG_VALUE = re.compile(r"\b[A-Za-z0-9_-]{80,}\b")


def redact_message(message: str, *private: str) -> str:
    value = str(message)
    for secret in private:
        if secret:
            value = value.replace(secret, "<redacted>")
    value = _HEADER.sub("<redacted>", value)
    value = _URL.sub("<url>", value)
    value = _FIELD.sub("<redacted>", value)
    value = _EMAIL.sub("<email>", value)
    value = re.sub(r"(?i)\bbearer\s+\S+", "<redacted>", value)
    return _LONG_VALUE.sub("<redacted>", value)
