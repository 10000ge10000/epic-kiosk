# -*- coding: utf-8 -*-
# Time       : 2022/1/16 0:25
# Author     : QIN2DIM
# GitHub     : https://github.com/QIN2DIM
# Description: 游戏商城控制句柄

import asyncio
import json
import os
import re
import time
from contextlib import asynccontextmanager, suppress
from enum import Enum
from json import JSONDecodeError
from pathlib import Path
from typing import Any, List

import httpx
from hcaptcha_challenger.agent import AgentV
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger
from playwright.async_api import Page
from playwright.async_api import expect, TimeoutError, FrameLocator
from tenacity import retry, retry_if_exception_type, stop_after_attempt

from models import OrderItem, Order
from models import PromotionGame
from settings import settings, RUNTIME_DIR

URL_CLAIM = "https://store.epicgames.com/en-US/free-games"
URL_LOGIN = (
    f"https://www.epicgames.com/id/login?lang=en-US&noHostRedirect=true&redirectUrl={URL_CLAIM}"
)
URL_CART = "https://store.epicgames.com/en-US/cart"
URL_CART_SUCCESS = "https://store.epicgames.com/en-US/cart/success"
URL_ORDER_HISTORY = "https://www.epicgames.com/account/v2/payment/ajaxGetOrderHistory"

# 商品页主 CTA。Epic 约在 2026-10 去掉了 data-testid='purchase-cta-button'，
# 旧选择器全部落空后，领取流程一直退到"整页文本含 Owned/In Library"的兜底，
# 而 body 文本里内嵌的 i18n JSON 恒含 "In Library"，于是每个账号都被误判已拥有。
# 这里保留旧 testid 兼容，并按主按钮的精确文本定位（不含 DLC 的 "Add to Cart"）。
# 2026-11 实测结构：<button class="... _sidebarBuyButton_96vuv_33"><span>Get</span></button>。
# 文本在内层 span，button:text-is() 匹配不到，必须用 :has(span:text-is())。
def _is_checkout_frame_url(url: str | None) -> bool:
    """识别结账 iframe。2026-11 起 Epic 免费结账改为
    store.epicgames.com/checkout?purchaseToken=...#/free-checkout，按钮为 "Add to library"；
    旧版地址含 /purchase。两者都要认，否则点了 Get 后会一直等不到结账界面。"""
    lowered = (url or "").lower()
    if "hcaptcha.com" in lowered:
        return False
    return "/purchase" in lowered or "purchasetoken=" in lowered or "/checkout?" in lowered


SWITCH_ACCOUNT_CARD = "[id^='account-'][data-account-id]"


def _masked_email(email: str | None) -> str:
    """Epic 账号确认页的掩码格式：首字符 + *** + 末字符 + @完整域名。"""
    local, _, domain = (email or "").strip().lower().partition("@")
    if not local or not domain:
        return ""
    return f"{local[0]}***{local[-1]}@{domain}"


def _switch_account_card_matches(card_text: str | None, email: str | None) -> bool | None:
    """True/False 表示卡片掩码与本账号是否一致；卡片上读不到掩码时返回 None。"""
    found = re.search(r"\S\*{2,}\S*@[\w.-]+", card_text or "")
    expected = _masked_email(email)
    if not found or not expected:
        return None
    return found.group(0).lower() == expected


def _is_store_challenge_frame_url(url: str | None) -> bool:
    lowered = (url or "").lower()
    return "hcaptcha.com" in lowered and "frame=challenge" in lowered and "host=store.epicgames.com" in lowered


def _checkout_timeout_shape(page_url: str | None, frame_urls: list[str]) -> str:
    """结账等待超时时的页面形态，用于日志统计与确定性失败签名。"""
    url = (page_url or "").lower()
    if "/id/login/switch-account" in url:
        return "switch_account"
    if "/id/login" in url or "/id/" in url.split("?")[0]:
        return "id_login"
    if any(_is_store_challenge_frame_url(u) for u in frame_urls):
        return "store_hcaptcha"
    if "store.epicgames.com" in url:
        return "store_other"
    return "other"


class AccountConfirmationRequired(RuntimeError):
    """点 Get 后被带到 www 的 Confirm Your Account 页，确认后需回到商品页重新点击。"""


# 供 document.querySelector 使用的纯 CSS 版本（不含 Playwright 扩展语法）。
PRODUCT_CTA_CSS = "button[data-testid='purchase-cta-button'], button[class*='sidebarBuyButton']"
_CTA_TEXTS = ("Get", "In Library", "Owned", "Purchase", "Buy Now", "Pre-Purchase", "Unavailable", "Coming Soon")
PRODUCT_CTA_SELECTOR = (
    "button[data-testid='purchase-cta-button'], "
    "button[class*='sidebarBuyButton'], "
    + ", ".join(f"button:has(span:text-is('{text}'))" for text in _CTA_TEXTS)
    + " >> visible=true"
)


URL_PROMOTIONS = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
URL_PRODUCT_PAGE = "https://store.epicgames.com/en-US/p/"
URL_PRODUCT_BUNDLES = "https://store.epicgames.com/en-US/bundles/"


class GameCollectResult(Enum):
    """
    游戏收集结果枚举

    用于区分不同的执行结果，便于上层调用者判断是否成功
    """
    # 成功：所有游戏已在库中
    ALL_OWNED = "all_owned"

    # 成功：游戏领取成功
    SUCCESS = "success"

    # 失败：EULA 协议未接受
    EULA_FAILED = "eula_failed"

    # 失败：Cookie 无效
    COOKIE_INVALID = "cookie_invalid"

    # 失败：领取阶段验证码未通过或无法确认
    CAPTCHA_FAILED = "captcha_failed"

    PROVIDER_TIMEOUT = "provider_timeout"

    CAPTCHA_UNSOLVED = "captcha_unsolved"

    # 失败：验证码通过，但无法确认订单完成或商品入库
    CHECKOUT_FAILED = "checkout_failed"

    # 失败：未知错误
    UNKNOWN_ERROR = "unknown_error"

    # 失败：Playwright/Camoufox 驱动断连，可延迟重试
    DRIVER_CRASH = "driver_crash"

    # 失败：页面导航超时，避免在同一任务内立即重复打开浏览器
    PAGE_TIMEOUT = "page_timeout"

    # 失败：节点出口遭 Cloudflare 拦截 (5秒盾 / Turnstile)，需立即切换出口重试
    CLOUDFLARE_BLOCKED = "cloudflare_blocked"


class CloudflareBlockedException(RuntimeError):
    """当前节点出口 IP 被 Cloudflare 拦截 (5秒盾 / Turnstile)。"""
    pass


class PageNavigationTimeout(RuntimeError):
    """Page.goto 超时；由 worker 统一安排低频延迟重试。"""


class CheckoutInitializationPending(RuntimeError):
    """Epic 已接受 CTA，但购买 surface 长时间仍在初始化。"""


class OrderHistoryUnavailable(RuntimeError):
    def __init__(self, message: str, *, status: str = "invalid"):
        super().__init__(message)
        self.status = status


ORDER_HISTORY_FAILURE_COOLDOWN_SECONDS = max(
    0, int(os.getenv("ORDER_HISTORY_FAILURE_COOLDOWN_SECONDS", "60"))
)
EPIC_RUNTIME_METRICS: dict[str, int] = {
    "order_history_status_total": 0,
    "click_fallback_total": 0,
    "page_goto_timeout_total": 0,
    "checkout_surface_pending_total": 0,
}


def _metric_inc(name: str) -> None:
    EPIC_RUNTIME_METRICS[name] = EPIC_RUNTIME_METRICS.get(name, 0) + 1


class OrderHistoryState:
    """同一浏览器任务共享的订单历史状态，避免确认阶段反复导航/请求。"""

    def __init__(self):
        self.orders: List[OrderItem] = []
        self.status = "unknown"
        self.checks = 0
        self.last_failure_at = 0.0
        self._logged_status: str | None = None

    async def sync(self, page: Page, *, force: bool = False) -> None:
        if self.status in {"forbidden", "transient", "invalid"}:
            # 失败状态在本任务内只保留一次；不发起后台探测，避免订单历史 401/403
            # 触发重复页面导航。下一个真实任务会重新创建 state 并验证。
            if (
                ORDER_HISTORY_FAILURE_COOLDOWN_SECONDS > 0
                and time.monotonic() - self.last_failure_at
                < ORDER_HISTORY_FAILURE_COOLDOWN_SECONDS
            ):
                return
            return
        if self.status == "available" and not force:
            return
        # 允许一次初始检查和一次最终复核，超过后只使用缓存结果。
        if self.checks >= 2:
            return

        self.checks += 1
        try:
            self.orders = await _fetch_order_items(page)
            self.status = "available"
            _metric_inc("order_history_status_total")
            _metric_inc("order_history_status_total_available")
            return
        except OrderHistoryUnavailable as err:
            self.orders = []
            self.status = err.status
            _metric_inc("order_history_status_total")
            _metric_inc(f"order_history_status_total_{self.status}")
            self.last_failure_at = time.monotonic()
            if self._logged_status != self.status:
                logger.warning(
                    f"order_history_unavailable status={self.status} "
                    f"detail={str(err)[:120]}"
                )
                self._logged_status = self.status
        except Exception as err:
            self.orders = []
            self.status = "transient"
            _metric_inc("order_history_status_total")
            _metric_inc("order_history_status_total_transient")
            self.last_failure_at = time.monotonic()
            if self._logged_status != self.status:
                logger.warning(
                    f"order_history_unavailable status=transient "
                    f"type={type(err).__name__}"
                )
                self._logged_status = self.status


async def _await_with_cleanup(awaitable: Any, timeout: float):
    """超时后显式取消并回收底层 Future，避免未处理 Future 异常。"""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.wait_for(task, timeout=timeout)
    except BaseException:
        if not task.done():
            task.cancel()
        with suppress(BaseException):
            await task
        raise


async def _wait_for_cloudflare_challenge_clear(page: Page, timeout_s: float = 35.0) -> bool:
    """等待 Cloudflare "Just a moment" 托管挑战自行放行。

    机场出口的 ASN 信誉参差不齐，第一次访问 store.epicgames.com 时可能先返回
    403 挑战页。真实浏览器会在几秒到几十秒内完成 JS 校验并跳到目标页；
    以前这里直接按 domcontentloaded 往下走，会把仍在挑战页的页面误判成
    cookie 失效或页面结构异常。只在标题/挑战元素命中时等待，普通页面零开销。
    """
    deadline = time.monotonic() + max(0.0, timeout_s)
    await asyncio.sleep(0.5)
    while True:
        try:
            title = (await page.title()) or ""
        except Exception:
            title = ""
        challenge_tokens = (
            "Just a moment",
            "One more step",
            "Un instant",
            "Cierpliwości",
            "Un momento",
            "Vérifiez",
        )
        challenge = any(token in title for token in challenge_tokens)
        if not challenge:
            with suppress(Exception):
                challenge = await page.locator(
                    "[data-t='challengeTitle'], .cf-challenge, "
                    "input[name='cf-turnstile-response']"
                ).first.is_visible(timeout=200)
        if not challenge:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(1.0)


async def _goto_or_raise(
    page: Page,
    url: str,
    *,
    wait_until: str = "domcontentloaded",
    timeout: int = 30000,
):
    try:
        response = await page.goto(url, wait_until=wait_until, timeout=timeout)
    except TimeoutError as err:
        # 只保留 host，避免把可能带有会话参数的完整 URL 写入日志。
        host = re.split(r"/", url.removeprefix("https://").removeprefix("http://"), 1)[0]
        _metric_inc("page_goto_timeout_total")
        raise PageNavigationTimeout(
            f"Page.goto: Timeout {timeout}ms exceeded host={host}"
        ) from err
    if response is not None and response.status in (403, 503):
        wait_s = float(os.getenv("CLOUDFLARE_WAIT_SECONDS", "35"))
        if not await _wait_for_cloudflare_challenge_clear(page, wait_s):
            logger.warning(
                f"Cloudflare challenge did not clear within {wait_s:.0f}s status={response.status}"
            )
    return response


def _promotion_count(data: dict) -> int:
    namespaces: set[str] = set()
    with suppress(KeyError, TypeError):
        elements = data["data"]["Catalog"]["searchStore"]["elements"]
        for element in elements:
            with suppress(KeyError, IndexError, TypeError):
                offers = element["promotions"]["promotionalOffers"][0]["promotionalOffers"]
                if any(
                    offer["discountSetting"]["discountPercentage"] == 0
                    for offer in offers
                ):
                    namespace = element.get("namespace") or element.get("id")
                    if namespace:
                        namespaces.add(str(namespace))
    return len(namespaces)


def _fetch_promotions_data(expected_count: int = 0) -> dict:
    best_data: dict = {}
    best_count = -1
    for attempt in range(1, 4):
        try:
            response = httpx.get(
                URL_PROMOTIONS,
                params={"local": "zh-CN"},
                timeout=30,
            )
            response.raise_for_status()
            candidate = response.json()
        except (httpx.HTTPError, JSONDecodeError, ValueError) as exc:
            logger.warning(
                f"promotion_fetch_error attempt={attempt} type={type(exc).__name__}"
            )
            if attempt < 3:
                time.sleep(1)
            continue

        count = _promotion_count(candidate)
        if count > best_count:
            best_data = candidate
            best_count = count
        if count >= expected_count:
            break
        logger.warning(
            f"promotion_count_drop expected={expected_count} received={count} "
            f"attempt={attempt}"
        )
        if attempt < 3:
            time.sleep(1)
    return best_data


def _is_captcha_error(err: Exception | str) -> bool:
    message = str(err).lower()
    return any(
        keyword in message
        for keyword in (
            "captcha",
            "challenge",
            "hcaptcha",
            "getcaptcha",
            "payload to timeout",
            "valid challenge frame",
            "nonetype",
            "object has no attribute 'locator'",
            "wait for captcha response timeout",
        )
    )


def _is_driver_disconnect_error(err: Exception | str) -> bool:
    message = str(err).lower()
    return any(
        keyword in message
        for keyword in (
            "connection closed while reading from the driver",
            "browsercontext.close: connection closed",
            "cannot read properties of undefined",
            "target page, context or browser has been closed",
            "targetclosederror",
            "playwright/driver",
            "node.js v",
        )
    )


def _is_cloudflare_block(status: int, headers: dict) -> bool:
    content_type = (headers.get("content-type") or "").lower()
    return status == 403 and (
        (headers.get("cf-mitigated") or "").lower() == "challenge" or "text/html" in content_type
    )


class SimpleResponse:
    def __init__(self, status: int, headers: dict, url: str, body: bytes):
        self.status = status
        self.headers = headers
        self.url = url
        self._body = body

    async def json(self) -> Any:
        return json.loads(self._body.decode("utf-8"))


async def _fetch_order_history_via_tab(page: Page) -> Any:
    """用真实浏览器标签页导航取订单历史。

    context.request 走 Node HTTP 客户端，TLS 指纹不同于浏览器，
    2026-10 起被 Cloudflare 以 403 + cf-mitigated: challenge 全量拦截，
    订单历史因此永远不可用、归属判定只能退化到页面启发式。
    浏览器导航带着 cf_clearance 与真实指纹，可以正常拿到 JSON。
    """
    tab = await page.context.new_page()
    try:
        # 接口已迁到 accounts.epicgames.com（www 上同路径会 302 过去）；
        # goto 返回的是跟随跳转后的最终响应。未登录时最终落到登录页 HTML，
        # 由调用方按 unexpected_content_type 归为 invalid。
        response = await tab.goto(URL_ORDER_HISTORY, wait_until="domcontentloaded", timeout=30000)
        if response is not None and _is_cloudflare_block(response.status, response.headers):
            # 浏览器会自动完成挑战并重新请求，等那次真正的响应。
            response = await tab.wait_for_event(
                "response",
                predicate=lambda r: "/account/v2/payment/ajaxGetOrderHistory" in r.url
                and not (300 <= r.status < 400)
                and (r.headers.get("cf-mitigated") or "").lower() != "challenge",
                timeout=20000,
            )
        if response is None:
            raise OrderHistoryUnavailable("transient no_response", status="transient")
        status = response.status
        headers = response.headers
        body = b""
        if status < 300:
            body = await response.body()
        return SimpleResponse(status=status, headers=headers, url=response.url, body=body)
    finally:
        with suppress(Exception):
            await tab.close()


async def _fetch_order_items(page: Page) -> List[OrderItem]:
    """Read order history with the browser cookie jar without leaving checkout."""
    response = await page.context.request.get(
        URL_ORDER_HISTORY,
        headers={"Accept": "application/json"},
        timeout=15000,
    )
    if _is_cloudflare_block(response.status, response.headers):
        logger.info("order_history_cloudflare_challenge fallback=browser_tab")
        try:
            response = await _fetch_order_history_via_tab(page)
        except Exception as exc:
            raise OrderHistoryUnavailable(
                f"transient browser_tab_failed type={type(exc).__name__}", status="transient"
            ) from exc
    status = response.status
    content_type = response.headers.get("content-type", "").lower()
    final_url = response.url
    if 300 <= status < 400:
        raise OrderHistoryUnavailable(f"redirected status={status}", status="invalid")
    if status in {401, 403}:
        raise OrderHistoryUnavailable(
            f"order_history_forbidden status={status}", status="forbidden"
        )
    if status == 429 or status >= 500:
        raise OrderHistoryUnavailable(f"transient status={status}", status="transient")
    if status >= 400:
        raise OrderHistoryUnavailable(f"rejected status={status}", status="invalid")
    if "json" not in content_type:
        raise OrderHistoryUnavailable(
            f"unexpected_content_type status={status} url_host={final_url.split('/')[2]}",
            status="invalid",
        )
    try:
        data = await response.json()
    except Exception as exc:
        raise OrderHistoryUnavailable(
            f"invalid_json status={status}", status="invalid"
        ) from exc

    completed_orders: List[OrderItem] = []
    for raw_order in data.get("orders", []):
        order = Order(**raw_order)
        if order.orderType != "PURCHASE":
            continue
        for item in order.items:
            if item.namespace and len(item.namespace) == 32:
                completed_orders.append(item)
    return completed_orders


def get_promotions() -> List[PromotionGame]:
    """获取周免游戏数据"""
    def is_discount_game(prot: dict) -> bool | None:
        with suppress(KeyError, IndexError, TypeError):
            offers = prot["promotions"]["promotionalOffers"][0]["promotionalOffers"]
            for i, offer in enumerate(offers):
                if offer["discountSetting"]["discountPercentage"] == 0:
                    return True

    promotions: List[PromotionGame] = []
    cache_key = RUNTIME_DIR.joinpath("promotions.json")
    expected_count = 0
    with suppress(Exception):
        expected_count = _promotion_count(json.loads(cache_key.read_text(encoding="utf-8")))

    data = _fetch_promotions_data(expected_count)
    if not data:
        logger.error("获取促销信息失败: no valid response")
        return []

    with suppress(Exception):
        cache_key.parent.mkdir(parents=True, exist_ok=True)
        cache_key.write_text(json.dumps(data, indent=2, ensure_ascii=False))

    # Get store promotion data and <this week free> games
    for e in data["data"]["Catalog"]["searchStore"]["elements"]:
        if not is_discount_game(e):
            continue

        # -----------------------------------------------------------
        # 🟢 智能 URL 识别逻辑
        # -----------------------------------------------------------
        is_bundle = False
        if e.get("offerType") == "BUNDLE":
            is_bundle = True
        
        # 补充检测：分类和标题
        if not is_bundle:
            for cat in e.get("categories", []):
                if "bundle" in cat.get("path", "").lower():
                    is_bundle = True
                    break
        if not is_bundle and "Collection" in e.get("title", ""):
             is_bundle = True

        base_url = URL_PRODUCT_BUNDLES if is_bundle else URL_PRODUCT_PAGE

        try:
            if e.get('offerMappings'):
                slug = e['offerMappings'][0]['pageSlug']
                e["url"] = f"{base_url.rstrip('/')}/{slug}"
            elif e.get("productSlug"):
                e["url"] = f"{base_url.rstrip('/')}/{e['productSlug']}"
            else:
                 e["url"] = f"{base_url.rstrip('/')}/{e.get('urlSlug', 'unknown')}"
        except (KeyError, IndexError):
            logger.debug(f"Failed to get URL: {e}")
            continue

        logger.debug(f"发现周免游戏: {e['url']}")
        promotions.append(PromotionGame(**e))

    # Epic can expose multiple offers for the same namespace. One namespace
    # represents one library asset, so processing duplicates only repeats clicks.
    unique_promotions: dict[str, PromotionGame] = {}
    for promotion in promotions:
        unique_promotions.setdefault(promotion.namespace, promotion)
    return list(unique_promotions.values())


class EpicAgent:
    def __init__(self, page: Page):
        self.page = page
        self._order_history = OrderHistoryState()
        self.epic_games = EpicGames(self.page, order_history=self._order_history)
        self._promotions: List[PromotionGame] = []
        self._ctx_cookies_is_available: bool = False
        self._orders: List[OrderItem] = []
        self._namespaces: List[str] = []
        self._cookies = None

    async def _handle_eula_correction(self) -> bool:
        """
        处理 EULA 修正页面

        Epic Games 在某些情况下会将用户重定向到 EULA 修正页面：
        - 新注册账号首次登录
        - Epic 更新服务条款
        - 账号长期未登录
        - 账号在新设备/地区登录

        页面特点：
        - SPA 单页应用（React + Material UI），内容动态渲染
        - 只有"拒绝"和"接受"两个按钮，无复选框
        - 接受按钮特征：id="accept", type="submit"

        Returns:
            bool: True 表示成功处理 EULA，False 表示无需处理或处理失败
        """
        current_url = self.page.url

        # 检测是否在 EULA 修正页面
        if "correction/eula" not in current_url:
            return False

        logger.warning("⚠️ 检测到 EULA 修正页面，尝试自动接受协议...")

        try:
            # SPA 页面需要等待网络完全空闲
            await self.page.wait_for_load_state("networkidle")

            # 额外等待 React 渲染完成
            await self.page.wait_for_timeout(2000)

            # ============================================================
            # EULA 接受按钮选择器（按优先级排序）
            # 按钮特征: <button id="accept" type="submit">接受</button>
            # ============================================================
            accept_selectors = [
                # 最精确：通过 ID 选择（最稳定）
                "#accept",
                "button#accept",
                "//button[@id='accept']",

                # 通过 type=submit（次优）
                "//button[@type='submit']",

                # 通过文本匹配（多语言）
                "//button[normalize-space(text())='Accept']",
                "//button[normalize-space(text())='接受']",
                "//button[normalize-space(text())='Akzeptieren']",
                "//button[normalize-space(text())='Accepter']",
            ]

            # 尝试点击接受按钮
            for selector in accept_selectors:
                try:
                    btn = self.page.locator(selector).first
                    # 增加等待时间，因为 SPA 需要渲染
                    if await btn.is_visible(timeout=5000):
                        btn_text = await btn.text_content()
                        logger.info(f"📋 点击 EULA 接受按钮: '{btn_text}' | 选择器: {selector}")
                        await btn.click()

                        # 等待页面跳转：点击后 URL 往往要过一两秒才离开修正页，立即判断会误报失败
                        with suppress(Exception):
                            await self.page.wait_for_url(
                                lambda u: "correction/eula" not in u, timeout=15000
                            )
                        with suppress(Exception):
                            await self.page.wait_for_load_state("networkidle", timeout=15000)

                        # 验证是否成功跳转
                        new_url = self.page.url
                        if "correction/eula" not in new_url:
                            logger.success("✅ EULA 协议已接受，页面已跳转")
                            return True
                        else:
                            logger.warning("⚠️ 点击后仍在 EULA 页面，尝试下一个选择器")
                except Exception as e:
                    logger.debug(f"EULA 选择器 '{selector}' 失败: {e}")
                    continue

            logger.error("❌ 未能找到 EULA 接受按钮")
            return False

        except Exception as e:
            logger.error(f"❌ 处理 EULA 页面异常: {e}")
            return False

    async def _sync_order_history(self, force: bool = False):
        if self._orders and not force and self._order_history.status == "unknown":
            # 兼容调用方预加载的订单缓存，也避免无必要的网络请求。
            self._order_history.orders = list(self._orders)
            self._order_history.status = "available"
            self._order_history.checks = max(1, self._order_history.checks)
            return
        await self._order_history.sync(self.page, force=force)
        self._orders = list(self._order_history.orders)

    async def _check_orders(self, force: bool = False):
        await self._sync_order_history(force=force)
        self._namespaces = [order.namespace for order in self._orders]
        all_promotions = get_promotions()
        promotions = [p for p in all_promotions if p.namespace not in self._namespaces]
        raw_targets = os.getenv("EPIC_TARGET_GAMES_JSON", "").strip()
        if raw_targets:
            try:
                target_names = {
                    str(title).strip().casefold(): str(title).strip()
                    for title in json.loads(raw_targets)
                    if str(title).strip()
                }
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise RuntimeError("invalid target game list") from exc
            known = {
                p.title.strip().casefold(): p for p in all_promotions
                if p.title.strip().casefold() in target_names
            }
            selected = [
                p for p in promotions if p.title.strip().casefold() in target_names
            ]
            for normalized, promotion in known.items():
                if promotion.namespace in self._namespaces:
                    self.epic_games._emit_game_result(promotion.title, "owned")
            for normalized in sorted(set(target_names) - set(known)):
                title = target_names[normalized]
                logger.warning(f"Retry target is unavailable title={title}")
                self.epic_games._emit_game_result(title, "unconfirmed")
            promotions = selected
        self._promotions = promotions

    async def _accept_eula_if_redirected(self) -> None:
        # 新号首次进商店时，SSO 跳转会先落到商店 EULA 修正页（/id/login/correction/eula），
        # 不同意就停在这里，商店永远显示未登录；旧逻辑只在首次打开领取页时处理 EULA。
        url = self.page.url or ""
        if "correction/eula" not in url and "corrective=" not in url:
            return
        logger.warning("SSO 跳转落到商店 EULA 修正页，自动接受后回到领取页")
        if await self._handle_eula_correction():
            with suppress(Exception):
                await self.page.wait_for_url("**store.epicgames.com/**", timeout=20000)
            if "store.epicgames.com" not in (self.page.url or ""):
                with suppress(Exception):
                    await _goto_or_raise(self.page, URL_CLAIM, timeout=30000)
            with suppress(Exception):
                await self.page.wait_for_timeout(2000)

    async def _save_store_session_debug(self, reason: str) -> None:
        """商店登录态判定失败时保存现场：截图、URL、各域 Cookie 名（不含值）。"""
        if os.getenv("EPIC_DISABLE_DEBUG_ARTIFACTS") == "1":
            return
        debug_dir = RUNTIME_DIR.joinpath("login_debug")
        with suppress(Exception):
            debug_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{int(time.time())}_{reason}"
        with suppress(Exception):
            await self.page.screenshot(path=str(debug_dir.joinpath(f"{stamp}.png")), full_page=False)
        info: dict[str, Any] = {"url": self.page.url}
        with suppress(Exception):
            info["isloggedin"] = await self.page.locator("//egs-navigation").get_attribute("isloggedin", timeout=2000)
        with suppress(Exception):
            by_domain: dict[str, list[str]] = {}
            for c in await self.page.context.cookies():
                by_domain.setdefault(c.get("domain", ""), []).append(c.get("name", ""))
            info["cookie_names"] = {k: sorted(v) for k, v in by_domain.items()}
        with suppress(Exception):
            debug_dir.joinpath(f"{stamp}.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.warning(f"🧾 已保存商店登录态现场: {stamp} url={str(info.get('url'))[:120]}")

    async def _wait_store_login_state(self, polls: int = 4, interval_ms: int = 3000) -> str | None:
        """isloggedin 为 false 时再给商店 SSO 一段时间，中途刷新一次页面。"""
        status: str | None = "false"
        for attempt in range(polls):
            if attempt == polls // 2:
                # 新建 profile 只在 www.epicgames.com 登录过，商店侧会话不会自己
                # 建立；单纯刷新商店页无效（线上 m187/yiwa 两轮复现）。走带
                # redirectUrl 的登录入口，Epic 会在 www 已登录时直接跳回商店完成 SSO。
                logger.warning("商店仍显示未登录，经登录入口跳转商店以完成 SSO")
                with suppress(Exception):
                    await _goto_or_raise(self.page, URL_LOGIN, timeout=30000)
                with suppress(Exception):
                    await self.page.wait_for_url("**store.epicgames.com/**", timeout=20000)
                if "/id/login/switch-account" in (self.page.url or ""):
                    with suppress(Exception):
                        await EpicGames._confirm_switch_account(self.page)
                await self._accept_eula_if_redirected()
                logger.info(f"SSO 跳转后页面: {(self.page.url or '')[:160]}")
                await self._save_store_session_debug("store_sso_after_jump")
                if "store.epicgames.com" not in (self.page.url or ""):
                    logger.warning(f"SSO 跳转未回到商店，当前页面: {(self.page.url or '')[:120]}")
                    with suppress(Exception):
                        await _goto_or_raise(self.page, URL_CLAIM, timeout=30000)
            await self.page.wait_for_timeout(interval_ms)
            await self._accept_eula_if_redirected()
            with suppress(Exception):
                status = await self.page.locator("//egs-navigation").get_attribute(
                    "isloggedin", timeout=5000
                )
            if status != "false":
                logger.info(f"商店登录状态已同步: isloggedin={status} (第 {attempt + 1} 次检查)")
                return status
        return status

    async def _should_ignore_task(self) -> tuple[bool, GameCollectResult]:
        """
        检查是否应该忽略任务

        Returns:
            tuple[bool, GameCollectResult]:
                - (True, ALL_OWNED): 所有游戏已在库中，无需领取
                - (False, SUCCESS): 有游戏需要领取
                - (False, EULA_FAILED): EULA 处理失败
                - (False, COOKIE_INVALID): Cookie 无效
                - (False, UNKNOWN_ERROR): 未知错误
        """
        self._ctx_cookies_is_available = False
        await _goto_or_raise(self.page, URL_CLAIM, timeout=30000)
        if await EpicGames._is_cloudflare_challenge(self.page):
            logger.warning("⚠️ 领取页仍被 Cloudflare 挑战拦截，切换出口重试")
            raise CloudflareBlockedException("Store front blocked by Cloudflare challenge")

        # ============================================================
        # 🔥 关键修复：等待页面稳定，防止 JS 重定向导致检测遗漏
        # Epic Games 可能会通过 JS 异步重定向到 EULA 页面
        # domcontentloaded 触发时重定向可能还没完成
        # ============================================================
        await self.page.wait_for_timeout(2000)  # 等待 JS 执行完成

        # ============================================================
        # 🔥 EULA 修正页面检测与处理
        # Epic Games 可能会重定向到 EULA 页面，需要自动接受协议
        # ============================================================
        max_eula_attempts = 3
        for attempt in range(max_eula_attempts):
            current_url = self.page.url
            logger.debug(f"📍 当前页面 URL: {current_url}")
            if "correction/eula" in current_url or "corrective=" in current_url:
                logger.warning(f"⚠️ 检测到修正页面（尝试 {attempt + 1}/{max_eula_attempts}）")
                if await self._handle_eula_correction():
                    # EULA 处理成功后，重新导航到目标页面
                    await _goto_or_raise(self.page, URL_CLAIM, timeout=30000)
                    await self.page.wait_for_timeout(2000)  # 再次等待稳定
                else:
                    logger.error("❌ EULA 处理失败，跳过此账号")
                    return False, GameCollectResult.EULA_FAILED
            else:
                break

        # 尝试获取登录状态，增加超时处理
        try:
            status = await self.page.locator("//egs-navigation").get_attribute("isloggedin", timeout=10000)
        except Exception as e:
            # 如果超时，可能还在修正页面或有其他问题
            current_url = self.page.url
            if "correction" in current_url or "eula" in current_url:
                logger.error("❌ 仍在修正页面，无法继续")
                return False, GameCollectResult.EULA_FAILED
            cookies = []
            with suppress(Exception):
                cookies = await self.page.context.cookies()
            if not cookies:
                logger.error(f"❌ 获取登录状态超时且无可用 Cookie: {e}")
                return False, GameCollectResult.COOKIE_INVALID
            logger.warning(
                "Epic navigation marker unavailable; continuing with the "
                "authorized cookie session"
            )
            status = None

        if status == "false":
            # 登录发生在 www.epicgames.com，商店还要做一次跨域 SSO 交换；
            # 页面刚加载时 isloggedin 可能短暂为 false。线上曾出现刚在
            # /account/personal 验证成功、几秒后就被判 cookie_invalid 的情况。
            status = await self._wait_store_login_state()

        if status == "false":
            await self._save_store_session_debug("store_cookie_invalid")
            logger.error("❌ Cookie 无效，账号未登录")
            return False, GameCollectResult.COOKIE_INVALID
        self._ctx_cookies_is_available = True
        await self._check_orders()
        if not self._promotions:
            return True, GameCollectResult.ALL_OWNED
        return False, GameCollectResult.SUCCESS

    async def collect_epic_games(self) -> GameCollectResult:
        """
        收集 Epic Games 周免游戏

        Returns:
            GameCollectResult: 执行结果
        """
        try:
            should_ignore, result = await self._should_ignore_task()
        except PageNavigationTimeout:
            # 登录页/领取页导航超时也必须进入受控 page_timeout 重试，不能
            # 让 worker 的兜底分支把它误分类为 unknown_error。
            logger.warning("page_goto_timeout host=store.epicgames.com stage=claim")
            return GameCollectResult.PAGE_TIMEOUT

        # 所有游戏已在库中
        if should_ignore:
            logger.success("✅ 所有周免游戏已在库中")
            return GameCollectResult.ALL_OWNED

        # 处理错误情况
        if result != GameCollectResult.SUCCESS:
            # 输出特定格式的错误日志，便于 worker.py 解析
            logger.error(f"❌ GAME_ERROR:{result.value}")
            return result

        # 检查是否有游戏需要领取
        if not self._promotions:
            await self._check_orders()

        if not self._promotions:
            logger.success("✅ 所有周免游戏已在库中")
            return GameCollectResult.ALL_OWNED

        # 输出游戏信息供 worker.py 解析（必须用 INFO 级别）
        for p in self._promotions:
            pj = json.dumps({"title": p.title, "url": p.url}, ensure_ascii=False)
            logger.info(f"发现: {pj}")

        # 执行领取
        if self._promotions:
            try:
                await self.epic_games.collect_weekly_games(self._promotions)
                return GameCollectResult.SUCCESS
            except Exception as e:
                logger.exception(e)
                error_message = str(e).lower()
                if isinstance(e, CloudflareBlockedException) or "cloudflare" in error_message:
                    return GameCollectResult.CLOUDFLARE_BLOCKED
                if isinstance(e, PageNavigationTimeout):
                    return GameCollectResult.PAGE_TIMEOUT
                if _is_driver_disconnect_error(e):
                    return GameCollectResult.DRIVER_CRASH
                if "provider_timeout" in error_message:
                    return GameCollectResult.PROVIDER_TIMEOUT
                if "captcha_unsolved" in error_message:
                    return GameCollectResult.CAPTCHA_UNSOLVED
                if _is_captcha_error(e):
                    return GameCollectResult.CAPTCHA_FAILED
                if "未能确认领取成功" in str(e) or "checkout" in error_message:
                    return GameCollectResult.CHECKOUT_FAILED
                return GameCollectResult.UNKNOWN_ERROR

        logger.debug("All tasks in the workflow have been completed")
        return GameCollectResult.SUCCESS


class EpicGames:
    def __init__(self, page: Page, order_history: OrderHistoryState | None = None):
        self.page = page
        self._promotions: List[PromotionGame] = []
        self._order_history = order_history or OrderHistoryState()
        self._orders: List[OrderItem] = self._order_history.orders
        self._product_ownership_checks = 0

    @staticmethod
    async def _agree_license(page: Page):
        logger.debug("Agree license")
        with suppress(TimeoutError):
            await page.click("//label[@for='agree']", timeout=4000)
            accept = page.locator("//button//span[text()='Accept']")
            if await accept.is_enabled():
                await accept.click()

    @staticmethod
    async def _active_purchase_container(page: Page, wait_for_surface: bool = True):
        logger.debug("Scanning for purchase container...")

        if wait_for_surface:
            await EpicGames._wait_for_checkout_surface(page)

        button_texts = [
            "PLACE ORDER",
            "Place Order",
            "GET",
            "Get",
            "ADD TO LIBRARY",
            "Add to library",
            "Add To Library",
            "BUY NOW",
            "Buy Now",
            "CONFIRM",
            "Confirm",
            "Confirm Order",
            "Complete Order",
            "Submit Order",
        ]
        css_selectors = [
            "button[data-testid='purchase-button']",
            "button[data-testid='place-order-button']",
            "button[data-testid='confirm-order-button']",
            "button[data-testid*='purchase']",
            "button[data-testid*='order']",
            "button[data-testid*='confirm']",
            "button.payment-btn",
            "button[class*='payment-confirm']",
            "button[class*='confirm']",
            "button[type='submit']",
        ]

        async def _discover_containers() -> list[tuple[str, Any]]:
            c_list: list[tuple[str, Any]] = []
            web_purchase_iframe = page.locator("#webPurchaseContainer iframe").first
            with suppress(Exception):
                if await web_purchase_iframe.is_visible(timeout=500):
                    c_list.append(("frameLocator[#webPurchaseContainer iframe]", page.frame_locator("#webPurchaseContainer iframe")))
            pci_frames = [
                fr for fr in page.frames
                if fr != page.main_frame and "payment-website-pci" in (fr.url or "").lower()
            ]
            purchase_frames = [
                fr for fr in page.frames
                if fr != page.main_frame and fr not in pci_frames and _is_checkout_frame_url(fr.url)
            ]
            c_list.extend((f"pci_frame[{i}] {fr.url[:120]}", fr) for i, fr in enumerate(pci_frames))
            c_list.extend((f"purchase_frame[{i}] {fr.url[:120]}", fr) for i, fr in enumerate(purchase_frames))
            c_list.append(("page", page))
            for i, fr in enumerate(page.frames):
                if fr != page.main_frame and fr not in pci_frames and fr not in purchase_frames:
                    c_list.append((f"other_frame[{i}] {fr.url[:120]}", fr))
            return c_list

        async def _button_is_usable(btn) -> bool:
            try:
                await btn.wait_for(state="visible", timeout=2500)
                if not await _await_with_cleanup(btn.is_visible(timeout=1000), timeout=1.5):
                    return False
                if await _await_with_cleanup(btn.is_disabled(timeout=500), timeout=1.0):
                    return False
                return True
            except Exception:
                return False

        target_button_texts = {
            "place order",
            "get",
            "add to library",
            "buy now",
            "confirm",
            "confirm order",
            "complete order",
            "submit order",
        }

        def _normalize_button_text(value: str | None) -> str:
            return " ".join((value or "").strip().lower().split())

        async def _find_by_actual_button_text(label: str, container: Any):
            try:
                with suppress(Exception):
                    await container.locator("button").first.wait_for(state="visible", timeout=2000)
                buttons = await container.locator("button").all()
            except Exception as e:
                logger.debug(f"Button enumeration failed in {label}: {e}")
                return None

            for idx, btn in enumerate(buttons[:24]):
                try:
                    text = _normalize_button_text(await btn.text_content(timeout=500))
                    aria = _normalize_button_text(await btn.get_attribute("aria-label", timeout=500))
                    if text not in target_button_texts and aria not in target_button_texts:
                        continue
                    if await _button_is_usable(btn):
                        logger.info(
                            f"✅ 找到结账按钮: text={text!r} aria={aria!r} | "
                            f"容器: {label} | button[{idx}]"
                        )
                        return btn
                    with suppress(Exception):
                        if not await btn.is_disabled(timeout=500):
                            logger.warning(
                                f"⚠️ 结账按钮可枚举但 visible 检查不稳定，仍尝试点击: "
                                f"text={text!r} aria={aria!r} | 容器: {label} | button[{idx}]"
                            )
                            return btn
                except Exception as e:
                    logger.debug(f"Button enumeration item failed in {label}: {e}")
            return None

        # 最多等待 15 秒供结账容器与按钮渲染就绪
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            containers = await _discover_containers()
            for label, container in containers:
                # 1. 枚举所有按钮直接比对文本（最准确、毫秒级）
                btn = await _find_by_actual_button_text(label, container)
                if btn is not None:
                    return container, btn

                # 2. CSS 选择器与文本匹配
                for selector in css_selectors:
                    try:
                        btn = container.locator(selector).first
                        if await _button_is_usable(btn):
                            btn_text = (await btn.text_content(timeout=500) or "").strip()
                            logger.info(f"✅ 找到结账按钮: {btn_text!r} | 容器: {label} | 选择器: {selector}")
                            return container, btn
                    except Exception:
                        pass

                for text_val in button_texts:
                    try:
                        btn = container.locator("button", has_text=text_val).first
                        if await _button_is_usable(btn):
                            btn_text = (await btn.text_content(timeout=500) or "").strip()
                            logger.info(f"✅ 找到结账按钮(文本匹配): {btn_text!r} | 容器: {label}")
                            return container, btn
                    except Exception:
                        pass

            await asyncio.sleep(1.0)

        logger.warning("Primary buttons not found. Debugging checkout containers...")
        containers = await _discover_containers()
        for label, container in containers:
            retry_btn = await _find_by_actual_button_text(label, container)
            if retry_btn is not None:
                logger.info(f"✅ 调试枚举后找到结账按钮 | 容器: {label}")
                return container, retry_btn
            try:
                buttons = await container.locator("button").all()
                logger.warning(f"🔍 {label} 按钮数量: {len(buttons)}")
                for i, btn in enumerate(buttons[:8]):
                    text = (await btn.text_content(timeout=500) or "").strip()
                    logger.warning(f"🔍 {label} button[{i}]: text={text!r}")
            except Exception:
                pass

        await EpicGames._save_checkout_debug(page, "button_not_found")

        raise AssertionError("Could not find Place Order button in checkout containers")

    @staticmethod
    async def _current_product_is_owned(page: Page) -> bool:
        """Check only the product CTA; page-wide text contains unrelated owned labels."""
        try:
            button = page.locator(PRODUCT_CTA_SELECTOR).first
            if not await button.is_visible(timeout=1000):
                return False
            text = " ".join((await button.text_content(timeout=1000) or "").upper().split())
            return text in {"IN LIBRARY", "OWNED"}
        except Exception:
            return False

    @staticmethod
    @asynccontextmanager
    async def _network_probe(page: Page, label: str):
        """Temporarily attach request/response listeners around a CTA click.

        Mechanism C 的失败发生在「点击商品页 CTA → Epic 创建结账 iframe」这一段，
        此前这里没有任何网络层观测，点击后是黑盒：日志只能看到「点击已派发」，
        无法区分「Epic 受理了」与「点击被吞了」。这段 probe 记录点击前后的
        Epic HEAD/POST/GET（尤其是 /cart、/purchase、webPurchaseContainer 相关），
        用于把 Mechanism C 的真因从黑盒里捞出来。

        探针只在上下文内临时挂载，退出时必卸，避免监听器跨游戏累积、重复处理
        已 detach 的 hCaptcha frame。所有异常都被吞掉，绝不干扰主流程。
        """
        seen: dict[str, int] = {}

        def _norm(url: str) -> str:
            try:
                from urllib.parse import urlparse

                p = urlparse(url)
                return (p.netloc or "") + (p.path or "")
            except Exception:
                return url or ""

        def _on_request(req):
            try:
                u = req.url or ""
                if any(k in u for k in ["epicgames.com", "egs", "purchase", "cart", "hcaptcha", "graphql", "order", "talon"]):
                    seen[f"REQ {req.method} {_norm(u)}"] = seen.get(f"REQ {req.method} {_norm(u)}", 0) + 1
            except Exception:
                pass

        def _on_response(resp):
            try:
                u = resp.url or ""
                if any(k in u for k in ["epicgames.com", "egs", "purchase", "cart", "hcaptcha", "graphql", "order", "talon"]):
                    key = f"RES {resp.status} {_norm(u)}"
                    seen[key] = seen.get(key, 0) + 1
            except Exception:
                pass

        has_probe = hasattr(page, "on") and callable(getattr(page, "on", None))
        try:
            if has_probe:
                page.on("request", _on_request)
                page.on("response", _on_response)
            yield
        finally:
            if has_probe:
                with suppress(Exception):
                    page.remove_listener("request", _on_request)
                with suppress(Exception):
                    page.remove_listener("response", _on_response)
            if seen:
                # 去重后逐条输出，便于复盘点击前后到底发了哪些请求、Epic 回的什么。
                logger.info(f"🔬 网络探针[{label}] 点击前后请求/响应:")
                for k, n in sorted(seen.items()):
                    logger.info(f"    {k}" + (f" (×{n})" if n > 1 else ""))

    @staticmethod
    async def _wait_for_checkout_surface(
        page: Page, timeout_ms: int = 45000, agent: Any = None
    ) -> str:
        """Wait until Epic exposes a checkout surface or a terminal page state.

        额外处理两种 2026-11 起高频出现、此前只能干等超时的中间态：
        - www 的 /id/login/switch-account 账号确认页：确认后返回 "account_confirmed"，
          由调用方回到商品页重新点击；
        - 商品页（store 域）上直接弹出的 hCaptcha：有 agent 时就地解题，最多 2 次。
        """
        deadline = time.monotonic() + timeout_ms / 1000
        solves = 0
        while time.monotonic() < deadline:
            if page.url.startswith(URL_CART_SUCCESS):
                return "success_url"

            if any(_is_checkout_frame_url(frame.url) for frame in page.frames):
                return "purchase_frame"

            if "/id/login/switch-account" in (page.url or ""):
                if await EpicGames._confirm_switch_account(page):
                    return "account_confirmed"
                logger.error("FAILURE_SIGNATURE:checkout:switch_account_unconfirmed")
                raise RuntimeError("account confirmation page could not be confirmed")

            if (
                agent is not None
                and solves < 2
                and any(_is_store_challenge_frame_url(frame.url) for frame in page.frames)
                and await EpicGames._has_visible_hcaptcha_challenge(page, timeout_ms=500)
            ):
                solves += 1
                logger.info(f"🧩 商品页出现 hCaptcha 挑战（第 {solves} 次），启动验证码识别")
                try:
                    signal = await agent.wait_for_challenge()
                    logger.info(f"商品页 hCaptcha 结果: {signal}")
                except Exception as err:
                    logger.warning(f"⚠️ 商品页 hCaptcha 识别异常: {err}")
                # 解题耗时不计入等待结账的时限
                deadline = max(deadline, time.monotonic() + 20)
                continue

            if await EpicGames._handle_device_not_supported_modal(page):
                logger.info("✅ 已自动跳过设备不支持弹窗，继续等待结账页面")
                continue

            if await EpicGames._handle_eula_modal(page):
                logger.info("✅ 已自动处理 EULA 协议弹窗，继续等待结账页面")
                continue

            # Do not issue DOM commands while Epic is creating the purchase
            # frame; Camoufox can leave those protocol calls pending forever.
            await asyncio.sleep(0.5)

        shape = _checkout_timeout_shape(page.url, [f.url for f in page.frames])
        logger.warning(f"⚠️ 等待结账界面超时，开始保存结账调试现场 shape={shape}")
        if shape == "id_login":
            # 被带到登录页属于确定性失败（会话或流程问题），重试通常不会好转，
            # 交给 worker 按签名短路，避免把整个周期的尝试次数耗光。
            logger.error("FAILURE_SIGNATURE:checkout:id_login")
        await EpicGames._save_checkout_debug(page, "checkout_surface_timeout")
        raise TimeoutError("Timed out waiting for checkout iframe or terminal checkout state")

    @staticmethod
    async def _confirm_switch_account(page: Page, timeout_ms: int = 20000) -> bool:
        """在 www 的 Confirm Your Account 页点击本账号卡片。

        只在卡片与本账号一致时点击：读得到掩码邮箱就必须匹配；读不到时只接受
        唯一一张卡片。点完等待跳回 store。
        """
        cards = page.locator(SWITCH_ACCOUNT_CARD)
        target = None
        with suppress(Exception):
            await cards.first.wait_for(state="visible", timeout=8000)
        count = 0
        with suppress(Exception):
            count = await cards.count()
        for idx in range(count):
            card = cards.nth(idx)
            text = ""
            with suppress(Exception):
                text = await card.inner_text(timeout=2000)
            match = _switch_account_card_matches(text, settings.EPIC_EMAIL)
            if match is True or (match is None and count == 1):
                target = card
                break
        if target is None:
            logger.error(f"account_confirm_mismatch cards={count}")
            return False
        logger.info("检测到 Epic 账号确认页，确认当前账号后返回商店")
        try:
            await target.click(timeout=10000)
            await page.wait_for_url("**store.epicgames.com/**", timeout=timeout_ms)
        except Exception as err:
            logger.warning(f"⚠️ 账号确认后未返回商店: {err}")
            return False
        return True

    @staticmethod
    async def _save_checkout_debug(page: Page, reason: str) -> None:
        if os.getenv("EPIC_DISABLE_DEBUG_ARTIFACTS") == "1":
            logger.warning("Disk pressure active; skip checkout debug artifacts")
            return
        safe_reason = re.sub(r"[^a-zA-Z0-9_.-]+", "_", reason).strip("_") or "unknown"
        # 原先四个产物都用固定名，同一 reason 的每次失败互相覆盖 —— 历史上
        # 207 次结账界面失败只留下 1 份现场，无法横向比对。给诊断实际会用到的
        # page.html 与 frames.json 加时间戳；frame_0 内容与 page 完全重复、
        # png 体积大，保持覆盖以控制磁盘增长。
        stamped_reason = f"{time.strftime('%Y%m%d-%H%M%S')}_{safe_reason}"
        debug_dir = RUNTIME_DIR.joinpath("checkout_debug")
        with suppress(Exception):
            debug_dir.mkdir(parents=True, exist_ok=True)

        async def _bounded(label: str, coro: Any, timeout: float = 5):
            try:
                return await _await_with_cleanup(coro, timeout=timeout)
            except Exception as err:
                logger.warning(f"🧾 保存结账调试信息失败: {label}: {err}")
                return None

        with suppress(Exception):
            main_path = debug_dir.joinpath(f"{stamped_reason}_page.html")
            main_content = await _bounded("page.content", page.content())
            if main_content:
                main_path.write_text(main_content, encoding="utf-8")
                RUNTIME_DIR.joinpath("checkout_debug_last.html").write_text(
                    main_content, encoding="utf-8"
                )
                logger.warning(f"🧾 已保存结账主页面 HTML: {main_path}")

        frame_rows = []
        for idx, frame in enumerate(page.frames):
            frame_rows.append({"index": idx, "name": frame.name, "url": frame.url})
            with suppress(Exception):
                frame_path = debug_dir.joinpath(f"{safe_reason}_frame_{idx}.html")
                frame_content = await _bounded(f"frame[{idx}].content", frame.content())
                if frame_content:
                    frame_path.write_text(frame_content, encoding="utf-8")

        with suppress(Exception):
            frames_path = debug_dir.joinpath(f"{stamped_reason}_frames.json")
            frames_path.write_text(json.dumps(frame_rows, indent=2, ensure_ascii=False), encoding="utf-8")
            logger.warning(f"🧾 已保存结账 frame 列表: {frames_path}")

        with suppress(Exception):
            screenshot_path = debug_dir.joinpath(f"{safe_reason}.png")
            screenshot_saved = await _bounded(
                "page.screenshot",
                page.screenshot(path=str(screenshot_path), full_page=True),
            )
            if screenshot_saved is not None:
                logger.warning(f"🧾 已保存结账截图: {screenshot_path}")

    @staticmethod
    async def _handle_device_not_supported_modal(page: Any) -> bool:
        """Continue past Epic's intermediate unsupported-device modal."""
        if not hasattr(page, "locator"):
            return False

        dialog = None
        try:
            candidate = page.locator("[role='dialog']").filter(has_text=re.compile("Device not supported", re.I)).first
            if await candidate.is_visible(timeout=300):
                dialog = candidate
            else:
                candidate = page.locator("text=/Device not supported/i").first
                if await candidate.is_visible(timeout=200):
                    dialog = candidate
        except Exception:
            return False

        if dialog is None:
            return False

        body_text = ""
        with suppress(Exception):
            body_text = (await page.locator("body").text_content(timeout=1000) or "").strip()

        if "device not supported" not in body_text.lower():
            return False

        continue_btn = page.locator("button", has_text=re.compile(r"^\s*Continue\s*$", re.I)).last
        try:
            await continue_btn.wait_for(state="visible", timeout=3000)
            if await continue_btn.is_disabled(timeout=1000):
                logger.warning("⚠️ Epic 设备不支持弹窗的 Continue 按钮不可点击")
                return False

            logger.info("ℹ️ Epic 显示设备不支持提示，点击 Continue 继续领取流程")
            clicked = await _await_with_cleanup(
                page.evaluate(
                    """() => {
                        const buttons = Array.from(document.querySelectorAll('button'));
                        const button = buttons.reverse().find((item) => {
                            const text = (item.textContent || '').trim().toLowerCase();
                            return text === 'continue' && !item.disabled;
                        });
                        if (!button) return false;
                        button.scrollIntoView({block: 'center', inline: 'center'});
                        button.click();
                        return true;
                    }"""
                ),
                timeout=6,
            )
            if not clicked:
                await EpicGames._click_product_cta(continue_btn)
            await page.wait_for_timeout(2000)
            return True
        except Exception as err:
            logger.warning(f"⚠️ 处理 Epic 设备不支持弹窗失败: {err}")
            return False

    @staticmethod
    async def _handle_eula_modal(page: Any) -> bool:
        """Accept Epic's End User License Agreement (EULA) modal if present.

        只认可见的 [role='dialog'] 且文字含许可协议。曾用 body.text_content() 兜底，
        但商店页内嵌的 i18n JSON 恒含 "license agreement"，导致每次都误判有弹窗
        （11-19~23 共 753 次），还会去点整页任意未勾选的 checkbox/label。
        勾选与点击都限定在 dialog 内部。
        """
        if not hasattr(page, "locator"):
            return False

        try:
            dialog = None
            with suppress(Exception):
                candidate = page.locator("[role='dialog']").filter(
                    has_text=re.compile(r"(license agreement|eula|许可协议)", re.I)
                ).first
                if await candidate.is_visible(timeout=300):
                    dialog = candidate
            if dialog is None:
                return False

            logger.info("ℹ️ 检测到 Epic EULA 许可协议弹窗，准备自动勾选并接受")

            clicked_cb = await _await_with_cleanup(
                dialog.evaluate(
                    """(root) => {
                        const checkboxes = Array.from(root.querySelectorAll('[role="checkbox"], input[type="checkbox"]'));
                        for (const cb of checkboxes) {
                            const isChecked = cb.getAttribute('aria-checked') === 'true' ||
                                              cb.getAttribute('data-state') === 'checked' ||
                                              cb.checked;
                            if (!isChecked) {
                                cb.scrollIntoView({block: 'center', inline: 'center'});
                                cb.click();
                                return true;
                            }
                        }
                        return false;
                    }"""
                ),
                timeout=5,
            )
            if clicked_cb:
                logger.info("✅ 已勾选 EULA 同意复选框")
            await asyncio.sleep(0.8)

            accepted = False
            for _ in range(3):
                accepted = await _await_with_cleanup(
                    dialog.evaluate(
                        """(root) => {
                            const buttons = Array.from(root.querySelectorAll('button'));
                            for (const btn of buttons) {
                                const text = (btn.textContent || '').trim().toLowerCase();
                                if ((text === 'accept' || text === '接受' || text === 'agree') && !btn.disabled) {
                                    btn.scrollIntoView({block: 'center', inline: 'center'});
                                    btn.click();
                                    return true;
                                }
                            }
                            return false;
                        }"""
                    ),
                    timeout=5,
                )
                if accepted:
                    break
                await asyncio.sleep(0.8)

            if accepted:
                logger.info("✅ 已点击 Accept 接受 EULA 协议")
                await page.wait_for_timeout(2000)
                return True
            logger.warning("⚠️ 发现 EULA 弹窗但未能在时限内点击 Accept 按钮")
            return False

        except Exception as err:
            logger.warning(f"⚠️ 处理 Epic EULA 弹窗异常: {err}")
            return False

    @staticmethod
    async def _uk_confirm_order(wpc: Any):
        logger.debug("UK confirm order")
        with suppress(TimeoutError):
            accept = wpc.locator("//button[contains(@class, 'payment-confirm__btn')]")
            if await accept.is_enabled(timeout=5000):
                await accept.click()
                return True

    async def _sync_order_history(self, force: bool = False) -> None:
        await self._order_history.sync(self.page, force=force)
        self._orders = list(self._order_history.orders)

    async def _order_history_contains(self, namespace: str | None) -> bool:
        if not namespace:
            return False
        # 只有最终复核才允许进行第二次真实请求；失败状态不会后台探测。
        await self._sync_order_history(force=True)
        return any(order.namespace == namespace for order in self._orders)

    @staticmethod
    def _emit_game_result(title: str, status: str) -> None:
        payload = json.dumps({"title": title, "status": status}, ensure_ascii=False)
        logger.info(f"GAME_RESULT:{payload}")

    @staticmethod
    async def _product_is_owned(page: Page, product_url: str, timeout_seconds: float = 15.0) -> bool:
        """Verify ownership on the product page after checkout closes."""
        try:
            await _goto_or_raise(page, product_url, timeout=30000)
            purchase_btn = page.locator(PRODUCT_CTA_SELECTOR).first
            deadline = time.monotonic() + timeout_seconds
            last_text = ""
            last_disabled = False
            while time.monotonic() < deadline:
                try:
                    if await purchase_btn.is_visible(timeout=1000):
                        text = (await purchase_btn.text_content(timeout=1000) or "").strip().upper()
                        disabled = await purchase_btn.is_disabled(timeout=1000)
                        last_text = text
                        last_disabled = disabled
                        if text in {"IN LIBRARY", "OWNED"}:
                            logger.info(
                                f"归属检查: text='{text}' disabled={disabled} 判定=True"
                            )
                            return True
                except Exception:
                    pass
                await asyncio.sleep(1.0)

            logger.info(
                f"归属检查: text='{last_text}' disabled={last_disabled} 判定=False"
            )
            return False
        except PageNavigationTimeout:
            raise
        except Exception as err:
            logger.warning(f"⚠️ 无法验证商品入库状态: {err}")
        return False

    @staticmethod
    async def _click_product_cta(button: Any) -> None:
        """点击商品 CTA；普通点击失败时只允许一次 force fallback。"""
        try:
            await _await_with_cleanup(button.click(timeout=5000, no_wait_after=True), timeout=6)
            logger.debug("商品按钮常规点击完成")
            return
        except Exception as first_error:
            logger.warning(f"⚠️ 商品按钮常规点击失败，尝试 force 点击: {first_error}")

        try:
            await _await_with_cleanup(
                button.click(force=True, timeout=5000, no_wait_after=True), timeout=6
            )
            logger.debug("商品按钮 force 点击完成")
        except Exception as force_error:
            raise RuntimeError(f"checkout cta click failed: {force_error}") from force_error

    @staticmethod
    async def _click_product_page_cta(
        page: Page, expect_checkout: bool = True, agent: Any = None
    ) -> None:
        """Click the product page CTA and verify the next checkout surface appears."""
        button = page.locator(PRODUCT_CTA_SELECTOR).first

        async def _confirm_surface(label: str, timeout_ms: int = 30000) -> bool:
            if not expect_checkout:
                return True
            try:
                surface = await EpicGames._wait_for_checkout_surface(
                    page, timeout_ms=timeout_ms, agent=agent
                )
                if surface == "account_confirmed":
                    raise AccountConfirmationRequired("account confirmed; re-open product page")
                logger.info(f"✅ 商品页 CTA {label} 后进入结账状态: {surface}")
                return True
            except AccountConfirmationRequired:
                raise
            except Exception as err:
                logger.warning(f"⚠️ 商品页 CTA {label} 后未出现结账界面: {err}")
                return False

        async def _checkout_is_pending() -> bool:
            # Epic 接受点击后会把 Get 按钮置灰并显示 progressbar。此时再次
            # 点击只会制造竞态，因此只等待一次受控窗口，不再重复派发点击。
            try:
                progress = button.locator("[role='progressbar']")
                return await button.is_disabled(timeout=1000) and await progress.count() > 0
            except Exception:
                return False

        try:
            await button.wait_for(state="visible", timeout=10000)
            async with EpicGames._network_probe(page, "product_page_cta"):
                await _await_with_cleanup(
                    button.click(timeout=10000, no_wait_after=True), timeout=11
                )
            # clicked_text 仅用于日志。此前它排在点击之前，按钮 hydration 慢导致
            # text_content 超时就会让整个点击段被 abort —— 点击根本没派发，结账
            # surface 自然不开（Mechanism C 的确定性子集）。改为点击后用 suppress 读取，
            # 慢读绝不再中止点击。
            with suppress(Exception):
                clicked_text = (await button.text_content(timeout=2000) or "").strip()
            logger.info(f"商品页 CTA 常规点击完成: {clicked_text!r}")
            await page.wait_for_timeout(1500)
            if await _confirm_surface("常规点击", timeout_ms=30000):
                return
            if await _checkout_is_pending():
                _metric_inc("checkout_surface_pending_total")
                logger.warning("⚠️ 商品页 CTA 已进入 pending 状态，跳过重复 fallback")
                raise CheckoutInitializationPending("Epic checkout initialization remained pending")
        except (CheckoutInitializationPending, AccountConfirmationRequired):
            raise
        except Exception as click_error:
            logger.warning(f"⚠️ 商品页 CTA 常规点击失败: {click_error}")

        try:
            # 单一受控 fallback：同步派发一组完整指针事件，不创建延迟
            # timer，也不再组合键盘/force/多次点击。
            # camoufox 中 `view: window` 导致 `MouseEvent 'view' member does not implement
            # interface Window`。去掉 view（默认即为 window），并把 textContent 读取
            # 放到点击后、用 suppress 保护，避免 hydration 慢导致 fallback 也被 abort。
            result = await _await_with_cleanup(
                page.evaluate(
                    """(selector) => {
                        const button = document.querySelector(selector);
                        if (!button || button.disabled) return {clicked: false, reason: 'missing_or_disabled'};
                        button.scrollIntoView({block: 'center', inline: 'center'});
                        const rect = button.getBoundingClientRect();
                        const init = {
                            bubbles: true,
                            cancelable: true,
                            clientX: rect.left + rect.width / 2,
                            clientY: rect.top + rect.height / 2,
                        };
                        for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                            button.dispatchEvent(new MouseEvent(type, init));
                        }
                        button.click();
                        return {clicked: true};
                    }""",
                    PRODUCT_CTA_CSS,
                ),
                timeout=6,
            )
            if not result or not result.get("clicked"):
                raise RuntimeError(f"fallback click 未命中: {result}")
            _metric_inc("click_fallback_total")
            logger.info(f"商品页 CTA fallback click 完成: {result.get('text', '').strip()!r}")
            await page.wait_for_timeout(2000)
            if await _confirm_surface("fallback click", timeout_ms=30000):
                return
        except AccountConfirmationRequired:
            raise
        except Exception as fallback_error:
            logger.warning(f"⚠️ 商品页 CTA fallback click 失败: {fallback_error}")

        raise RuntimeError("product page cta click did not open checkout surface")

    @staticmethod
    async def _click_checkout_cta(container: Any, button: Any) -> None:
        """结账 CTA：普通点击 + 同步完整鼠标指针事件双重派发，确保穿透 React 事件系统。"""
        # 1. 尝试使用 evaluate 派发原生完整指针事件链
        try:
            clicked = await _await_with_cleanup(
                button.evaluate(
                    """(btn) => {
                        if (btn.disabled) return false;
                        btn.scrollIntoView({block: 'center', inline: 'center'});
                        const rect = btn.getBoundingClientRect();
                        const init = {
                            bubbles: true,
                            cancelable: true,
                            clientX: rect.left + rect.width / 2,
                            clientY: rect.top + rect.height / 2,
                        };
                        for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                            btn.dispatchEvent(new MouseEvent(type, init));
                        }
                        btn.click();
                        return true;
                    }"""
                ),
                timeout=5,
            )
            if clicked:
                logger.info("结账 CTA DOM 完整事件链派发成功")
        except Exception as eval_err:
            logger.debug(f"结账 CTA DOM 事件派发跳过: {eval_err}")

        # 2. 结合 Playwright 真实光标物理点击（force=True 绕过遮罩检测，避免被透明容器拦截卡死 8 秒）
        try:
            await _await_with_cleanup(
                button.click(timeout=3000, force=True, no_wait_after=True), timeout=4
            )
            logger.info("结账 CTA 常规物理点击完成")
        except Exception as click_error:
            logger.warning(f"⚠️ 结账 CTA 物理点击异常: {click_error}")

    @staticmethod
    async def _has_visible_hcaptcha_challenge(page: Page, timeout_ms: int = 4000) -> bool:
        """Only invoke the solver when Epic actually renders a visual challenge."""
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            frames = getattr(page, "frames", [])

            # 1. 优先检查 challenge frame 内部组件
            for frame in frames:
                url = (getattr(frame, "url", None) or "").lower()
                if "hcaptcha.com" not in url or "frame=challenge" not in url:
                    continue
                with suppress(Exception):
                    # 关键：必须同时验证 frame 本身在宿主页面中是否可见且在有效视口内，
                    # 避免挑战通过后由于 iframe 内部 DOM 未卸载但宿主已将其隐藏（如 top: -9999px）而产生假阳性！
                    try:
                        frame_el = await frame.frame_element()
                        if not frame_el or not await frame_el.is_visible(timeout=200):
                            continue
                        f_box = await frame_el.bounding_box()
                        if not f_box or f_box["width"] < 100 or f_box["height"] < 100 or f_box["y"] < -50 or f_box["x"] < -50:
                            continue
                    except Exception:
                        continue

                    modal = frame.locator(
                        "div.challenge-view, div.interface-challenge, div.challenge-container, div.challenge-modal, div.button-submit, [aria-label*='Verify']"
                    ).first
                    if await _await_with_cleanup(modal.is_visible(timeout=500), timeout=1.0):
                        box = await modal.bounding_box()
                        if box and box["width"] > 100 and box["height"] > 100:
                            logger.info(f"✅ 检测到可见 hCaptcha 挑战组件(box={box}): {url[:80]}")
                            return True

            # 2. 检查父级 DOM 中可见的 Talon / hCaptcha iframe 容器
            main_fr = getattr(page, "main_frame", None)
            all_containers = [c for c in [page] + frames if hasattr(c, "locator") and c != main_fr]
            for c in all_containers:
                with suppress(Exception):
                    chal_iframe = c.locator(
                        "iframe[title*='hCaptcha challenge'], "
                        "iframe[src*='frame=challenge'], "
                        "#h_captcha_challenge_checkout_free_prod iframe, "
                        "#talon_container_checkout_free_prod iframe"
                    ).first
                    if chal_iframe and hasattr(chal_iframe, "is_visible") and await _await_with_cleanup(chal_iframe.is_visible(timeout=300), timeout=1.0):
                        box = await chal_iframe.bounding_box()
                        if box and box["width"] > 100 and box["height"] > 100 and box["y"] >= -50 and box["x"] >= -50:
                            logger.info(f"✅ 检测到可见 Talon/hCaptcha 挑战容器(box={box})")
                            return True

            await asyncio.sleep(0.3)
        return False

    @staticmethod
    async def _is_cloudflare_challenge(page: Page) -> bool:
        """快速判断页面或任意结账 frame 是否被 Cloudflare / Talon 5秒盾或安全拦截。"""
        try:
            title = (await page.title()) or ""
            if any(t in title for t in ["Just a moment...", "One more step"]):
                return True
            cf_el = page.locator(
                "[data-t='challengeTitle'], .cf_challenge, div#lVJB5, input[name='cf-turnstile-response'], .cf-turnstile, [data-t='challengeSubtitle']"
            ).first
            if await _await_with_cleanup(cf_el.is_visible(timeout=300), timeout=1):
                return True

            for fr in page.frames:
                with suppress(Exception):
                    fr_title = (await fr.title()) or ""
                    if any(t in fr_title for t in ["Just a moment...", "One more step"]):
                        return True
                    talon_el = fr.locator(
                        "h1:has-text('One more step'), "
                        "h4:has-text('security check'), "
                        "[id*='talon_error_message'], "
                        "[id*='h_captcha_challenge']"
                    ).first
                    if await _await_with_cleanup(talon_el.is_visible(timeout=200), timeout=1):
                        return True
        except Exception:
            pass
        return False

    @staticmethod
    async def _is_checkout_loading(page: Page, container: Any = None) -> bool:
        """检查结账界面是否正处于真正的订单提交 Loading / 全屏遮罩状态。
        
        注意：
        1. 严禁包含封面图片区域的 spinner (如 div.css-kp23du 或商品卡片内的 svg)；
        2. 仅检测结账按钮自身的 loading 态或订单提交全屏遮罩；
        3. 严禁检测商详页 main_frame。
        """
        selectors = [
            ".payment-loading-overlay",
            "[data-testid='purchase-loading']",
            "div[role='dialog'] svg[role='progressbar']",
            "button[disabled] svg[role='progressbar']",
            "button[disabled] .eds-button__spinner",
        ]
        # 1. 如果指定了结账容器（purchase_frame），只在该容器内检测
        if container and hasattr(container, "locator"):
            for sel in selectors:
                with suppress(Exception):
                    loc = container.locator(sel).first
                    if await loc.is_visible(timeout=150):
                        return True
            return False

        # 2. 如果未指定容器，仅在非 main_frame 的结账 frame 中检测，彻底排除商详页主 frame
        for fr in getattr(page, "frames", []):
            if fr == getattr(page, "main_frame", None):
                continue
            for sel in selectors:
                with suppress(Exception):
                    if await fr.locator(sel).first.is_visible(timeout=100):
                        return True
        return False

    async def _confirm_checkout_success(
        self,
        page: Page,
        product_url: str,
        namespace: str | None = None,
        check_order_history: bool = True,
        allow_page_reload: bool = False,
    ) -> bool:
        if page.url.startswith(URL_CART_SUCCESS):
            logger.success("🎉 领取成功：已进入结账成功页面")
            return True

        if await self._current_product_is_owned(page):
            logger.success("🎉 领取成功：商详页按钮已确认入库 (IN LIBRARY)")
            return True

        if check_order_history and await self._order_history_contains(namespace):
            logger.success("🎉 领取成功：订单历史已确认入库")
            return True

        if check_order_history and allow_page_reload and self._product_ownership_checks < 2:
            self._product_ownership_checks += 1
            if await self._product_is_owned(page, product_url):
                logger.success("🎉 领取成功：商品页已确认入库")
                return True

        return False

    async def _wait_for_checkout_confirmation(
        self,
        page: Page,
        product_url: str,
        namespace: str | None = None,
        timeout_ms: int = 40000,
        interval_ms: int = 3000,
        allow_page_reload: bool = False,
        container: Any = None,
        agent: Any = None,
        challenge_context: dict | None = None,
    ) -> bool:
        """Poll Epic's durable state after checkout/captcha UI becomes unreliable."""
        deadline = time.monotonic() + timeout_ms / 1000
        attempt = 0
        while time.monotonic() < deadline:
            attempt += 1
            if await self._is_cloudflare_challenge(page):
                logger.warning("⚠️ 检测到结账被 Cloudflare / Talon 安全风控拦截，立即中断并触发节点轮换")
                raise CloudflareBlockedException("Checkout blocked by Epic security challenge (Talon / Cloudflare)")

            # 1. 优先确认订单入库（每隔 2 次允许查订单历史，第 1 次也先查页面状态）
            allow_order_history = (attempt % 2 == 0)
            if await self._confirm_checkout_success(
                page,
                product_url,
                namespace,
                check_order_history=allow_order_history,
                allow_page_reload=False,
            ):
                return True

            # 2. 若等待期间出现可见 hCaptcha 挑战，介入识别，防止被遮罩阻塞超时
            if agent and await self._has_visible_hcaptcha_challenge(page, timeout_ms=300):
                logger.info(f"🧩 等待入库复核期间 (第 {attempt} 次) 检测到可见 hCaptcha 挑战，立即介入识别...")
                try:
                    signal = await agent.wait_for_challenge()
                    deadline = max(deadline, time.monotonic() + 20.0)
                    if signal == ChallengeSignal.SUCCESS:
                        logger.info("✅ 弹出的 hCaptcha 挑战成功通过，等待订单后台同步...")
                        deadline = max(deadline, time.monotonic() + 25.0)
                        if challenge_context is not None:
                            challenge_context["error"] = None
                        # 验证码通过后 Epic 自动发起提交，绝不二次点击 CTA 导致重复风控；立即核验订单入库
                        await asyncio.sleep(1.0)
                        if await self._confirm_checkout_success(
                            page,
                            product_url,
                            namespace,
                            check_order_history=True,
                            allow_page_reload=False,
                        ):
                            logger.success("🎉 验证码通过后立即确认入库成功！")
                            return True
                except Exception as ce:
                    logger.warning(f"⚠️ 等待入库期间处理验证码异常: {ce}")

            is_loading = await self._is_checkout_loading(page, container)
            remaining = max(0, int(deadline - time.monotonic()))
            load_tag = " [⏳ 处理中 Spinner 激活]" if is_loading else ""
            logger.info(f"🔁 等待入库确认: 第 {attempt} 次复核，剩余约 {remaining}s{load_tag}")

            # 如果连续 3 次（约 9s）未确认成功，且当前无 Loading Spinner 且无可见验证码遮挡，结账按钮依然可见且未禁用，执行一次补点提交
            if container and attempt == 3 and not is_loading:
                if not await self._has_visible_hcaptcha_challenge(page, timeout_ms=200):
                    with suppress(Exception):
                        retry_btn = container.locator("button:has-text('Add to library'), button:has-text('Place Order')").first
                        if await retry_btn.is_visible(timeout=200) and not await retry_btn.is_disabled(timeout=200):
                            logger.info("🔄 复核期间结账按钮仍可见可用且无验证码遮挡，执行补点提交...")
                            await EpicGames._click_checkout_cta(container, retry_btn)

            await asyncio.sleep(interval_ms / 1000)

        if await self._is_cloudflare_challenge(page):
            logger.warning("⚠️ 检测到结账被 Cloudflare / Talon 安全风控拦截，立即中断并触发节点轮换")
            raise CloudflareBlockedException("Checkout blocked by Epic security challenge (Talon / Cloudflare)")

        return await self._confirm_checkout_success(
            page,
            product_url,
            namespace,
            check_order_history=True,
            allow_page_reload=allow_page_reload,
        )

    async def _handle_instant_checkout(
        self,
        page: Page,
        product_url: str,
        namespace: str | None = None,
    ) -> bool:
        logger.info("🚀 开始即时结账流程...")
        agent = AgentV(page=page, agent_config=settings)
        challenge_error: Exception | None = None

        try:
            await self._handle_eula_modal(page)
            await self._handle_device_not_supported_modal(page)
            checkout_state = await self._wait_for_checkout_surface(page)
            if checkout_state == "device_not_supported":
                if not await self._handle_device_not_supported_modal(page):
                    logger.error("❌ Epic 设备不支持弹窗无法继续")
                    return False
                checkout_state = await self._wait_for_checkout_surface(page)

            if checkout_state in {"success_url", "owned_text"} and await self._confirm_checkout_success(
                page, product_url, namespace
            ):
                return True

            wpc, payment_btn = await self._active_purchase_container(page, wait_for_surface=False)
            if await self._handle_device_not_supported_modal(page) or await self._handle_eula_modal(page):
                wpc, payment_btn = await self._active_purchase_container(page)

            with suppress(Exception):
                shot_path = RUNTIME_DIR.joinpath("checkout_debug_instant.png")
                await page.screenshot(path=str(shot_path))
                RUNTIME_DIR.joinpath("checkout_debug_instant.html").write_text(
                    await page.content(), encoding="utf-8"
                )
                for idx, fr in enumerate(page.frames):
                    if "/purchase" in (fr.url or "").lower() or fr != page.main_frame:
                        with suppress(Exception):
                            fr_html = await fr.content()
                            RUNTIME_DIR.joinpath(f"checkout_debug_frame_{idx}.html").write_text(
                                fr_html, encoding="utf-8"
                            )
                logger.info(f"🧾 [即时结账调试] 快照与 frame 结构已保存至 {RUNTIME_DIR}")

            with suppress(Exception):
                if hasattr(wpc, "locator"):
                    cb_count = await wpc.locator("input[type='checkbox'], [role='checkbox']").count()
                    if cb_count > 0:
                        logger.info(f"🔎 结账容器内发现 {cb_count} 个复选框:")
                        for i in range(cb_count):
                            cb = wpc.locator("input[type='checkbox'], [role='checkbox']").nth(i)
                            checked = await cb.is_checked()
                            visible = await cb.is_visible()
                            label_text = ""
                            with suppress(Exception):
                                parent = cb.locator("xpath=..")
                                label_text = (await parent.text_content(timeout=500) or "").strip()
                            logger.info(f"    复选框[{i}]: visible={visible} checked={checked} text={label_text!r}")

            # 等待初始页面 Loading Spinner 消失（最长 8 秒），确保 order-preview 和 Talon 初始化完成
            with suppress(Exception):
                spinner = wpc.locator("div.css-kp23du, svg[aria-label='loading'], svg[role='progressbar']").first
                if await spinner.is_visible(timeout=300):
                    logger.info("⏳ 等待结账初始加载 Spinner 消失...")
                    await spinner.wait_for(state="hidden", timeout=8000)

            async with EpicGames._network_probe(page, "checkout_cta"):
                logger.debug(f"点击支付按钮: {await payment_btn.text_content()}")
                logger.info(f"点击支付按钮: {await payment_btn.text_content()}")
                await self._click_checkout_cta(wpc, payment_btn)

            await asyncio.sleep(2)
            await asyncio.sleep(1.5)
            with suppress(Exception):
                safe_title = re.sub(r"[^a-zA-Z0-9_.-]+", "_", product_url.split("/")[-1])
                await page.screenshot(path=str(RUNTIME_DIR.joinpath(f"checkout_debug_post_{safe_title}.png")))
                RUNTIME_DIR.joinpath(f"checkout_debug_post_{safe_title}.html").write_text(
                    await page.content(), encoding="utf-8"
                )
                for idx, fr in enumerate(page.frames):
                    with suppress(Exception):
                        fr_html = await fr.content()
                        RUNTIME_DIR.joinpath(f"checkout_debug_post_{safe_title}_frame_{idx}.html").write_text(
                            fr_html, encoding="utf-8"
                        )
                logger.info(f"🧾 [即时结账调试] 点击后现场已落盘: {safe_title}")

            # _click_checkout_cta 用 no_wait_after=True，"常规点击完成"只表示事件已派发，
            # 不代表 Epic 受理了订单。实测成功与失败运行在点击段的日志逐字相同，
            # 无法区分"点击生效"与"点击被吞"。这里记录点击后 2s 的按钮与页面状态；
            # 无法区分"点击生效"与"点击被吞"。这里记录点击后 1.5s 的按钮与页面状态；
            # 抛异常（元素已脱离）本身也是有效信号，说明 iframe 确实发生了变更。
            try:
                post_text = (await payment_btn.text_content(timeout=1000) or "").strip()
                post_disabled = await payment_btn.is_disabled(timeout=1000)
                logger.info(
                    f"支付点击后: text='{post_text}' disabled={post_disabled} url={page.url}"
                )
            except Exception as probe_err:
                logger.info(
                    f"支付点击后: 按钮已脱离 ({type(probe_err).__name__}) url={page.url}"
                )

            # 1. 点击支付后先快速检查一次：如果立即入库成功，直接返回
            if await self._confirm_checkout_success(
                page, product_url, namespace, allow_page_reload=False
            ):
                return True

            max_checkout_rounds = 3
            for round_idx in range(1, max_checkout_rounds + 1):
                logger.info(f"🔄 结账交互第 {round_idx}/{max_checkout_rounds} 轮...")

                # 1. 快速检查是否已入库成功
                if await self._confirm_checkout_success(
                    page, product_url, namespace, allow_page_reload=False
                ):
                    return True

                # 2. 优先检查是否已触发验证码
                has_captcha = False
                if hasattr(agent, "_captcha_payload_queue") and not agent._captcha_payload_queue.empty():
                    has_captcha = True
                elif await self._has_visible_hcaptcha_challenge(page, timeout_ms=1500):
                    has_captcha = True

                captcha_solved_this_round = False
                if has_captcha:
                    try:
                        logger.info(f"🧩 检测到可见 hCaptcha 挑战 (第 {round_idx} 轮)，启动验证码识别")
                        signal = await agent.wait_for_challenge()
                        if signal != ChallengeSignal.SUCCESS:
                            raise RuntimeError(f"hcaptcha challenge returned {signal}")
                        challenge_error = None
                        captcha_solved_this_round = True
                        logger.info("✅ 验证码挑战成功通过，等待弹窗淡出闭合...")
                        fade_deadline = time.monotonic() + 8.0
                        while time.monotonic() < fade_deadline:
                            if not await self._has_visible_hcaptcha_challenge(page, timeout_ms=500):
                                logger.info("✅ hCaptcha 挑战弹窗已闭合")
                                break
                            await asyncio.sleep(0.5)
                    except Exception as e:
                        challenge_error = e
                        logger.warning(f"⚠️ 验证码流程未确认成功: {e}")

                    if await self._confirm_checkout_success(
                        page, product_url, namespace, allow_page_reload=False
                    ):
                        return True

                    if captcha_solved_this_round:
                        logger.info("⏳ 验证码已通过，等待 Epic 自动提交订单（禁止二次点击 CTA）...")
                        post_captcha_deadline = time.monotonic() + 15.0
                        poll_idx = 0
                        new_captcha_detected = False
                        while time.monotonic() < post_captcha_deadline:
                            poll_idx += 1
                            if await self._confirm_checkout_success(
                                page,
                                product_url,
                                namespace,
                                check_order_history=(poll_idx % 2 == 0),
                                allow_page_reload=False,
                            ):
                                logger.success("🎉 验证码通过后 Epic 自动提交订单确认入库成功！")
                                return True
                            if (
                                (hasattr(agent, "_captcha_payload_queue") and not agent._captcha_payload_queue.empty())
                                or await self._has_visible_hcaptcha_challenge(page, timeout_ms=300)
                            ):
                                logger.info("🔍 验证码通过后再次出现可见 hCaptcha 挑战，进入下一轮识别...")
                                new_captcha_detected = True
                                break
                            await asyncio.sleep(1.5)
                        if new_captcha_detected:
                            continue
                        # 未出现新验证码也未入库：退出 3 轮抢跑循环，直接交由下方 35s
                        # _wait_for_checkout_confirmation（含 Spinner 观测、单次补点与 reload 核验）收尾。
                        break

                # 3. 重新探测最新结账容器与按钮
                with suppress(Exception):
                    latest_wpc, latest_btn = await self._active_purchase_container(page, wait_for_surface=False)
                    if latest_wpc is not None and latest_btn is not None:
                        wpc, payment_btn = latest_wpc, latest_btn

                btn_visible = False
                btn_disabled = True
                with suppress(Exception):
                    btn_visible = await payment_btn.is_visible(timeout=500)
                    if btn_visible:
                        btn_disabled = await payment_btn.is_disabled(timeout=500)

                # 若按钮可用且无可见验证码遮罩阻挡，进行提交
                if btn_visible and not btn_disabled:
                    if not await self._has_visible_hcaptcha_challenge(page, timeout_ms=300):
                        logger.info(f"⚡ 结账按钮可用，立即提交结账 CTA (第 {round_idx} 轮)...")
                        async with EpicGames._network_probe(page, f"checkout_cta_round_{round_idx}"):
                            with suppress(Exception):
                                await self._click_checkout_cta(wpc, payment_btn)
                        await asyncio.sleep(2.0)
                elif not btn_visible:
                    if await self._confirm_checkout_success(
                        page, product_url, namespace, allow_page_reload=False
                    ):
                        return True
                    logger.info("ℹ️ 结账按钮不可见，可能已提交进入结算或已关闭")

                # 4. 短暂观察入库结果或等待可能弹出的新验证码
                sub_deadline = time.monotonic() + 6.0
                while time.monotonic() < sub_deadline:
                    if await self._confirm_checkout_success(
                        page, product_url, namespace, allow_page_reload=False
                    ):
                        return True
                    if await self._has_visible_hcaptcha_challenge(page, timeout_ms=300):
                        logger.info("🔍 检测到新弹出的验证码，进入下一轮处理...")
                        break
                    await asyncio.sleep(1.5)

            # 统一执行持久化入库复核（放宽至 35s，允许必要时刷新商详页验证，并传入 agent 实时拦截弹出的验证码）
            challenge_context = {"error": challenge_error}
            if await self._wait_for_checkout_confirmation(
                page,
                product_url,
                namespace,
                timeout_ms=35000,
                interval_ms=2500,
                allow_page_reload=True,
                container=wpc,
                agent=agent,
                challenge_context=challenge_context,
            ):
                return True

            challenge_error = challenge_context.get("error")
            # 若此时弹窗实际上已经闭合且不存在，不误报为验证码错误
            if not await self._has_visible_hcaptcha_challenge(page, timeout_ms=500):
                challenge_error = None

            if challenge_error:
                logger.error(f"❌ 即时结账无法确认，验证码异常: {challenge_error}")
                raise RuntimeError(f"captcha checkout verification failed: {challenge_error}")

        except Exception as err:
            if isinstance(err, (PageNavigationTimeout, CloudflareBlockedException)):
                raise
            if _is_captcha_error(err):
                raise RuntimeError(f"captcha checkout verification failed: {err}") from err
            if _is_driver_disconnect_error(err):
                raise RuntimeError(f"driver checkout failed: {err}") from err
            logger.error(f"❌ 即时结账失败: {err}")
            return False
        finally:
            # AgentV registers a page response listener; keeping it across games
            # makes it process detached hCaptcha frames from the previous checkout.
            with suppress(Exception):
                page.remove_listener("response", agent._task_handler)

        logger.error("❌ 即时结账无法确认成功")
        return False

    async def add_promotion_to_cart(
        self, page: Page, promotions: List[PromotionGame]
    ) -> tuple[bool, dict[str, str]]:
        has_pending_cart_items = False
        outcomes: dict[str, str] = {}

        for promotion in promotions:
            self._product_ownership_checks = 0
            soft_deadline = float(os.getenv("TASK_SOFT_DEADLINE_EPOCH", "0") or 0)
            minimum_budget = float(os.getenv("TASK_MIN_GAME_BUDGET_SECONDS", "180"))
            if soft_deadline and soft_deadline - time.time() < minimum_budget:
                logger.warning(
                    f"Task soft deadline reached; defer game title={promotion.title}"
                )
                outcomes[promotion.title] = "deferred"
                self._emit_game_result(promotion.title, "deferred")
                continue
            url = promotion.url
            try:
                await _goto_or_raise(page, url, timeout=45000)
            except PageNavigationTimeout:
                logger.warning(f"page_goto_timeout host=store.epicgames.com title={promotion.title}")
                raise
            except Exception as err:
                if _is_driver_disconnect_error(err):
                    raise RuntimeError(f"driver navigation failed: {err}") from err
                raise

            # 404 检测
            page_title = await page.title()
            if "404" in page_title or "Page Not Found" in page_title:
                logger.error(f"❌ Invalid URL (404 Page): {url}")
                outcomes[promotion.title] = "failed"
                self._emit_game_result(promotion.title, "failed")
                continue

            # 处理年龄限制弹窗
            try:
                continue_btn = page.locator("//button//span[text()='Continue']")
                if await continue_btn.is_visible(timeout=5000):
                    await continue_btn.click()
            except Exception:
                pass 

            # ------------------------------------------------------------
            # 🔥 按钮识别与状态判断
            # ------------------------------------------------------------

            # 1. 尝试找到主按钮
            purchase_btn = page.locator(PRODUCT_CTA_SELECTOR).first
            # 不再使用 //aside//button 之类的通用回退：它可能命中 Wishlist/Share，
            # 随后按按钮文本做出错误判断。找不到主 CTA 就如实记为 failed。
            cta_candidate_selectors = [PRODUCT_CTA_SELECTOR]

            # 2. 检查按钮可见性与状态（渐进式轮询最多 30 秒，含 Cloudflare 盾检测）
            active_btn = None
            is_owned = False
            start_wait = time.time()
            max_wait_seconds = 30.0

            try:
                while time.time() - start_wait < max_wait_seconds:
                    # 优先检测是否遭遇 Cloudflare 5秒盾拦截
                    if await EpicGames._is_cloudflare_challenge(page):
                        with suppress(Exception):
                            await page.screenshot(path="/app/app/volumes/runtime/cf_blocked.png")
                            Path("/app/app/volumes/runtime/cf_blocked.html").write_text(await page.content(), encoding="utf-8")
                        logger.error(f"🛡️ 检测到该出口节点被 Cloudflare 拦截 (5秒盾)，出口 IP 可能已被风控: {promotion.title}")
                        raise CloudflareBlockedException(f"Cloudflare 5秒盾拦截: {promotion.title}")

                    if await purchase_btn.is_visible(timeout=500):
                        active_btn = purchase_btn
                        break

                    for sel in cta_candidate_selectors[1:]:
                        try:
                            cand = page.locator(sel).first
                            if await cand.is_visible(timeout=300):
                                active_btn = cand
                                break
                        except Exception:
                            continue
                    if active_btn is not None:
                        break

                    # 已移除"整页文本含 In Library/Owned 即判已拥有"的兜底：
                    # text_content 会读到 <script> 内的 i18n JSON（恒含 "In Library"），
                    # 匿名访客也会命中，导致 2026-10 起所有领取都被误判为已拥有。
                    # 已拥有只认主 CTA 的文本（见下方按钮状态判断）。

                    try:
                        continue_btn = page.locator("//button//span[text()='Continue' or text()='View Product']").first
                        if await continue_btn.is_visible(timeout=300):
                            await continue_btn.click()
                    except Exception:
                        pass

                    try:
                        await page.evaluate("window.scrollBy(0, 200)")
                    except Exception:
                        pass

                    await asyncio.sleep(0.8)

                if is_owned:
                    logger.success("✅ 游戏已在库中")
                    outcomes[promotion.title] = "owned"
                    self._emit_game_result(promotion.title, "owned")
                    continue

                if active_btn is None:
                    if await EpicGames._is_cloudflare_challenge(page):
                        raise CloudflareBlockedException(f"Cloudflare 5秒盾拦截 (超时后复核): {promotion.title}")
                    with suppress(Exception):
                        await page.screenshot(path="/app/app/volumes/runtime/not_found_btn.png")
                        dump_html = await page.content()
                        Path("/app/app/volumes/runtime/not_found_btn.html").write_text(dump_html, encoding="utf-8")
                    logger.warning(f"⚠️ 找不到购买按钮 (已等待 {int(time.time() - start_wait)}s)")
                    page_text = ""
                    with suppress(Exception):
                        page_text = (await page.locator("main, body").first.inner_text(timeout=3000) or "").lower()
                    if "unavailable in your platform or region" in page_text:
                        # 账号所属地区不提供该游戏，换出口重试无效（11-20~24 两个账号换遍出口仍如此）。
                        logger.error("FAILURE_SIGNATURE:product:region_unavailable")
                        logger.warning(f"⚠️ 该游戏在此账号地区不可领取: {promotion.title}")
                    outcomes[promotion.title] = "failed"
                    self._emit_game_result(promotion.title, "failed")
                    continue

                purchase_btn = active_btn
            except CloudflareBlockedException:
                raise
            except Exception as err:
                logger.warning(f"⚠️ 检查购买按钮失败: {err}")
                outcomes[promotion.title] = "failed"
                self._emit_game_result(promotion.title, "failed")
                continue

            # 3. 获取按钮信息
            btn_text = await _await_with_cleanup(
                purchase_btn.text_content(timeout=5000),
                timeout=6,
            )
            if not btn_text: btn_text = ""
            btn_text = btn_text.strip()
            btn_text_upper = btn_text.upper()
            is_disabled = await _await_with_cleanup(
                purchase_btn.is_disabled(timeout=5000),
                timeout=6,
            )

            # 4. 打印按钮状态（关键信息）
            logger.info(f"📋 按钮状态: '{btn_text}' | 禁用: {is_disabled}")

            # 5. 根据状态判断
            if any(s in btn_text_upper for s in ["IN LIBRARY", "OWNED"]):
                logger.success(f"✅ 游戏已在库中")
                outcomes[promotion.title] = "owned"
                self._emit_game_result(promotion.title, "owned")
                continue

            if any(s in btn_text_upper for s in ["UNAVAILABLE", "COMING SOON"]):
                logger.warning(f"⚠️ 当前不可领取: {btn_text}")
                outcomes[promotion.title] = "failed"
                self._emit_game_result(promotion.title, "failed")
                continue

            if "CART" in btn_text_upper:
                logger.info(f"🛒 加入购物车")
                await self._click_product_page_cta(page, expect_checkout=False)
                has_pending_cart_items = True
                outcomes[promotion.title] = "cart"
                continue

            # 6. 尝试领取
            # 单个游戏的结账/验证码失败不应中断整轮任务；记录失败后继续处理后续游戏。
            try:
                # AgentV 必须在点击前创建：它在构造时注册 getcaptcha 响应监听，
                # 商品页 hCaptcha 的 payload 若早于监听器到达就再也拿不到。
                cta_agent = AgentV(page=page, agent_config=settings)
                for cta_attempt in range(2):
                    try:
                        await self._click_product_page_cta(
                            page, expect_checkout=True, agent=cta_agent
                        )
                        surface = await self._wait_for_checkout_surface(
                            page, timeout_ms=60000, agent=cta_agent
                        )
                        if surface == "account_confirmed":
                            raise AccountConfirmationRequired("account confirmed after cta")
                        break
                    except AccountConfirmationRequired:
                        if cta_attempt:
                            raise RuntimeError("account confirmation repeated after re-click")
                        logger.info("账号已确认，回到商品页重新点击")
                        await _goto_or_raise(page, url, timeout=30000)
                        await page.wait_for_timeout(3000)
                logger.info(f"✅ 商品页进入结账状态: {surface}")

                # 点击后，转入即时结账流程
                checkout_success = await self._handle_instant_checkout(
                    page,
                    url,
                    promotion.namespace,
                )
            except Exception as err:
                if isinstance(err, PageNavigationTimeout):
                    raise
                if _is_driver_disconnect_error(err):
                    raise RuntimeError(f"driver checkout failed: {err}") from err
                # CTA 已经派发但结账 surface 没出现时，最后做一次受控的
                # durable-state 复核，避免把已入库订单误报为失败；不会再次
                # 点击，也不会触发新的 WARP/账号切换。
                try:
                    if await self._confirm_checkout_success(
                        page,
                        url,
                        promotion.namespace,
                        check_order_history=True,
                        allow_page_reload=True,
                    ):
                        outcomes[promotion.title] = "claimed"
                        self._emit_game_result(promotion.title, "claimed")
                        logger.success("🎉 领取成功：结账 surface 缺失但持久状态已确认")
                        continue
                except PageNavigationTimeout:
                    raise
                except Exception as verify_error:
                    logger.debug(f"checkout durable-state recovery skipped: {verify_error}")
                logger.warning(f"⚠️ 游戏领取失败，继续处理其他周免游戏: {promotion.title} - {err}")
                status = "deferred" if "provider_timeout" in str(err) else "unconfirmed"
                outcomes[promotion.title] = status
                self._emit_game_result(promotion.title, status)
                continue

            if checkout_success:
                outcomes[promotion.title] = "claimed"
                self._emit_game_result(promotion.title, "claimed")
            else:
                outcomes[promotion.title] = "unconfirmed"
                self._emit_game_result(promotion.title, "unconfirmed")
            # ------------------------------------------------------------

        return has_pending_cart_items, outcomes

    async def _empty_cart(self, page: Page, wait_rerender: int = 30) -> bool | None:
        has_paid_free = False
        try:
            cards = await page.query_selector_all("//div[@data-testid='offer-card-layout-wrapper']")
            for card in cards:
                is_free = await card.query_selector("//span[text()='Free']")
                if not is_free:
                    has_paid_free = True
                    wishlist_btn = await card.query_selector(
                        "//button//span[text()='Move to wishlist']"
                    )
                    await wishlist_btn.click()

            if has_paid_free and wait_rerender:
                wait_rerender -= 1
                await page.wait_for_timeout(2000)
                return await self._empty_cart(page, wait_rerender)
            return True
        except TimeoutError as err:
            logger.warning(f"清空购物车失败: {err}")
            return False

    async def _purchase_free_game(self, max_attempts: int = 2) -> bool:
        last_error: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            await _goto_or_raise(self.page, URL_CART, timeout=30000)
            logger.debug("Move ALL paid games from the shopping cart out")
            await self._empty_cart(self.page)

            agent = AgentV(page=self.page, agent_config=settings)
            try:
                await self.page.click("//button//span[text()='Check Out']")
                await self._agree_license(self.page)
                logger.debug("Move to webPurchaseContainer iframe")
                wpc, payment_btn = await self._active_purchase_container(self.page)
                logger.debug("Click payment button")
                await self._uk_confirm_order(wpc)
                if await payment_btn.is_visible():
                    await payment_btn.click(force=True)
                await agent.wait_for_challenge()
                await self.page.wait_for_url(f"{URL_CART_SUCCESS}**", timeout=30000)
                return True
            except Exception as err:
                last_error = err
                if _is_driver_disconnect_error(err):
                    raise RuntimeError(f"driver cart checkout failed: {err}") from err
                if self.page.url.startswith(URL_CART_SUCCESS):
                    return True
                logger.warning(f"⚠️ 购物车结账失败 [{attempt}/{max_attempts}]: {err}")
                if attempt < max_attempts:
                    await self.page.reload()

        if last_error and (
            "captcha" in str(last_error).lower() or "challenge" in str(last_error).lower()
        ):
            raise RuntimeError(f"captcha cart checkout failed: {last_error}")
        return False

    @retry(retry=retry_if_exception_type(TimeoutError), stop=stop_after_attempt(2), reraise=True)
    async def collect_weekly_games(self, promotions: List[PromotionGame]):
        has_cart_items, outcomes = await self.add_promotion_to_cart(self.page, promotions)

        if has_cart_items:
            cart_success = await self._purchase_free_game()
            cart_promotions = [p for p in promotions if outcomes.get(p.title) == "cart"]
            if cart_success:
                for promotion in cart_promotions:
                    outcomes[promotion.title] = "claimed"
                    self._emit_game_result(promotion.title, "claimed")
                logger.success("🎉 购物车游戏领取成功")
            else:
                for promotion in cart_promotions:
                    outcomes[promotion.title] = "failed"
                    self._emit_game_result(promotion.title, "failed")
                logger.error("❌ 购物车游戏领取失败")

        failed = [
            title
            for title, status in outcomes.items()
            if status in {"failed", "deferred", "unconfirmed"}
        ]
        if failed:
            raise RuntimeError(f"以下游戏未能确认领取成功: {', '.join(failed)}")

        logger.success("🎉 任务完成（已领取或已在库中）")
