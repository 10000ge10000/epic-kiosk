# -*- coding: utf-8 -*-
"""One-off manual Epic login session with screenshot/control over Redis.

Run this inside the worker image with a persistent EPIC_PROFILE_ID. It exposes
a JPEG screenshot under DATA_DIR/manual_login/<session>.jpg and accepts simple
mouse/keyboard commands from the web control page.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlparse

import redis
from browserforge.fingerprints import Screen
from camoufox.async_api import AsyncCamoufox

from services.epic_games_service import URL_LOGIN
from settings import settings

SESSION_ID = os.getenv("MANUAL_LOGIN_SESSION_ID", "")
EMAIL = os.getenv("EPIC_EMAIL", "")
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
SESSION_TTL_SECONDS = int(os.getenv("MANUAL_LOGIN_TTL_SECONDS", "1800"))
SCREENSHOT_INTERVAL_SECONDS = float(os.getenv("MANUAL_LOGIN_SCREENSHOT_INTERVAL", "0.8"))
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DB_PATH = os.getenv("DB_PATH", str(DATA_DIR / "kiosk.db"))
SESSION_DIR = DATA_DIR / "manual_login"

r = redis.Redis(host=REDIS_HOST, port=6379, decode_responses=True)


def key(name: str) -> str:
    return f"manual_login:{name}:{SESSION_ID}"


def set_status(status: str, msg: str) -> None:
    payload = {
        "status": status,
        "msg": msg,
        "updated_at": int(time.time()),
    }
    r.setex(key("status"), SESSION_TTL_SECONDS, json.dumps(payload, ensure_ascii=False))
    r.setex(f"manual_login:owner:{SESSION_ID}", SESSION_TTL_SECONDS, "1")
    if status in {"success", "cancelled", "expired", "error"}:
        r.delete(key("control"))
        (SESSION_DIR / f"{SESSION_ID}.jpg").unlink(missing_ok=True)


def proxy_config() -> dict | None:
    value = os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY")
    if not value:
        return None
    parsed = urlparse(value)
    config = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        config["username"] = parsed.username
    if parsed.password:
        config["password"] = parsed.password
    return config


def read_password() -> str:
    try:
        from app.secure_store import CredentialCipher, connect

        with connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT credential_ciphertext FROM accounts WHERE email=?", (EMAIL,)
            ).fetchone()
        if row and row["credential_ciphertext"]:
            return CredentialCipher.from_environment().decrypt(row["credential_ciphertext"])
    except Exception as exc:
        print(f"manual login: password unavailable type={type(exc).__name__}", flush=True)
    return ""


async def is_logged_in(page) -> bool:
    with suppress(Exception):
        status = await page.locator("//egs-navigation").get_attribute("isloggedin", timeout=2000)
        if str(status).lower() == "true":
            return True
    with suppress(Exception):
        url = (page.url or "").lower()
        if "epicgames.com/id/login" not in url and "account/personal" in url:
            return True
    return False


async def apply_command(page, command: dict) -> None:
    kind = command.get("type")
    if kind == "click":
        await page.mouse.click(float(command.get("x", 0)), float(command.get("y", 0)))
    elif kind == "drag":
        await page.mouse.move(float(command.get("x", 0)), float(command.get("y", 0)))
        await page.mouse.down()
        await page.mouse.move(
            float(command.get("x2", 0)),
            float(command.get("y2", 0)),
            steps=int(command.get("steps", 20)),
        )
        await page.mouse.up()
    elif kind == "type":
        text = str(command.get("text", ""))
        if text:
            await page.keyboard.type(text, delay=25)
    elif kind == "press":
        await page.keyboard.press(str(command.get("key", "Enter")))
    elif kind == "reload":
        await page.reload(wait_until="domcontentloaded")
    elif kind == "fill":
        selector = str(command.get("selector", ""))
        value = str(command.get("text", ""))
        if selector:
            await page.locator(selector).first.fill(value)
    elif kind == "goto":
        url = str(command.get("url", URL_LOGIN))
        if url.startswith("https://"):
            await page.goto(url, wait_until="domcontentloaded")
    elif kind == "finish":
        if await is_logged_in(page):
            set_status("success", "✅ 登录态已保存，可以关闭本页")
            raise SystemExit(0)
        set_status("waiting", "浏览器还没有检测到已登录，请先完成 Epic 登录")
    elif kind == "cancel":
        set_status("cancelled", "已取消本次人工登录")
        raise SystemExit(3)


async def main() -> int:
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", SESSION_ID) or not EMAIL:
        raise SystemExit("MANUAL_LOGIN_SESSION_ID and EPIC_EMAIL are required")

    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = SESSION_DIR / f"{SESSION_ID}.jpg"
    password = read_password()
    set_status("starting", "正在启动远程登录浏览器...")

    async with AsyncCamoufox(
        persistent_context=True,
        user_data_dir=settings.user_data_dir,
        screen=Screen(max_width=1920, max_height=1080, min_height=1080, min_width=1920),
        humanize=0.2,
        headless=True,
        proxy=proxy_config(),
    ) as browser:
        page = browser.pages[0] if browser.pages else await browser.new_page()
        await page.set_viewport_size({"width": 1280, "height": 720})
        await page.goto(URL_LOGIN, wait_until="domcontentloaded", timeout=60000)
        set_status("waiting", "请在画面中完成 Epic 登录和验证码")

        deadline = time.time() + SESSION_TTL_SECONDS
        last_shot = 0.0
        filled_email = False
        filled_password = False
        while time.time() < deadline:
            while True:
                raw = r.lpop(key("control"))
                if not raw:
                    break
                try:
                    command = json.loads(raw)
                    await apply_command(page, command)
                    if command.get("type") in {"reload", "goto"}:
                        filled_email = False
                        filled_password = False
                except SystemExit:
                    raise
                except Exception as exc:
                    set_status("waiting", f"操作失败: {type(exc).__name__}")

            # Best-effort prefill; the human can still edit both fields in the picture.
            if not filled_email:
                with suppress(Exception):
                    email_input = page.locator("#email").first
                    if await email_input.count() and await email_input.is_visible(timeout=300):
                        if not await email_input.input_value():
                            await email_input.fill(EMAIL)
                        filled_email = True
                        set_status("waiting", "邮箱已填入，请完成页面上的验证码")
            if not filled_password:
                with suppress(Exception):
                    password_input = page.locator("#password").first
                    if await password_input.count() and await password_input.is_visible(timeout=300):
                        if password:
                            await password_input.fill(password)
                        filled_password = True
                        set_status("waiting", "密码已填入，请完成页面上的验证码")

            now = time.time()
            if now - last_shot >= SCREENSHOT_INTERVAL_SECONDS:
                try:
                    await page.screenshot(path=str(screenshot_path), type="jpeg", quality=75, full_page=False)
                    if await is_logged_in(page):
                        set_status("ready", "✅ 已检测到登录成功，请点击「完成并保存」")
                    else:
                        set_status("waiting", "请在画面中完成 Epic 登录和验证码")
                except Exception as exc:
                    set_status("waiting", f"截图失败: {type(exc).__name__}")
                last_shot = now

            await asyncio.sleep(0.2)

    set_status("expired", "登录会话已过期，请重新发起")
    return 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
