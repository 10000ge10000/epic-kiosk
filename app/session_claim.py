"""仅通过标准浏览器已有登录状态访问商店。无密码登录、验证处理或出口轮换。"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from app.safety import driver_disconnected

STORE = "https://store.epicgames.com"
CHECK = re.compile(
    r"captcha|verify (your|you are)|security check|two.factor|verification code|"
    r"confirm your account|enter your age|date of birth|end user license|"
    r"accept (the|our) terms|are you human|checking your browser|验证码|安全验证|出生日期",
    re.I,
)
CTA = "button[data-testid='purchase-cta-button']:visible,button[class*='sidebarBuyButton']:visible"


class Stop(Exception):
    pass


def resolve_product(game, items):
    found = []
    for item in items:
        if item.get("id") != game["id"] or item.get("namespace") != game["namespace"]:
            continue
        if item.get("title") != game["title"]:
            continue
        if not all(
            datetime.fromisoformat(item[k]) == datetime.fromisoformat(game[k])
            for k in ("promotion_start", "promotion_end")
        ):
            continue
        if (
            not datetime.fromisoformat(game["promotion_start"])
            <= datetime.now(timezone.utc)
            < datetime.fromisoformat(game["promotion_end"])
        ):
            raise Stop("offer_expired")
        slug = item.get("slug")
        if isinstance(slug, str) and re.fullmatch("[a-zA-Z0-9_-]+", slug):
            found.append(STORE + "/en-US/p/" + slug)
    if len(found) != 1:
        raise Stop("offer_unverified")
    return found[0]


def guard(page, url, blocked):
    if blocked:
        raise Stop(blocked[0])
    if page.url.split("?")[0].rstrip("/") != url:
        raise Stop("session_invalid")
    for frame in page.frames:
        if frame != page.main_frame and not frame.frame_element().is_visible():
            continue
        if re.search(
            r"captcha|/challenge|/login|/verify|/eula|/mfa|/consent|/authorize", frame.url, re.I
        ):
            raise Stop("verification_required")
        if frame.locator(
            "input[type=password]:visible, input[autocomplete=one-time-code]:visible"
        ).count():
            raise Stop("verification_required")
        text = frame.locator("body").inner_text(timeout=2000)
        if CHECK.search(text):
            raise Stop("verification_required")
        if re.search(r"unavailable in your platform or region", text, re.I):
            raise Stop("region_unavailable")
        if re.search(r"(?im)^\s*(sign in|log in|登录)\s*$", text):
            raise Stop("session_invalid")


def response_stop(response, *, document=False):
    if response is None:
        return "navigation_failed"
    if response.headers.get("cf-mitigated") == "challenge":
        return "verification_required"
    if response.status == 429:
        return "rate_limited"
    if response.status == 401:
        return "session_invalid"
    if response.status == 403:
        return "document_denied" if document else "frame_denied"
    if document and response.status != 200:
        if response.status == 407:
            return "proxy_auth_required"
        if response.status >= 500:
            return "upstream_error"
        return "product_http_error"
    return None


def collect(page, game, url):
    blocked = []

    def watch(response):
        if response.request.is_navigation_request():
            reason = response_stop(response)
            if reason:
                blocked.append(reason)

    page.on("response", watch)
    page.on("popup", lambda _: blocked.append("verification_required"))
    page.on("dialog", lambda _: blocked.append("verification_required"))
    page.set_default_timeout(3500)
    response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
    reason = response_stop(response, document=True)
    if reason:
        raise Stop(reason)
    phase = "initial"
    deadline = time.monotonic() + 36
    while time.monotonic() < deadline:
        guard(page, url, blocked)
        if datetime.now(timezone.utc) >= datetime.fromisoformat(game["promotion_end"]):
            raise Stop("offer_expired")
        button = page.locator(CTA)
        if (
            button.count() != 1
            or not page.get_by_role("heading", name=game["title"], exact=True).count()
        ):
            page.wait_for_timeout(500)
            continue
        text = button.inner_text().strip().casefold()
        if text in ("owned", "in library"):
            return "claimed" if phase == "submitted" else "owned"
        if phase == "initial":
            if text != "get" or not button.is_enabled():
                raise Stop("purchase_review_required")
            # 需有明确的登录状态，禁止通过点击商品来触发登录。
            if not page.locator(
                "header [data-testid='account-menu']:visible,header [aria-label='Account']:visible,header a[href*='/account/']:visible"
            ).count():
                page.wait_for_timeout(500)
                continue
            if not page.get_by_text("Free", exact=True).count():
                raise Stop("offer_unverified")
            guard(page, url, blocked)
            button.and_(page.get_by_role("button", name="Get", exact=True)).click(timeout=1500)
            phase = "checkout"
        elif phase == "checkout":
            for frame in page.frames:
                location = urlsplit(frame.url)
                if (
                    location.scheme != "https"
                    or location.hostname != "store.epicgames.com"
                    or location.path != "/checkout"
                ):
                    continue
                confirm = frame.get_by_role("button", name="Add to library", exact=True)
                if confirm.count() != 1 or not confirm.is_visible():
                    continue
                summary = frame.locator("body").inner_text()
                if game["title"].casefold() not in summary.casefold() or not re.search(
                    r"(?im)^\s*(?:total|order total)\s*:?\s*(?:free|(?:US)?[$€£¥]0[.,]00)\s*$",
                    summary,
                ):
                    raise Stop("purchase_review_required")
                guard(page, url, blocked)
                confirm.click(timeout=1500)
                phase = "submitted"
                break
        page.wait_for_timeout(500)
    raise Stop("session_unconfirmed" if phase == "initial" else "unconfirmed")


def check_profile_version(compatibility, browser_version):
    version = re.search(r"LastVersion=(\d+)", compatibility)
    if not version or int(version[1]) != int(browser_version.split(".")[0]):
        raise Stop("profile_incompatible")


def run(request):
    from playwright.sync_api import sync_playwright

    path = Path(request["profile"])
    if not path.is_dir() or path.is_symlink() or not (path / "cookies.sqlite").is_file():
        raise Stop("session_missing")
    game = request["game"]
    url = resolve_product(game, request["catalog"])
    metadata = path / "compatibility.ini"
    if not metadata.is_file() or metadata.is_symlink():
        raise Stop("profile_incompatible")
    from playwright import __file__ as package

    releases = json.loads((Path(package).parent / "driver/package/browsers.json").read_text())
    browser_version = next(
        b["browserVersion"] for b in releases["browsers"] if b["name"] == "firefox"
    )
    check_profile_version(metadata.read_text(), browser_version)
    with sync_playwright() as pw:
        browser = pw.firefox.launch_persistent_context(
            user_data_dir=str(path),
            headless=True,
            timeout=15000,
            proxy={"server": request["proxy"]},
            firefox_user_prefs={"signon.rememberSignons": False, "signon.autofillForms": False},
        )
        try:
            if len(browser.pages) != 1 or browser.pages[0].url != "about:blank":
                raise Stop("session_unconfirmed")
            return collect(browser.pages[0], game, url)
        finally:
            browser.close()


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Stop as stop:
        result = str(stop)
    except Exception as err:
        if type(err).__name__ == "TimeoutError":
            result = "session_timeout"
        else:
            result = "driver_crash" if driver_disconnected(err) else "browser_error"
    print(json.dumps({"result": result}))
