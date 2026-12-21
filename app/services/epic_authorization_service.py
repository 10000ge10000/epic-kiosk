# -*- coding: utf-8 -*-
"""
@Time    : 2025/7/16 22:13
@Author  : QIN2DIM
@GitHub  : https://github.com/QIN2DIM
@Desc    :
"""
import asyncio
import json
import os
import time
import urllib.parse
from contextlib import suppress
from enum import Enum

from hcaptcha_challenger.agent import AgentV
from loguru import logger
from playwright.async_api import expect, Page, Response

from settings import RUNTIME_DIR, captcha_last_call_provider_timeout, settings
from services.captcha import HCaptchaChallengerSolver
from services.captcha.solver import CaptchaSolveStatus, TwoCaptchaTokenSolver, inject_hcaptcha_token

URL_CLAIM = "https://store.epicgames.com/en-US/free-games"
LOGIN_FAST_RESULT_TIMEOUT = 15
LOGIN_AFTER_CAPTCHA_TIMEOUT = 60
LOGIN_AFTER_RESUBMIT_TIMEOUT = 45


async def _await_with_cleanup(awaitable, timeout: float):
    """超时后显式取消并等待底层任务，避免登录阶段 Future 泄漏。"""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.wait_for(task, timeout=timeout)
    except BaseException:
        if not task.done():
            task.cancel()
        with suppress(BaseException):
            await task
        raise


class ErrorType(Enum):
    """
    错误类型枚举，用于精细化区分不同错误，便于前端展示不同提示

    设计思路：
    - 每种错误类型对应不同的用户操作建议
    - 前端根据错误类型展示不同的弹窗内容
    - 便于日志分析和问题排查
    """
    # 成功，无错误
    SUCCESS = "success"

    # 账号或密码错误 - 需要用户检查密码重新提交
    INVALID_CREDENTIALS = "invalid_credentials"

    # Epic 提示该邮箱没有账号 - 多为邮箱填错，需要用户核对邮箱后重新提交
    EMAIL_NOT_FOUND = "email_not_found"

    # 账号被锁定 - 需要用户联系 Epic 客服
    ACCOUNT_LOCKED = "account_locked"

    # EULA 协议处理失败 - 需要用户手动登录 Epic 接受协议
    EULA_FAILED = "eula_failed"

    # 验证码识别失败/超时 - 建议用户稍后重试
    CAPTCHA_FAILED = "captcha_failed"

    # 模型供应商在预算内均不可用
    PROVIDER_TIMEOUT = "provider_timeout"

    # 验证码已出现但自动识别未完成
    CAPTCHA_UNSOLVED = "captcha_unsolved"

    # 验证码需要人工处理 - hCaptcha 动物拖拽题自动识别不稳定
    CAPTCHA_MANUAL_REQUIRED = "captcha_manual_required"

    # Epic 已收到 hCaptcha token 但判定无效 - 语义是"请刷新页面重试"，可自动重试
    CAPTCHA_INVALID = "captcha_invalid"

    # 登录表单未按预期变为可交互（多为邮箱步骤 hCaptcha 门禁挡住按钮）- 可自动重试
    LOGIN_PAGE_TIMEOUT = "login_page_timeout"

    # 登录超时 - 可能是网络问题，建议稍后重试
    LOGIN_TIMEOUT = "login_timeout"

    # 网络超时 - Epic 服务不可达
    NETWORK_TIMEOUT = "network_timeout"

    # Cookie 无效 - 需要重新登录
    COOKIE_INVALID = "cookie_invalid"

    # 账号开启了两步验证 - 自动化无法完成邮箱验证码环节，需用户自行关闭
    TWO_FACTOR_REQUIRED = "two_factor_required"

    # 未知错误 - 需要用户查看日志
    UNKNOWN = "unknown"


class LoginFailedException(Exception):
    """
    登录失败异常

    携带错误类型信息，便于上层调用者判断具体失败原因
    """
    def __init__(self, error_type: ErrorType, message: str = ""):
        self.error_type = error_type
        self.message = message
        super().__init__(message)


class EpicAuthorization:

    def __init__(self, page: Page):
        self.page = page

        self._is_login_success_signal = asyncio.Queue()
        self._is_refresh_csrf_signal = asyncio.Queue()
        self._login_error_code = None  # 存储登录错误码

    async def _save_login_debug(self, reason: str):
        """保存登录失败现场，便于排查 Epic/hCaptcha 页面变化。"""
        if os.getenv("EPIC_DISABLE_DEBUG_ARTIFACTS") == "1":
            logger.warning("Disk pressure active; skip login debug artifacts")
            return
        safe_reason = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in reason) or "unknown"
        debug_dir = RUNTIME_DIR.joinpath("login_debug")
        with suppress(Exception):
            debug_dir.mkdir(parents=True, exist_ok=True)

        timestamp = int(time.time())

        with suppress(Exception):
            screenshot_path = debug_dir.joinpath(f"{timestamp}_{safe_reason}.png")
            await self.page.screenshot(path=str(screenshot_path), full_page=True)
            logger.warning(f"🧾 已保存登录失败截图: {screenshot_path}")

        with suppress(Exception):
            html_path = debug_dir.joinpath(f"{timestamp}_{safe_reason}.html")
            html_path.write_text(await self.page.content(), encoding="utf-8")
            logger.warning(f"🧾 已保存登录失败 HTML: {html_path}")

        with suppress(Exception):
            frames_path = debug_dir.joinpath(f"{timestamp}_{safe_reason}_frames.json")
            frames = [
                {"index": idx, "name": frame.name, "url": frame.url}
                for idx, frame in enumerate(self.page.frames)
            ]
            frames_path.write_text(json.dumps(frames, indent=2, ensure_ascii=False), encoding="utf-8")
            logger.warning(f"🧾 已保存登录 frame 列表: {frames_path}")

    async def _has_visible_hcaptcha_challenge(self, timeout_ms: int = 1000) -> bool:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            for frame in self.page.frames:
                url = frame.url or ""
                if "hcaptcha.com" not in url or "frame=challenge" not in url:
                    continue
                with suppress(Exception):
                    if await frame.locator("div.challenge-view").first.is_visible(timeout=500):
                        return True
                with suppress(Exception):
                    if await frame.locator("div.challenge-view").count() > 0:
                        return True
            await self.page.wait_for_timeout(250)
        return False

    async def _click_hcaptcha_checkbox(self) -> bool:
        """点击 hCaptcha checkbox，显式触发 challenge/getcaptcha。"""
        checkbox_selectors = [
            "#checkbox",
            "div#checkbox",
            "[role='checkbox']",
            ".checkbox",
        ]

        for frame in self.page.frames:
            url = frame.url or ""
            if "hcaptcha.com" not in url or "frame=checkbox" not in url:
                continue
            for selector in checkbox_selectors:
                with suppress(Exception):
                    checkbox = frame.locator(selector).first
                    if not await checkbox.is_visible(timeout=1000):
                        continue
                    await checkbox.click(force=True, timeout=5000)
                    logger.info("✅ 已点击 hCaptcha checkbox，等待 challenge")
                    return True
        return False

    async def _prepare_hcaptcha_challenge(self, agent: AgentV, timeout_ms: int = 20000) -> None:
        """
        登录页不会总是自动打开 challenge。

        先点击 checkbox 触发 getcaptcha，再交给 AgentV 解题；不要在 challenge
        不可见时直接 refresh_challenge，否则会点击隐藏刷新按钮并报
        "Element is not visible or does not exist"。
        """
        deadline = time.monotonic() + timeout_ms / 1000
        checkbox_clicked = False

        while time.monotonic() < deadline:
            if not agent._captcha_payload_queue.empty():
                logger.info("✅ 已捕获 hCaptcha payload")
                return
            if await self._has_visible_hcaptcha_challenge(timeout_ms=500):
                logger.info("✅ 已检测到可见 hCaptcha challenge")
                return
            if not checkbox_clicked:
                checkbox_clicked = await self._click_hcaptcha_checkbox()
            await self.page.wait_for_timeout(1000)

        logger.warning("⚠️ 等待 hCaptcha challenge/payload 超时，继续交给 AgentV 兜底处理")

    async def _dismiss_account_picker(self, timeout_ms: int = 15000) -> bool:
        """若登录页停在 "Welcome back" 记住账号选择页，切回常规邮箱表单。

        选择页上只有已记住账号卡片、#use-different-account 和
        #manage-accounts，没有 #email。点 "Use another account" 后 Epic
        会渲染标准的邮箱表单，后续流程保持不变。返回是否处理过选择页。
        """
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            with suppress(Exception):
                if await self.page.locator("#email").first.is_visible(timeout=500):
                    return False
            picker = self.page.locator("#use-different-account").first
            with suppress(Exception):
                if await picker.is_visible(timeout=500):
                    logger.info("检测到 Epic 记住账号选择页，切换到邮箱登录表单")
                    await picker.click(timeout=5000)
                    with suppress(Exception):
                        await self.page.locator("#email").first.wait_for(
                            state="visible", timeout=10000
                        )
                    return True
            await self.page.wait_for_timeout(500)
        return False

    async def _email_not_found(self) -> bool:
        with suppress(Exception):
            if await self.page.locator("#email-not-found-trouble-signing-in").first.is_visible(timeout=300):
                return True
        with suppress(Exception):
            err = self.page.locator("#email-error").first
            if await err.is_visible(timeout=300):
                return "no account found" in ((await err.text_content(timeout=500)) or "").lower()
        return False

    async def _wait_for_email_step_gate(self, timeout_ms: int = 45000) -> bool:
        """等待邮箱步骤的 hCaptcha 门禁放行，直到密码步骤可交互。

        Epic 会在邮箱步骤下发 email_exists_prod 挑战：talon 覆盖层以
        z-index 100000 铺满整页，#continue 停在 disabled+loading 态，
        密码步骤永不渲染，于是 #sign-in 在 DOM 里根本不存在。

        原实现在 click("#sign-in") 之后才创建 AgentV，挑战出现在解题器诞生
        之前 —— 死等 30s 超时。这里在邮箱步骤就先把门禁处理掉：invisible
        模式多数会静默放行，只有真下发可见挑战时才需要解题器。
        """
        deadline = time.monotonic() + timeout_ms / 1000
        agent: AgentV | None = None
        solve_attempts = 0

        while time.monotonic() < deadline:
            # Epic 判定邮箱不存在时会在邮箱步骤直接报 "No account found"，门禁永远不会放行。
            if await self._email_not_found():
                return False
            # 判据必须是 #sign-in 是否出现，不能用 #password 是否可见 ——
            # Epic 的 SPA 把密码框预渲染进 DOM，门禁未放行时它同样可见，
            # 拿它当判据会立刻假阳性通过，然后死在 click("#sign-in") 上。
            with suppress(Exception):
                if await self.page.locator("#sign-in").first.is_visible(timeout=500):
                    return True

            overlay_visible = False
            with suppress(Exception):
                overlay = self.page.locator("[id^='talon_container_']").first
                if await overlay.count() > 0:
                    style = (await overlay.get_attribute("style")) or ""
                    overlay_visible = "visibility: visible" in style

            if overlay_visible and solve_attempts < 2:
                if agent is None:
                    logger.warning("⚠️ 邮箱步骤出现 hCaptcha 门禁，提前启动解题器")
                    agent = AgentV(page=self.page, agent_config=settings)
                solve_attempts += 1
                # 先点 checkbox 触发 getcaptcha，再交给解题器；invisible 模式
                # 下多数会静默放行，此时 solve 会很快返回而不会真的解题。
                with suppress(Exception):
                    await self._prepare_hcaptcha_challenge(agent, timeout_ms=8000)
                # Epic may advance before the provider sees a response (including
                # manual verification). Stop stale work before typing a password.
                solve = asyncio.create_task(HCaptchaChallengerSolver(agent).solve())
                sign_in = asyncio.create_task(
                    self.page.locator("#sign-in").first.wait_for(state="visible", timeout=0)
                )
                try:
                    done, _ = await asyncio.wait(
                        (solve, sign_in), return_when=asyncio.FIRST_COMPLETED
                    )
                    if sign_in in done:
                        await sign_in
                        return True
                    result = await solve
                finally:
                    for task in (solve, sign_in):
                        task.cancel()
                    await asyncio.gather(solve, sign_in, return_exceptions=True)
                if result.ok:
                    logger.success("✅ 邮箱步骤验证码已通过")
                    # 解题常耗掉大半时限；通过后若总时限恰好用尽，会把已放行的
                    # 门禁误判为未放行（线上 13:18:04 通过、13:18:05 即判失败）。
                    deadline = max(deadline, time.monotonic() + 20)
                else:
                    logger.warning(
                        f"邮箱步骤验证码未通过[{solve_attempts}/2]: "
                        f"{result.signal or result.message}"
                    )

            await self.page.wait_for_timeout(1000)

        # A final attempt can exhaust the deadline as the SPA finishes rendering.
        return await self.page.locator("#sign-in").first.is_visible()

    async def _is_animal_pattern_drag_challenge(self) -> bool:
        needle = "put the animal icons into the correct spots to complete the pattern"
        for frame in self.page.frames:
            url = frame.url or ""
            if "hcaptcha.com" not in url or "frame=challenge" not in url:
                continue
            with suppress(Exception):
                content = (await frame.content()).lower()
                if needle in content:
                    return True
        return False

    async def _resubmit_login_if_password_page(self, reason: str) -> bool:
        """
        hCaptcha 处理结束后，Epic 有时会回到密码页但不会自动提交。

        这种状态下继续判定验证码失败是错误的：页面已经脱离 challenge，
        正确动作是补一次登录提交，然后继续等待 Epic 登录回调。
        """
        try:
            if await self._has_visible_hcaptcha_challenge(timeout_ms=500):
                logger.debug("Skip password-page resubmit because hCaptcha challenge is still visible")
                return False

            password_input = self.page.locator("#password").first
            sign_in_button = self.page.locator("#sign-in").first

            if not await password_input.is_visible(timeout=1500):
                return False
            if not await sign_in_button.is_visible(timeout=1500):
                return False

            with suppress(Exception):
                await self.page.evaluate(
                    """
                    () => {
                      const button = document.querySelector('#sign-in');
                      if (button) {
                        button.disabled = false;
                        button.removeAttribute('disabled');
                        button.removeAttribute('aria-disabled');
                        button.tabIndex = 0;
                      }
                      const talonOverlay = document.querySelector('#talon_container_login_prod');
                      if (talonOverlay) {
                        talonOverlay.style.display = 'none';
                        talonOverlay.style.visibility = 'hidden';
                      }
                    }
                    """
                )

            with suppress(Exception):
                current_password = await password_input.input_value(timeout=1000)
                if not current_password:
                    await password_input.fill(settings.EPIC_PASSWORD.get_secret_value(), timeout=5000)

            with suppress(Exception):
                await sign_in_button.scroll_into_view_if_needed(timeout=1000)

            try:
                await sign_in_button.click(timeout=5000)
            except Exception:
                await self.page.click("#sign-in", timeout=5000)

            logger.warning(f"Captcha flow returned to password page; resubmitted sign-in ({reason})")
            return True
        except Exception as err:
            logger.debug(f"Password-page resubmit check skipped: {err}")
            return False

    async def _detect_hcaptcha_sitekey(self) -> tuple[str, str]:
        """从当前 hCaptcha frame 的 URL hash 提取 (sitekey, challenge_container)。

        Epic 按步骤下发不同 sitekey，实测三种并存：login_prod 91e4137f… /
        email_exists_prod 5928de2d… / account_management_prod 4d1171af…，
        而 .env 的 CAPTCHA_PROVIDER_SITE_KEY 只能写死一个。sitekey 与 pageurl
        不匹配时打码服务商会判错或返回无效 token，所以必须按当前挑战动态取。

        实测 frame=checkbox-invisible 的 URL 不带 sitekey，只有 frame=challenge
        带，故优先匹配 challenge。取不到时返回空串，由调用方回落配置值。
        """
        for wanted in ("frame=challenge", "frame=checkbox"):
            for frame in self.page.frames:
                url = frame.url or ""
                if "hcaptcha.com" not in url or wanted not in url:
                    continue
                params = urllib.parse.parse_qs(url.split("#", 1)[-1])
                sitekey = (params.get("sitekey") or [""])[0].strip()
                if sitekey:
                    container = (params.get("challenge-container") or [""])[0].strip()
                    return sitekey, container
        return "", ""

    async def _solve_with_provider(self) -> bool:
        provider = (settings.CAPTCHA_PROVIDER or "none").lower()
        if provider in {"", "none", "disabled"}:
            return False
        if provider != "2captcha":
            logger.warning(f"Unsupported captcha provider: {provider}")
            return False

        api_key = settings.CAPTCHA_PROVIDER_API_KEY.get_secret_value()
        detected_key, detected_container = await self._detect_hcaptcha_sitekey()
        site_key = detected_key or settings.CAPTCHA_PROVIDER_SITE_KEY
        if detected_key and detected_key != settings.CAPTCHA_PROVIDER_SITE_KEY:
            logger.info(
                f"打码 sitekey 动态提取: {site_key} "
                f"container={detected_container or '-'}"
                f"（配置值 {settings.CAPTCHA_PROVIDER_SITE_KEY} 与当前步骤不匹配）"
            )
        solver = TwoCaptchaTokenSolver(
            api_key=api_key,
            site_key=site_key,
            page_url=self.page.url or "https://www.epicgames.com/id/login",
            timeout_seconds=settings.CAPTCHA_PROVIDER_TIMEOUT,
            poll_interval_seconds=settings.CAPTCHA_PROVIDER_POLL_INTERVAL,
        )
        result = await solver.solve()
        if not result.ok or not result.token:
            logger.warning(f"Captcha provider failed: {result.provider} {result.status} {result.message}")
            return False

        await inject_hcaptcha_token(self.page, result.token)
        logger.success(f"Captcha provider returned token: {result.provider}")
        return True

    async def _on_response_anything(self, r: Response):
        if r.request.method != "POST" or "talon" in r.url:
            return

        with suppress(Exception):
            result = await r.json()

            # 记录所有 POST 响应的 URL，便于调试
            logger.debug(f"📡 API 响应: {r.url} | 状态码: {r.status}")

            if "/id/api/login" in r.url:
                # 记录完整的登录 API 响应
                logger.debug(f"🔍 登录 API 完整响应: {json.dumps(result, ensure_ascii=False, indent=2)}")
                if result.get("errorCode"):
                    # 记录错误码并通知登录失败
                    self._login_error_code = result.get("errorCode")
                    error_msg = result.get("errorMessage", "未知错误")
                    # 记录完整的错误信息
                    logger.error(f"❌ 登录失败: errorCode={self._login_error_code}, message={error_msg}")
                    logger.error(f"❌ 完整错误响应: {json.dumps(result, ensure_ascii=False)}")
                    # 放入失败信号，中断等待
                    self._is_login_success_signal.put_nowait({"error": True, "code": self._login_error_code, "full_response": result})
                else:
                    # 登录成功，记录 accountId
                    if result.get("accountId"):
                        logger.success(f"✅ 登录 API 返回成功: accountId={result.get('accountId')}")
                        # 登录 API 本身就是最权威的成功信号，必须入队。
                        # 此前只有 /id/api/analytics 才入队，而那是第三方分析打点：
                        # 打点不带 accountId 或被拦时，成功的登录也永远等不到信号，
                        # 只能靠超时后的页面兜底判定 —— 线上 verify 因此长期误报失败。
                        self._is_login_success_signal.put_nowait(result)
            elif "/id/api/analytics" in r.url and result.get("accountId"):
                self._is_login_success_signal.put_nowait(result)
            elif "/account/v2/refresh-csrf" in r.url and result.get("success", False) is True:
                self._is_refresh_csrf_signal.put_nowait(result)

    def _map_login_error(self, error_code: str) -> ErrorType:
        if "invalid_account_credentials" in error_code:
            return ErrorType.INVALID_CREDENTIALS
        if "account_locked" in error_code:
            return ErrorType.ACCOUNT_LOCKED
        if "csrf_token_invalid" in error_code:
            return ErrorType.COOKIE_INVALID
        if "two_factor_authentication.required" in error_code or "two_factor" in error_code:
            return ErrorType.TWO_FACTOR_REQUIRED
        # Epic 收到了 token 但判定无效（"Incorrect response. Please refresh the page."）。
        # 与账号本身无关，重试即可能通过，因此单独归类而不是落进 unknown ——
        # unknown 不在任何重试策略里，会让这类可自愈的失败直接终止。
        if "captcha_invalid" in error_code:
            return ErrorType.CAPTCHA_INVALID
        # 兜底之前把原始 errorCode 打出来。此前所有未覆盖的 Epic 错误码都被
        # 静默归为 unknown，线上 unknown 曾是真实失败中占比最大的一类，
        # 但日志里看不出它们究竟是什么 —— 记下来才能持续补全上面的分支。
        logger.warning(f"Unmapped Epic login errorCode: {error_code}")
        return ErrorType.UNKNOWN

    async def _handle_right_account_validation(self):
        """
        以下验证仅会在登录成功后出现
        Returns:

        """
        try:
            await self.page.goto(
                "https://www.epicgames.com/account/personal",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            with suppress(Exception):
                await self.page.wait_for_load_state("networkidle", timeout=10000)
        except Exception as exc:
            current_url = self.page.url or ""
            if "epicgames.com/account/personal" in current_url:
                logger.warning(f"Account validation navigation timed out but account page is visible: {exc}")
            else:
                raise

        btn_ids = ["#link-success", "#login-reminder-prompt-setup-tfa-skip", "#yes"]

        # == 账号长期不登录需要做的额外验证 == #

        while self._is_refresh_csrf_signal.empty() and btn_ids:
            await self.page.wait_for_timeout(500)
            action_chains = btn_ids.copy()
            for action in action_chains:
                with suppress(Exception):
                    reminder_btn = self.page.locator(action)
                    await expect(reminder_btn).to_be_visible(timeout=1000)
                    await reminder_btn.click(timeout=1000)
                    btn_ids.remove(action)

    async def _www_session_valid(self) -> bool:
        """访问 www 账户页，未被重定向到 /id/login 才算账户会话有效。

        导航失败等无法判断的情况按有效处理，保持原有行为，避免误触发登录。
        """
        try:
            await self.page.goto(
                "https://www.epicgames.com/account/personal?lang=en-US",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            with suppress(Exception):
                await self.page.wait_for_url("**/account/personal**", timeout=8000)
        except Exception as exc:
            logger.warning(f"www 账户会话校验导航失败，按有效处理: {exc}")
            return True
        current_url = self.page.url or ""
        if "/id/login" in current_url or "/id/" in current_url.split("?")[0]:
            return False
        return True

    async def _confirm_login_state_from_page(self, reason: str) -> bool:
        """
        Epic can finish navigation after hCaptcha without emitting the login API
        response that this flow is waiting for. In that case the account page
        itself is the strongest success signal.
        """
        with suppress(Exception):
            await self.page.wait_for_load_state("networkidle", timeout=10000)

        current_url = self.page.url or ""
        if "epicgames.com/account/personal" in current_url:
            logger.success(f"Epic account page reached after {reason}; treating login as successful")
            with suppress(Exception):
                await _await_with_cleanup(self._handle_right_account_validation(), timeout=60)
            return True

        with suppress(Exception):
            status = await self.page.locator("//egs-navigation").get_attribute("isloggedin", timeout=3000)
            if str(status).lower() == "true":
                logger.success(f"Epic navigation reports logged-in after {reason}")
                return True

        return False

    async def _login(self) -> tuple[bool, ErrorType] | None:
        """
        执行登录流程

        Returns:
            tuple[bool, ErrorType]: (是否成功, 错误类型)
            - (True, ErrorType.SUCCESS): 登录成功
            - (False, ErrorType.INVALID_CREDENTIALS): 账号或密码错误
            - (False, ErrorType.ACCOUNT_LOCKED): 账号被锁定
            - (False, ErrorType.CAPTCHA_FAILED): 验证码识别失败
            - (False, ErrorType.CAPTCHA_MANUAL_REQUIRED): 验证码需要人工处理
            - (False, ErrorType.LOGIN_TIMEOUT): 登录超时
            - None: 异常情况
        """
        # 重置错误码
        self._login_error_code = None

        # 登录 API 通常会在 15 秒内直接返回。仅在首轮等待未成功时
        # 初始化验证码 Agent，避免无验证码账号仍启动昂贵的 HSW 处理。
        agent: AgentV | None = None
        captcha_task: asyncio.Task | None = None
        result_task: asyncio.Task | None = None

        # {{< SIGN IN PAGE >}}
        logger.debug("Login with Email")

        # 用于记录验证码处理是否成功
        captcha_success = False

        try:
            point_url = "https://www.epicgames.com/account/personal?lang=en-US&productName=egs&sessionInvalidated=true"
            try:
                await self.page.goto(point_url, wait_until="domcontentloaded", timeout=45000)
            except Exception as nav_err:
                # Firefox 在页面自行重定向（登录页、EULA 修正页等）时会中止原导航并抛
                # NS_BINDING_ABORTED；这是正常跳转而非失败，等新页面加载后继续判断。
                if "NS_BINDING_ABORTED" not in str(nav_err):
                    raise
                logger.warning(f"账户页导航被重定向中止，按当前页面继续: {(self.page.url or '')[:120]}")
                with suppress(Exception):
                    await self.page.wait_for_load_state("domcontentloaded", timeout=15000)
            if await self._confirm_login_state_from_page("explicit login navigation"):
                return (True, ErrorType.SUCCESS)

            # 0.5 Epic 记住过账号时会先展示 "Welcome back" 账号选择页，
            #     页面上没有 #email，直接填邮箱会死等 30s 后被判 login_page_timeout。
            await self._dismiss_account_picker()

            # 1. 使用电子邮件地址登录
            email_input = self.page.locator("#email")
            await email_input.clear()
            await email_input.type(settings.EPIC_EMAIL)

            # 2. 点击继续按钮
            await self.page.click("#continue")

            # 2.5 邮箱步骤可能被 hCaptcha 门禁挡住（talon 覆盖层 + #continue
            # 停在 loading），此时密码步骤根本不会渲染。必须先等门禁放行，
            # 否则后续 #password / #sign-in 会死等 30s 默认超时。
            if not await self._wait_for_email_step_gate():
                if await self._email_not_found():
                    # 账号侧问题（邮箱已注销/变更），重试无意义；归入不可重试的凭据错误。
                    logger.error("Epic 提示该邮箱没有账号 (No account found)")
                    await self._save_login_debug("email_not_found")
                    return (False, ErrorType.EMAIL_NOT_FOUND)
                logger.error("邮箱步骤的 hCaptcha 门禁未放行，密码步骤未出现")
                await self._save_login_debug("email_step_gate_blocked")
                return (False, ErrorType.LOGIN_PAGE_TIMEOUT)

            # 3. 输入密码
            password_input = self.page.locator("#password")
            await password_input.clear()
            await password_input.type(settings.EPIC_PASSWORD.get_secret_value())

            # 4. 点击登录按钮
            await self.page.click("#sign-in")

            # 先注册 hCaptcha 响应监听器，避免 getcaptcha payload 在首轮等待期间丢失。
            agent = AgentV(page=self.page, agent_config=settings)

            # 并行启动：验证码处理 + 登录结果等待
            # 关键改进：使用 wait_for 快速检测密码错误
            async def wait_for_login_result():
                """等待登录结果（成功或失败）"""
                return await self._is_login_success_signal.get()

            async def handle_captcha():
                """Solve captcha through a provider wrapper.

                The login flow consumes solver status only. This prevents the
                Epic login code from hard-looping inside one high-risk captcha
                session and makes manual/provider fallback explicit.
                """
                nonlocal captcha_success
                try:
                    assert agent is not None
                    await self._prepare_hcaptcha_challenge(agent)

                    original_response_timeout = float(settings.RESPONSE_TIMEOUT)
                    original_execution_timeout = float(settings.EXECUTION_TIMEOUT)
                    if await self._is_animal_pattern_drag_challenge():
                        settings.RESPONSE_TIMEOUT = min(max(original_response_timeout, 90.0), 120.0)
                        settings.EXECUTION_TIMEOUT = min(max(original_execution_timeout, 150.0), 180.0)
                        logger.warning(
                            f"Detected hCaptcha animal drag pattern; extending timeouts "
                            f"response={settings.RESPONSE_TIMEOUT}s execution={settings.EXECUTION_TIMEOUT}s"
                        )

                    solver = HCaptchaChallengerSolver(agent)
                    try:
                        result = await solver.solve()
                    finally:
                        settings.RESPONSE_TIMEOUT = original_response_timeout
                        settings.EXECUTION_TIMEOUT = original_execution_timeout

                    if result.ok:
                        captcha_success = True
                        logger.success("Captcha solver succeeded")
                        return result

                    if captcha_last_call_provider_timeout():
                        return type(
                            "CaptchaProviderTimeoutResult",
                            (),
                            {
                                "ok": False,
                                "status": CaptchaSolveStatus.FAILED,
                                "signal": "provider_timeout",
                                "message": "provider_timeout",
                            },
                        )()

                    provider_ok = await self._solve_with_provider()
                    if provider_ok:
                        captcha_success = True
                        return type("CaptchaProviderResult", (), {"ok": True, "status": CaptchaSolveStatus.SUCCESS, "signal": "provider", "message": ""})()

                    if result.status in {CaptchaSolveStatus.RETRY, CaptchaSolveStatus.TIMEOUT}:
                        logger.warning(f"Captcha requires retry or manual fallback: {result.signal or result.message}")
                        await self._save_login_debug("captcha_manual_required")
                        return result
                    else:
                        logger.warning(f"Captcha solver failed: {result.signal or result.message}")
                        await self._save_login_debug("captcha_failed")
                        return result
                except Exception as e:
                    logger.warning(f"Captcha solver exception: {e}")
                    await self._save_login_debug("captcha_exception")
                    return type("CaptchaExceptionResult", (), {"ok": False, "status": CaptchaSolveStatus.FAILED, "signal": None, "message": str(e)})()

            # 先只等待登录 API；大多数账号不需要启动验证码 Agent。
            result_task = asyncio.create_task(wait_for_login_result())

            # 第一阶段：15秒内快速检测密码错误
            try:
                done, pending = await asyncio.wait(
                    [result_task],
                    timeout=LOGIN_FAST_RESULT_TIMEOUT,
                    return_when=asyncio.FIRST_COMPLETED
                )

                if result_task in done:
                    result = result_task.result()
                    # 检查是否是登录失败信号
                    if result.get("error"):
                        error_code = result.get("code", "")
                        mapped_error = self._map_login_error(error_code)
                        if mapped_error == ErrorType.INVALID_CREDENTIALS:
                            logger.error("❌ 账号或密码错误")
                        elif mapped_error == ErrorType.ACCOUNT_LOCKED:
                            logger.error("❌ 账号已被锁定")
                        elif mapped_error == ErrorType.COOKIE_INVALID:
                            logger.error("❌ 登录 Cookie/CSRF 已失效，需要清理浏览器 profile 后重试")
                        else:
                            logger.error(f"❌ 登录失败: {error_code}")
                        return (False, mapped_error)

                    # 登录成功（无验证码或已通过）
                    if result.get("accountId"):
                        logger.success("✅ 登录成功")
                        await _await_with_cleanup(self._handle_right_account_validation(), timeout=60)
                        logger.success("✅ 账号验证成功")
                        return (True, ErrorType.SUCCESS)
            except asyncio.CancelledError:
                pass

            # Second phase: start captcha solver and wait for login or solver result.
            captcha_task = asyncio.create_task(handle_captcha())
            try:
                captcha_login_timeout = (
                    float(settings.EXECUTION_TIMEOUT)
                    + float(settings.RESPONSE_TIMEOUT)
                    + 60
                )
                logger.info(f"Waiting for login or captcha result, timeout: {captcha_login_timeout:.0f}s")
                done, _pending = await asyncio.wait(
                    [result_task, captcha_task],
                    timeout=captcha_login_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if not done:
                    logger.error("Captcha/login wait timed out")
                    await self._save_login_debug("captcha_timeout")
                    return (False, ErrorType.CAPTCHA_UNSOLVED)

                if result_task in done:
                    result = result_task.result()
                elif captcha_task in done:
                    captcha_result = captcha_task.result()
                    if not captcha_result or not captcha_result.ok:
                        captcha_message = str(getattr(captcha_result, "message", ""))
                        if "provider_timeout" in captcha_message:
                            return (False, ErrorType.PROVIDER_TIMEOUT)
                        resubmitted = await self._resubmit_login_if_password_page(
                            f"captcha_{getattr(captcha_result, 'status', 'unknown')}"
                        )
                        if resubmitted:
                            try:
                                result = await _await_with_cleanup(
                                    result_task,
                                    timeout=LOGIN_AFTER_RESUBMIT_TIMEOUT,
                                )
                            except asyncio.TimeoutError:
                                logger.error("Epic login response timed out after password-page resubmit")
                                await self._save_login_debug("login_timeout_after_resubmit")
                                return (False, ErrorType.CAPTCHA_UNSOLVED)
                        else:
                            # hCaptcha 的 invisible 模式在无风险时静默放行，不渲染挑战，
                            # solver 因等不到 challenge-view 而超时失败；但此时登录往往
                            # 已经成功。缺少这道确认会把成功的会话误报成人工验证。
                            if await self._confirm_login_state_from_page("captcha_failed_but_logged_in"):
                                return (True, ErrorType.SUCCESS)
                            logger.error("Captcha solver ended without success; manual verification is required")
                            return (False, ErrorType.CAPTCHA_MANUAL_REQUIRED)
                    else:
                        captcha_success = True
                        try:
                            result = await _await_with_cleanup(
                                result_task,
                                timeout=LOGIN_AFTER_CAPTCHA_TIMEOUT,
                            )
                        except asyncio.TimeoutError:
                            resubmitted = await self._resubmit_login_if_password_page("captcha_success_no_login_response")
                            if not resubmitted:
                                if await self._confirm_login_state_from_page("captcha_success_no_login_response"):
                                    return (True, ErrorType.SUCCESS)
                                logger.error("Captcha passed but Epic login response timed out")
                                await self._save_login_debug("login_timeout_after_captcha")
                                return (False, ErrorType.LOGIN_TIMEOUT)
                            try:
                                result = await _await_with_cleanup(
                                    result_task,
                                    timeout=LOGIN_AFTER_RESUBMIT_TIMEOUT,
                                )
                            except asyncio.TimeoutError:
                                if await self._confirm_login_state_from_page("captcha_success_resubmit"):
                                    return (True, ErrorType.SUCCESS)
                                logger.error("Epic login response timed out after captcha success resubmit")
                                await self._save_login_debug("login_timeout_after_captcha_resubmit")
                                return (False, ErrorType.LOGIN_TIMEOUT)
                else:
                    logger.error("Captcha/login wait ended without a usable task result")
                    await self._save_login_debug("captcha_login_wait_empty")
                    return (False, ErrorType.LOGIN_TIMEOUT)

                if result.get("error"):
                    error_code = result.get("code", "")
                    mapped_error = self._map_login_error(error_code)
                    if mapped_error == ErrorType.INVALID_CREDENTIALS:
                        logger.error("Invalid Epic credentials")
                    elif mapped_error == ErrorType.ACCOUNT_LOCKED:
                        logger.error("Epic account is locked")
                    elif mapped_error == ErrorType.COOKIE_INVALID:
                        logger.error("Epic login Cookie/CSRF is invalid; browser profile reset is required")
                    else:
                        logger.error(f"Epic login failed: {error_code}")
                    return (False, mapped_error)

                logger.success("Epic login succeeded")
                await _await_with_cleanup(self._handle_right_account_validation(), timeout=60)
                logger.success("Epic account validation succeeded")
                return (True, ErrorType.SUCCESS)

            except asyncio.TimeoutError:
                if not captcha_success:
                    logger.error("Captcha solve timed out")
                    await self._save_login_debug("captcha_timeout")
                    return (False, ErrorType.CAPTCHA_UNSOLVED)
                if await self._confirm_login_state_from_page("captcha_success_timeout"):
                    return (True, ErrorType.SUCCESS)
                logger.error("Epic login timed out")
                await self._save_login_debug("login_timeout")
                return (False, ErrorType.LOGIN_TIMEOUT)

        except asyncio.TimeoutError:
            logger.error("❌ 登录超时，请检查账号密码")
            return (False, ErrorType.LOGIN_TIMEOUT)
        except Exception as err:
            logger.warning(f"登录异常: {err}")
            # Playwright 的元素级操作默认 30s 超时。这类失败的共同含义是
            # 登录表单没能按预期变为可交互（多为邮箱步骤的 hCaptcha 门禁挡住了
            # #sign-in / #continue），与账号密码无关，重试即可能通过。
            # 此前它们全部落进 unknown，而 unknown 不在任何重试策略里 ——
            # 一类本可自愈的失败反而成了唯一不重试、且提示为"未知错误"的类型。
            message = str(err)
            if "Timeout" in message and (
                any(op in message for op in ("Page.click", "Locator.click", "Locator.clear", "Locator.type", "Locator.fill", "Page.goto"))
                or "exceeded" in message.lower()
            ):
                await self._save_login_debug("login_page_interaction_timeout")
                return (False, ErrorType.LOGIN_PAGE_TIMEOUT)
            return (False, ErrorType.UNKNOWN)
        finally:
            # 登录阶段的 AgentV 监听器不能泄漏到商品页，否则会继续处理
            # 隐藏的 hCaptcha 响应并阻塞后续点击。
            if captcha_task is not None:
                captcha_task.cancel()
                with suppress(asyncio.CancelledError):
                    await captcha_task
            if result_task is not None and not result_task.done():
                result_task.cancel()
                with suppress(asyncio.CancelledError):
                    await result_task
            if agent is not None:
                with suppress(Exception):
                    self.page.remove_listener("response", agent._task_handler)

    async def _handle_eula_correction(self) -> tuple[bool, ErrorType]:
        """
        处理 EULA 修正页面

        Epic Games 在某些情况下会将用户重定向到 EULA 修正页面：
        - 新注册账号首次登录
        - Epic 更新服务条款
        - 账号长期未登录
        - 账号在新设备/地区登录

        页面特征（基于实际 HTML）：
        - URL 包含 "correction/eula" 或 "corrective="
        - 接受按钮: <button id="accept" type="submit" aria-label="接受">接受</button>
        - 拒绝按钮: <button id="decline" type="button" aria-label="拒绝">拒绝</button>
        - 使用 Material UI 组件 (MuiButton-containedPrimary)

        Returns:
            tuple[bool, ErrorType]: (是否成功, 错误类型)
            - (True, SUCCESS): 成功接受 EULA
            - (False, EULA_FAILED): 处理失败，需要用户手动操作
            - (False, SUCCESS): 无需处理（不在 EULA 页面）
        """
        current_url = self.page.url

        # 检测是否在 EULA 修正页面
        if "correction/eula" not in current_url and "corrective=" not in current_url:
            return (False, ErrorType.SUCCESS)  # 无需处理

        logger.warning("⚠️ 检测到 EULA 修正页面，尝试自动接受协议...")
        logger.info(f"📋 当前 URL: {current_url}")

        try:
            # ============================================================
            # SPA 页面需要等待网络完全空闲
            # Material UI 对话框需要额外时间渲染和动画完成
            # ============================================================
            logger.debug("⏳ 等待 EULA 页面加载完成...")
            await self.page.wait_for_load_state("networkidle")

            # 等待 React/Material UI 渲染完成（对话框动画约 225ms）
            await self.page.wait_for_timeout(2000)

            # 等待对话框元素出现（确认页面已渲染）
            try:
                await self.page.wait_for_selector("#accept", timeout=10000)
                logger.debug("✅ EULA 接受按钮已渲染")
            except Exception as e:
                logger.warning(f"⚠️ 等待按钮超时: {e}")

            # ============================================================
            # EULA 接受按钮选择器（按优先级排序）
            # 基于实际 HTML 结构: <button id="accept" type="submit" aria-label="接受">
            # ============================================================
            accept_selectors = [
                # === 最精确：通过 ID 选择（最稳定）===
                "#accept",
                "button#accept",

                # === 通过 aria-label 属性（多语言支持）===
                "//button[@aria-label='接受']",
                "//button[@aria-label='Accept']",

                # === 通过 type=submit（次优）===
                "//button[@type='submit']",

                # === 通过文本匹配（多语言）===
                "//button[normalize-space(text())='接受']",
                "//button[normalize-space(text())='Accept']",

                # === 通过 Material UI class（备用）===
                "//button[contains(@class, 'MuiButton-containedPrimary')]",
            ]

            # 尝试点击接受按钮
            for i, selector in enumerate(accept_selectors, 1):
                try:
                    logger.debug(f"🔍 尝试 EULA 选择器 [{i}/{len(accept_selectors)}]: {selector}")

                    btn = self.page.locator(selector).first

                    # 检查按钮是否存在且可见
                    if not await btn.is_visible(timeout=3000):
                        logger.debug(f"按钮不可见: {selector}")
                        continue

                    btn_text = await btn.text_content()
                    logger.info(f"📋 找到 EULA 接受按钮: '{btn_text}' | 选择器: {selector}")

                    # ============================================================
                    # 🔥 关键修复：使用多种点击方式确保成功
                    # 某些情况下 Playwright 的普通点击会被拦截
                    # ============================================================

                    # 方式1：滚动到按钮位置，确保可见
                    await btn.scroll_into_view_if_needed()
                    await self.page.wait_for_timeout(500)

                    # 方式2：使用 force=True 绕过可操作性检查
                    try:
                        await btn.click(force=True, timeout=5000)
                        logger.info("👆 已点击接受按钮 (force=True)")
                    except Exception as click_err:
                        logger.warning(f"普通点击失败，尝试 JS 点击: {click_err}")
                        # 方式3：使用 JavaScript 直接点击
                        await btn.evaluate("el => el.click()")
                        logger.info("👆 已点击接受按钮 (JS evaluate)")

                    # 等待页面跳转（增加超时时间到 30 秒）
                    logger.info("⏳ 等待页面跳转...")
                    await self.page.wait_for_load_state("networkidle", timeout=30000)

                    # 额外等待，确保重定向完成
                    await self.page.wait_for_timeout(2000)

                    # 验证是否成功跳转
                    new_url = self.page.url
                    logger.debug(f"📋 点击后 URL: {new_url}")

                    if "correction/eula" not in new_url and "corrective=" not in new_url:
                        logger.success("✅ EULA 协议已接受，页面已跳转")
                        return (True, ErrorType.SUCCESS)
                    else:
                        logger.warning("⚠️ 点击后仍在 EULA 页面，尝试下一个选择器")

                except Exception as e:
                    logger.debug(f"EULA 选择器 '{selector}' 失败: {e}")
                    continue

            # ============================================================
            # 所有选择器都失败，记录详细的页面信息便于调试
            # ============================================================
            logger.error("❌ 未能找到 EULA 接受按钮")
            try:
                # 截图保存，便于分析
                screenshot_path = f"/tmp/eula_error_{int(time.time())}.png"
                await self.page.screenshot(path=screenshot_path)
                logger.info(f"📸 EULA 页面截图已保存: {screenshot_path}")

                # 打印页面 HTML，便于调试
                page_content = await self.page.content()
                logger.debug(f"📄 EULA 页面 HTML (前 2000 字符):\n{page_content[:2000]}")
            except Exception as e:
                logger.warning(f"保存调试信息失败: {e}")

            return (False, ErrorType.EULA_FAILED)

        except Exception as e:
            logger.error(f"❌ 处理 EULA 页面异常: {e}")
            return (False, ErrorType.EULA_FAILED)

    async def invoke(self) -> ErrorType:
        """
        执行 Epic 登录认证流程

        流程：
        1. 访问 Epic 免费游戏页面
        2. 检测并处理 EULA 修正页面
        3. 检查登录状态
        4. 如果未登录，执行登录流程
        5. 处理登录后的验证

        Returns:
            ErrorType: 错误类型
            - SUCCESS: 登录成功或已登录
            - 其他错误类型: 对应的失败原因
        """
        self.page.on("response", self._on_response_anything)

        for attempt in range(3):
            logger.info(f"🔄 登录尝试 [{attempt + 1}/3]")

            try:
                await self.page.goto(URL_CLAIM, wait_until="domcontentloaded")
            except Exception as e:
                logger.warning(f"页面加载失败: {e}")
                if "timeout" in str(e).lower():
                    return ErrorType.NETWORK_TIMEOUT
                continue

            # ============================================================
            # 🔥 关键修复：等待页面稳定
            # Epic Games 页面是 SPA，JS 需要时间执行
            # domcontentloaded 触发时重定向可能还没完成
            # ============================================================
            await self.page.wait_for_timeout(3000)  # 等待 3 秒让 JS 执行完成

            # ============================================================
            # 🔥 EULA 修正页面检测与处理
            # 登录后可能被重定向到 EULA 页面，需要自动接受协议
            # ============================================================
            for eula_attempt in range(3):  # 最多处理 3 次 EULA（通常只需要 1 次）
                current_url = self.page.url
                logger.debug(f"📍 当前页面 URL: {current_url}")
                if "correction/eula" in current_url or "corrective=" in current_url:
                    logger.warning(f"⚠️ 检测到修正页面 (EULA 尝试 {eula_attempt + 1}/3): {current_url}")

                    success, error_type = await self._handle_eula_correction()

                    if success:
                        # EULA 处理成功后，重新导航到目标页面
                        await self.page.goto(URL_CLAIM, wait_until="domcontentloaded")
                        await self.page.wait_for_timeout(2000)  # 再次等待稳定
                    else:
                        logger.error(f"❌ EULA 处理失败: {error_type.value}")
                        return error_type  # 返回具体错误类型
                else:
                    break

            # 检查登录状态（增加超时处理）
            try:
                status = await self.page.locator("//egs-navigation").get_attribute("isloggedin", timeout=15000)
            except Exception as e:
                # 超时时检查是否在修正页面
                current_url = self.page.url
                logger.debug(f"📍 获取登录状态超时，当前 URL: {current_url}")
                if "correction" in current_url or "eula" in current_url:
                    logger.error("❌ 仍在修正页面，无法继续")
                    return ErrorType.EULA_FAILED
                if await self._confirm_login_state_from_page("navigation marker timeout"):
                    return ErrorType.SUCCESS
                try:
                    ready_state = await self.page.evaluate("document.readyState")
                except Exception:
                    ready_state = ""
                if ready_state not in {"interactive", "complete"}:
                    logger.error(f"❌ 获取登录状态超时: {e}")
                    if "timeout" in str(e).lower():
                        return ErrorType.NETWORK_TIMEOUT
                    return ErrorType.UNKNOWN
                logger.warning(
                    "Epic navigation marker unavailable on a loaded page; "
                    "falling back to explicit login"
                )
                status = None

            if status == "true":
                # 商店 isloggedin 只说明 store 侧 cookie 还在；www 账户会话可能已失效。
                # 2026-11-13 线上约 40 个账号如此：判“已登录”后点 Get 被跳到
                # id/login?purchaseIntentId=… 要求重新输入密码，结账界面永不出现。
                if await self._www_session_valid():
                    logger.success("✅ Epic Games 已登录")
                    return ErrorType.SUCCESS
                logger.warning("商店显示已登录但 www 账户会话已失效，执行完整登录")

            # 执行登录
            login_result = await self._login()
            if login_result:
                success, error_type = login_result
                if success:
                    return ErrorType.SUCCESS
                # 登录失败，返回具体错误类型
                return error_type

            # login_result 为 None 时继续下一次尝试
            logger.warning("⚠️ 登录结果为空，尝试下一次...")
            continue

        # 所有尝试都失败
        logger.error("❌ 所有登录尝试都失败")
        return ErrorType.UNKNOWN
