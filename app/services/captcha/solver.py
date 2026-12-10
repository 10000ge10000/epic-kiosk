# -*- coding: utf-8 -*-
"""Captcha solver strategy layer."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

import requests
from hcaptcha_challenger.agent import AgentV
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger
from playwright.async_api import Page


async def select_visible_challenge_frame(page: Any) -> Any | None:
    """在多个 hCaptcha challenge frame 中选出当前真正显示在页面上的那个。

    Epic 登录会先后挂上 email_exists_prod 与 login_prod 两个 challenge iframe。
    旧 iframe 被父页面隐藏后，其内部 DOM 依然"可见"，库的
    get_challenge_frame_locator 按内部可见性挑选，总会选中旧 frame：
    截图喂给模型的是旧图、提交按钮点在隐藏 frame 上，可见挑战永远不被提交，
    最终 35s 等不到响应而判 captcha_manual_required。
    这里改按 iframe 元素在主页面上的可见性与面积来选，同面积取后挂载的。
    """
    best = None
    best_area = 0.0
    for frame in list(getattr(page, "frames", []) or []):
        url = getattr(frame, "url", "") or ""
        if "hcaptcha.com" not in url or "frame=challenge" not in url:
            continue
        try:
            element = await frame.frame_element()
            if not await element.is_visible():
                continue
            box = await element.bounding_box()
        except Exception:
            continue
        if not box:
            continue
        area = float(box.get("width", 0)) * float(box.get("height", 0))
        if area > 10000 and area >= best_area:
            best, best_area = frame, area
    return best


def _captcha_stage(page: Any) -> str:
    url = str(getattr(page, "url", "") or "").lower()
    if "/checkout" in url or "/purchase" in url:
        return "checkout"
    if "store.epicgames.com" in url:
        return "store"
    if "epicgames.com/id/" in url or "/account/" in url:
        return "login"
    return "other"


def _log_captcha_round(agent: Any, result: str) -> None:
    """每轮一行结构化日志，供按题型/阶段统计通过率（模型评估的数据基础）。"""
    import os

    was_escalated = False
    try:
        import settings as app_settings

        # 先取本轮作答时的状态，再按结果更新：答错/超时则升级，通过则复位。
        was_escalated = app_settings.captcha_escalated()
        if result in ("fail", "timeout", "exec_timeout", "exec_error"):
            app_settings.escalate_captcha_model()
        elif result == "pass":
            app_settings.reset_captcha_escalation()
    except Exception:
        pass

    challenge_type = getattr(agent, "_last_challenge_type", None)
    type_name = getattr(challenge_type, "value", None) or str(challenge_type or "unknown")
    if was_escalated:
        model = os.getenv("CAPTCHA_SECONDARY_MODEL") or "secondary"
    else:
        model = os.getenv("CAPTCHA_PRIMARY_MODEL") or os.getenv("CAPTCHA_MODEL") or "unknown"
    logger.info(
        f"captcha_round result={result} type={type_name} "
        f"stage={_captcha_stage(getattr(agent, 'page', None))} model={model}"
    )


def _apply_agentv_patch() -> None:
    try:
        from contextlib import suppress
        from hcaptcha_challenger.agent.challenger import AgentV, ChallengeSignal
        from hcaptcha_challenger.models import RequestType, ChallengeTypeEnum

        if getattr(AgentV, "_kiosk_patched", False):
            return

        orig_init = AgentV.__init__

        def patched_init(self, page, agent_config):
            orig_init(self, page, agent_config)
            # 优化等待 /checkcaptcha/ 结果的超时至 35 秒，避免多图题型超时
            if hasattr(self, "config"):
                self.config.RESPONSE_TIMEOUT = 35.0
                self.config.EXECUTION_TIMEOUT = min(float(getattr(self.config, "EXECUTION_TIMEOUT", 60.0)), 60.0)
            self._total_challenge_rounds = 0
            self._solve_attempt_count = 0
            import os
            os.environ["HCAPTCHA_SOLVE_MAX_ATTEMPTS"] = "15"

        async def _is_challenge_active(page: Any) -> bool:
            """精准检查页面内是否仍有可见且处于活动状态的 hCaptcha 挑战弹窗。"""
            try:
                for fr in getattr(page, "frames", []):
                    if fr == getattr(page, "main_frame", None):
                        continue
                    url = (getattr(fr, "url", None) or "").lower()
                    # 必须严格限制为 challenge frame，严禁将 checkbox frame 误判为 challenge
                    if "hcaptcha.com" not in url or "frame=challenge" not in url:
                        continue
                    # 被父页面隐藏的旧 challenge iframe 内部仍"可见"，必须先确认
                    # iframe 元素本身在页面上可见，否则会永远判定挑战仍在进行。
                    try:
                        element = await fr.frame_element()
                        if not await element.is_visible():
                            continue
                    except Exception:
                        continue
                    with suppress(Exception):
                        modal = fr.locator(
                            "div.challenge-view, div.interface-challenge, div.challenge-container, "
                            "div.challenge-modal, div.button-submit, [aria-label*='Verify']"
                        ).first
                        if await modal.is_visible(timeout=200):
                            box = await modal.bounding_box()
                            if box and box["width"] > 100 and box["height"] > 100:
                                return True

                # 检查父级容器中是否挂载着可见的 challenge iframe
                all_containers = [page] + [
                    f for f in getattr(page, "frames", []) if f != getattr(page, "main_frame", None)
                ]
                for c in all_containers:
                    with suppress(Exception):
                        chal = c.locator(
                            "iframe[title*='hCaptcha challenge'], iframe[src*='frame=challenge']"
                        ).first
                        if chal and hasattr(chal, "is_visible") and await chal.is_visible(timeout=150):
                            box = await chal.bounding_box()
                            if box and box["width"] > 100 and box["height"] > 100:
                                return True
            except Exception:
                pass
            return False

        async def patched_review(self) -> RequestType | ChallengeTypeEnum:
            result = await _review_impl(self)
            self._last_challenge_type = result
            return result

        async def _review_impl(self) -> RequestType | ChallengeTypeEnum:
            """缩短等待 payload 超时，快速回退到纯视觉识别，防止干等 90s。"""
            try:
                self._captcha_payload = await asyncio.wait_for(
                    self._captcha_payload_queue.get(), timeout=3.0
                )
                await self.page.wait_for_timeout(300)
            except asyncio.TimeoutError:
                logger.debug("等待 hCaptcha payload 达到 3s 上限，快速回退到纯视觉识别")
                self._captcha_payload = None

            self.robotic_arm.signal_crumb_count = None
            self.robotic_arm.captcha_payload = None
            if not self._captcha_payload:
                return await self.robotic_arm.check_challenge_type()

            try:
                request_type = self._captcha_payload.request_type
                tasklist = self._captcha_payload.tasklist
                tasklist_length = len(tasklist)
                self.robotic_arm.captcha_payload = self._captcha_payload

                # 优先根据题目语义特征识别拖拽题，防止 hCaptcha 将拖拽题标注为 IMAGE_LABEL_AREA_SELECT 导致调用错误的推理器
                question_text = ""
                if hasattr(self._captcha_payload, "get_requester_question"):
                    question_text = (self._captcha_payload.get_requester_question() or "").lower()
                if not question_text and hasattr(self._captcha_payload, "requester_question") and self._captcha_payload.requester_question:
                    rq = self._captcha_payload.requester_question
                    question_text = (getattr(rq, "en", None) or str(rq)).lower()
                if not question_text and hasattr(self._captcha_payload, "requester_question_example") and self._captcha_payload.requester_question_example:
                    question_text = str(self._captcha_payload.requester_question_example).lower()

                drag_keywords = ["drag", "outline", "move", "slide", "put", "place", "fit", "slot", "drop", "position"]
                if any(kw in question_text for kw in drag_keywords):
                    logger.info(f"🎯 题目包含拖拽关键字 ({question_text[:40]!r})，强制识别为拖拽题")
                    self.robotic_arm.signal_crumb_count = tasklist_length
                    return ChallengeTypeEnum.IMAGE_DRAG_SINGLE

                match request_type:
                    case RequestType.IMAGE_LABEL_BINARY:
                        self.robotic_arm.signal_crumb_count = int(tasklist_length / 9)
                        return RequestType.IMAGE_LABEL_BINARY
                    case RequestType.IMAGE_LABEL_AREA_SELECT:
                        # 避免 tasklist_length 误将单页题目判为多页导致重复反向点击已选目标
                        self.robotic_arm.signal_crumb_count = None
                        max_shapes = self._captcha_payload.request_config.max_shapes_per_image
                        if not isinstance(max_shapes, int):
                            return await self.robotic_arm.check_challenge_type()
                        return (
                            ChallengeTypeEnum.IMAGE_LABEL_SINGLE_SELECT
                            if max_shapes == 1
                            else ChallengeTypeEnum.IMAGE_LABEL_MULTI_SELECT
                        )
                    case RequestType.IMAGE_DRAG_DROP:
                        self.robotic_arm.signal_crumb_count = tasklist_length
                        return (
                            ChallengeTypeEnum.IMAGE_DRAG_SINGLE
                            if len(tasklist[0].entities) == 1
                            else ChallengeTypeEnum.IMAGE_DRAG_MULTI
                        )
                logger.warning(f"Unknown request_type: {request_type=}")
            except Exception as err:
                logger.error(f"解析 challenge payload 异常: {err}")

            return await self.robotic_arm.check_challenge_type()

        def _consume_pass_response(agent_self: Any) -> Any | None:
            while not agent_self._captcha_response_queue.empty():
                cr = agent_self._captcha_response_queue.get_nowait()
                if cr and getattr(cr, "is_pass", False):
                    return cr
            return None

        async def patched_wait_for_challenge(self, reset_rounds: bool = True) -> ChallengeSignal:
            """增强版挑战等待流程：双轨检测队列响应与弹窗关闭状态，彻底杜绝死锁。"""
            if reset_rounds or not hasattr(self, "_total_challenge_rounds"):
                self._total_challenge_rounds = 0
                self._solve_attempt_count = 0
            if getattr(self, "_solve_attempt_count", 0) >= 10:
                self._solve_attempt_count = 0
            self._total_challenge_rounds += 1

            if self._total_challenge_rounds > 4:
                logger.warning(f"⚠️ hCaptcha 超过最大允许轮数 ({self._total_challenge_rounds}>4)，检查弹窗状态")
                if not await _is_challenge_active(self.page):
                    logger.success("✅ 虽然达到轮数上限但挑战弹窗已闭合，判定挑战通过")
                    return ChallengeSignal.SUCCESS
                return ChallengeSignal.FAILURE

            # 1. 如果响应队列为空，执行答题流程
            try:
                if self._captcha_response_queue.empty():
                    exec_timeout = min(float(self.config.EXECUTION_TIMEOUT), 120.0)
                    await asyncio.wait_for(self._solve_captcha(), timeout=exec_timeout)
            except asyncio.TimeoutError:
                passed_cr = _consume_pass_response(self)
                if passed_cr is not None:
                    logger.success("✅ 执行超时但响应队列已确认 pass=True，判定挑战通过")
                    _log_captcha_round(self, "pass")
                    self._cache_validated_captcha_response(passed_cr)
                    return ChallengeSignal.SUCCESS
                logger.error(f"Challenge execution timed out ({self.config.EXECUTION_TIMEOUT}s)")
                _log_captcha_round(self, "exec_timeout")
                if not await _is_challenge_active(self.page):
                    logger.warning("⚠️ 超时后弹窗已关闭但未收到 pass 响应，拒绝误判为成功")
                return ChallengeSignal.EXECUTION_TIMEOUT
            except Exception as err:
                passed_cr = _consume_pass_response(self)
                if passed_cr is not None:
                    logger.success("✅ 执行异常但响应队列已确认 pass=True，判定挑战通过")
                    _log_captcha_round(self, "pass")
                    self._cache_validated_captcha_response(passed_cr)
                    return ChallengeSignal.SUCCESS
                logger.error(f"Challenge execution failed: {err}")
                _log_captcha_round(self, "exec_error")
                if not await _is_challenge_active(self.page):
                    logger.warning("⚠️ 异常后弹窗已关闭但未收到 pass 响应，拒绝误判为成功")
                return ChallengeSignal.FAILURE

            arm = getattr(self, "robotic_arm", None)
            if getattr(arm, "_kiosk_skipped", False):
                arm._kiosk_skipped = False
                _log_captcha_round(self, "skip")
                await self.page.wait_for_timeout(1500)
                return await self.wait_for_challenge(reset_rounds=False)

            # 2. 检查结果：双轨并行轮询（响应队列 vs 弹窗关闭状态）
            logger.debug("开始检测验证码响应与弹窗状态...")
            response_timeout = min(float(self.config.RESPONSE_TIMEOUT), 35.0)
            deadline = asyncio.get_running_loop().time() + response_timeout

            while asyncio.get_running_loop().time() < deadline:
                # 优先检查响应队列
                if not self._captcha_response_queue.empty():
                    cr = self._captcha_response_queue.get_nowait()
                    if cr and cr.is_pass:
                        logger.success("✅ hCaptcha 挑战成功 (队列响应确认 pass=True)")
                        _log_captcha_round(self, "pass")
                        self._cache_validated_captcha_response(cr)
                        return ChallengeSignal.SUCCESS
                    else:
                        # 响应显示未通过，核验弹窗是否仍在
                        await asyncio.sleep(0.5)
                        if not await _is_challenge_active(self.page):
                            logger.success("✅ 响应未标 pass 但挑战弹窗已闭合，判定挑战通过")
                            _log_captcha_round(self, "pass")
                            return ChallengeSignal.SUCCESS
                        if self.config.RETRY_ON_FAILURE and self._total_challenge_rounds < 4:
                            logger.warning("hCaptcha 挑战未通过，尝试下一轮策略...")
                            _log_captcha_round(self, "fail")
                            await self.page.wait_for_timeout(1000)
                            return await self.wait_for_challenge(reset_rounds=False)
                        _log_captcha_round(self, "fail")
                        return ChallengeSignal.FAILURE

                # 弹窗已闭合检查
                if not await _is_challenge_active(self.page):
                    # 等待最多 2.0s 优先消费正在路上的 /checkcaptcha/ 响应，
                    # 避免旧响应残留在队列中污染下一轮，或误将切题瞬间的隐藏判为通过。
                    for _ in range(4):
                        await asyncio.sleep(0.5)
                        if not self._captcha_response_queue.empty():
                            break
                        if await _is_challenge_active(self.page):
                            break
                    if not self._captcha_response_queue.empty():
                        continue
                    if not await _is_challenge_active(self.page):
                        logger.success("✅ 检测到验证码挑战弹窗已关闭，判定挑战成功放行！")
                        _log_captcha_round(self, "pass")
                        return ChallengeSignal.SUCCESS

                await asyncio.sleep(0.5)

            # 超时兜底：如果此时弹窗已闭合，判定为成功
            if not await _is_challenge_active(self.page):
                logger.success("✅ 等待响应超时但挑战弹窗已关闭，判定挑战成功放行")
                _log_captcha_round(self, "pass")
                return ChallengeSignal.SUCCESS

            logger.error(f"等待验证码响应超时 ({response_timeout}s)")
            _log_captcha_round(self, "timeout")
            return ChallengeSignal.EXECUTION_TIMEOUT

        # 深度增强：修复 RoboticArm 提交按钮点击缺陷与抛出 ValueError 导致 refresh_challenge 的致命 Bug
        from hcaptcha_challenger.agent.challenger import RoboticArm

        def _note_skip(arm: Any, btn_label: str) -> bool:
            # 点到的是 Skip 时 hCaptcha 只是换了一道新题，没有提交任何答案，不会有 /checkcaptcha/ 响应；
            # 若当作提交完成去等响应，只会空等到超时。标记后由 wait_for_challenge 立即重解新题。
            if btn_label == "skip":
                arm._kiosk_skipped = True
                logger.warning("⚠️ 本题没有可执行的作答，已点 Skip 换题，下一轮重新求解")
                return True
            return False

        async def _robust_click_submit(frame_challenge: Any, arm: Any) -> tuple[bool, str]:
            submit_selectors = [
                "//div[contains(@class, 'button-submit')]",
                "//button[contains(@class, 'button-submit')]",
                "div.button-submit",
                ".button-submit",
                "[aria-label*='Verify' i]",
                "[aria-label*='Next' i]",
                "[aria-label*='Submit' i]",
                "[aria-label*='Skip' i]",
                "//div[contains(@class, 'submit') and contains(@class, 'button')]",
                "//div[@class='button-submit button']",
                ".challenge-controls .button-submit",
                ".challenge-controls button",
                ".challenge-controls div[role='button']",
            ]
            for sel in submit_selectors:
                try:
                    btn = frame_challenge.locator(sel).first
                    if await btn.is_visible(timeout=500):
                        text = (await btn.text_content() or "").strip()
                        aria = (await btn.get_attribute("aria-label") or "").strip()
                        btn_label = (text or aria).lower()
                        logger.info(f"🎯 尝试提交/下一步按钮: selector={sel!r}, label={btn_label!r}")
                        clicked = False
                        # 优先使用 force=True 的 Playwright 原生物理点击
                        try:
                            await btn.click(timeout=1000, force=True)
                            clicked = True
                        except Exception:
                            try:
                                await arm.click_by_mouse(btn)
                                clicked = True
                            except Exception:
                                try:
                                    await btn.dispatch_event("click")
                                    clicked = True
                                except Exception:
                                    pass
                        if clicked:
                            logger.info(f"✅ 成功点击提交/下一步按钮: label={btn_label!r}")
                            return True, btn_label
                except Exception:
                    continue
            logger.warning("⚠️ 未能找到任何可见的 hCaptcha 提交/下一步按钮")
            return False, ""

        orig_click_by_mouse = RoboticArm.click_by_mouse
        async def patched_click_by_mouse(self, locator: Any):
            try:
                bbox = await locator.bounding_box()
                if bbox:
                    center_x = bbox['x'] + bbox['width'] / 2
                    center_y = bbox['y'] + bbox['height'] / 2
                    await self.page.mouse.move(center_x, center_y)
                    await self.page.mouse.click(center_x, center_y, delay=150)
                    return
            except Exception:
                pass
            with suppress(Exception):
                await locator.click(timeout=1000, force=True)

        def _map_point_to_page(pt_x: float, pt_y: float, bbox: dict) -> tuple[float, float]:
            """智能自适应坐标映射：将模型在 1000x1000 spatial_helper 网格图上的像素坐标精准换算至浏览器视口绝对坐标。
            
            经过对 matplotlib 绘图参数 (figsize=10x10, tight_layout) 的实测与几何验证：
            网格内容区 (Axes) 在 1000x1000 画布中的像素边界为：
            - X 轴内容区: [98.1, 921.0] 对应 challenge_view 的横向 [0, bbox.width]
            - Y 轴内容区: [36.3, 941.5] 对应 challenge_view 的纵向 [0, bbox.height]
            """
            bx = float(bbox.get('x', 390.0))
            by = float(bbox.get('y', 93.5))
            bw = float(bbox.get('width', 500.0))
            bh = float(bbox.get('height', 470.0))

            # 1. 计算在 1000x1000 图中相对于 Axes 内容区的归一化相对比例 [0.0, 1.0]
            norm_x = (float(pt_x) - 98.1) / (921.0 - 98.1)
            norm_y = (float(pt_y) - 36.3) / (941.5 - 36.3)

            # 2. 内边距钳制保护 (限制在 [0.03, 0.97]，防止点击到组件边缘或弹窗外)
            clamped_norm_x = max(0.03, min(0.97, norm_x))
            clamped_norm_y = max(0.03, min(0.97, norm_y))

            # 3. 映射到页面绝对坐标
            page_x = bx + clamped_norm_x * bw
            page_y = by + clamped_norm_y * bh
            return round(page_x, 1), round(page_y, 1)

        orig_select = RoboticArm.challenge_image_label_select
        async def patched_challenge_image_label_select(self, job_type: ChallengeTypeEnum):
            frame_challenge = await self.get_challenge_frame_locator()
            crumb_count = await self.check_crumb_count()
            cache_key = self.config.create_cache_key(self.captcha_payload)

            for cid in range(crumb_count):
                with suppress(Exception):
                    await self._wait_for_all_loaders_complete()
                for _ in range(25):
                    with suppress(Exception):
                        loader = frame_challenge.locator("//div[contains(@class, 'loading')] | //div[contains(@class, 'spinner')] | //div[@class='loading-indicator']").first
                        if await loader.is_visible(timeout=100):
                            await self.page.wait_for_timeout(300)
                            continue
                    break
                await self.page.wait_for_timeout(max(1000, self.config.WAIT_FOR_CHALLENGE_VIEW_TO_RENDER_MS))
                raw, projection = await self._capture_spatial_mapping(frame_challenge, cache_key, cid)
                challenge_view = frame_challenge.locator("(//div[contains(@class, 'challenge-view') or contains(@class, 'interface-wrapper')])[1]")
                bbox = await challenge_view.bounding_box() or {"x": 390.0, "y": 93.5, "width": 500.0, "height": 470.0}

                user_prompt = self._match_user_prompt(job_type)
                response = await self._spatial_point_reasoner(
                    challenge_screenshot=raw,
                    grid_divisions=projection,
                    auxiliary_information=user_prompt,
                )
                logger.debug(f'[{cid+1}/{crumb_count}]ToolInvokeMessage: {response.log_message}')
                self._spatial_point_reasoner.cache_response(
                    path=cache_key.joinpath(f"{cache_key.name}_{cid}_model_answer.json")
                )
                paths = getattr(response, "paths", [])
                points = getattr(response, "points", [])

                executed_action = False
                if paths:
                    logger.info(f"🔄 模型返回拖拽路径 ({len(paths)} 条)，自适应执行拖拽操作")
                    for path in paths:
                        if isinstance(path, dict):
                            sp = path.get("start_point", {})
                            ep = path.get("end_point", {})
                            sx, sy = sp.get("x", 0), sp.get("y", 0)
                            ex, ey = ep.get("x", 0), ep.get("y", 0)
                        else:
                            sx, sy = path.start_point.x, path.start_point.y
                            ex, ey = path.end_point.x, path.end_point.y
                        mapped_sx, mapped_sy = _map_point_to_page(sx, sy, bbox)
                        mapped_ex, mapped_ey = _map_point_to_page(ex, ey, bbox)
                        from hcaptcha_challenger.models import SpatialPath, PointCoordinate
                        mapped_path = SpatialPath(
                            start_point=PointCoordinate(x=int(mapped_sx), y=int(mapped_sy)),
                            end_point=PointCoordinate(x=int(mapped_ex), y=int(mapped_ey)),
                        )
                        await self._perform_drag_drop(mapped_path)
                        executed_action = True

                if points:
                    for point in points:
                        if isinstance(point, dict):
                            px, py = point.get("x", 0), point.get("y", 0)
                        else:
                            px, py = point.x, point.y
                        target_x, target_y = _map_point_to_page(px, py, bbox)
                        logger.info(f"🎯 [hCaptcha精准点击] 原始坐标({px}, {py}) -> 页面绝对坐标({target_x:.1f}, {target_y:.1f})")
                        await self.page.mouse.click(target_x, target_y, delay=120)
                        await self.page.wait_for_timeout(250)
                        executed_action = True

                if executed_action:
                    with suppress(Exception):
                        _, btn_label = await _robust_click_submit(frame_challenge, self)
                        if _note_skip(self, btn_label):
                            break
                        if not await _is_challenge_active(self.page) or "verify" in btn_label or "submit" in btn_label or ("next" not in btn_label and btn_label):
                            logger.info(f"✅ 点选挑战提交完成 (按钮={btn_label!r})，结束多轮 crumb 循环")
                            break
                else:
                    logger.warning("⚠️ 模型未返回有效 points 或 paths，尝试直接提交")
                    with suppress(Exception):
                        _, btn_label = await _robust_click_submit(frame_challenge, self)
                        if _note_skip(self, btn_label):
                            break
                        if not await _is_challenge_active(self.page) or "verify" in btn_label or "submit" in btn_label or ("next" not in btn_label and btn_label):
                            logger.info(f"✅ 点选挑战提交完成 (按钮={btn_label!r})，结束多轮 crumb 循环")
                            break

        orig_binary = RoboticArm.challenge_image_label_binary
        async def patched_challenge_image_label_binary(self):
            frame_challenge = await self.get_challenge_frame_locator()
            crumb_count = await self.check_crumb_count()
            cache_key = self.config.create_cache_key(self.captcha_payload)

            for cid in range(crumb_count):
                await self._wait_for_all_loaders_complete()
                challenge_view = frame_challenge.locator("(//div[contains(@class, 'challenge-view') or contains(@class, 'interface-wrapper')])[1]")
                challenge_screenshot = cache_key.joinpath(f"{cache_key.name}_{cid}_challenge_view.png")
                await challenge_view.screenshot(type="png", path=challenge_screenshot)

                response = await self._image_classifier(challenge_screenshot=challenge_screenshot)
                boolean_matrix = response.convert_box_to_boolean_matrix()
                logger.debug(f'[{cid+1}/{crumb_count}]ToolInvokeMessage: {response.log_message}')
                self._image_classifier.cache_response(
                    path=cache_key.joinpath(f"{cache_key.name}_{cid}_model_answer.json")
                )

                positive_cases = 0
                xpath_task_image = "//div[@class='task' and contains(@aria-label, '{index}')]"
                for i, should_be_clicked in enumerate(boolean_matrix):
                    if should_be_clicked:
                        task_image = frame_challenge.locator(xpath_task_image.format(index=i + 1))
                        await self.click_by_mouse(task_image)
                        positive_cases += 1
                    elif positive_cases == 0 and i == len(boolean_matrix) - 1:
                        task_image = frame_challenge.locator(xpath_task_image.format(index=1))
                        await self.click_by_mouse(task_image)

                with suppress(Exception):
                    _, btn_label = await _robust_click_submit(frame_challenge, self)
                    if _note_skip(self, btn_label):
                        break
                    if not await _is_challenge_active(self.page) or "verify" in btn_label or "submit" in btn_label or ("next" not in btn_label and btn_label):
                        logger.info(f"✅ 9宫格选图提交完成 (按钮={btn_label!r})，结束多轮 crumb 循环")
                        break

        orig_drag = RoboticArm.challenge_image_drag_drop
        async def patched_challenge_image_drag_drop(self, job_type: ChallengeTypeEnum):
            frame_challenge = await self.get_challenge_frame_locator()
            crumb_count = await self.check_crumb_count()
            cache_key = self.config.create_cache_key(self.captcha_payload)

            for cid in range(crumb_count):
                with suppress(Exception):
                    await self._wait_for_all_loaders_complete()
                for _ in range(25):
                    with suppress(Exception):
                        loader = frame_challenge.locator("//div[contains(@class, 'loading')] | //div[contains(@class, 'spinner')] | //div[@class='loading-indicator']").first
                        if await loader.is_visible(timeout=100):
                            await self.page.wait_for_timeout(300)
                            continue
                    break
                await self.page.wait_for_timeout(max(1000, self.config.WAIT_FOR_CHALLENGE_VIEW_TO_RENDER_MS))
                raw, projection = await self._capture_spatial_mapping(frame_challenge, cache_key, cid)
                challenge_view = frame_challenge.locator("(//div[contains(@class, 'challenge-view') or contains(@class, 'interface-wrapper')])[1]")
                bbox = await challenge_view.bounding_box() or {"x": 390.0, "y": 93.5, "width": 500.0, "height": 470.0}

                user_prompt = self._match_user_prompt(job_type)
                response = await self._spatial_path_reasoner(
                    challenge_screenshot=raw,
                    grid_divisions=projection,
                    auxiliary_information=user_prompt,
                )
                logger.debug(f'[{cid+1}/{crumb_count}]ToolInvokeMessage: {response.log_message}')
                self._spatial_path_reasoner.cache_response(
                    path=cache_key.joinpath(f"{cache_key.name}_{cid}_model_answer.json")
                )

                paths = getattr(response, "paths", [])
                points = getattr(response, "points", [])
                executed_action = False

                if paths:
                    for path in paths:
                        if isinstance(path, dict):
                            sp = path.get("start_point", {})
                            ep = path.get("end_point", {})
                            sx, sy = sp.get("x", 0), sp.get("y", 0)
                            ex, ey = ep.get("x", 0), ep.get("y", 0)
                        else:
                            sx, sy = path.start_point.x, path.start_point.y
                            ex, ey = path.end_point.x, path.end_point.y
                        mapped_sx, mapped_sy = _map_point_to_page(sx, sy, bbox)
                        mapped_ex, mapped_ey = _map_point_to_page(ex, ey, bbox)
                        from hcaptcha_challenger.models import SpatialPath, PointCoordinate
                        mapped_path = SpatialPath(
                            start_point=PointCoordinate(x=int(mapped_sx), y=int(mapped_sy)),
                            end_point=PointCoordinate(x=int(mapped_ex), y=int(mapped_ey)),
                        )
                        await self._perform_drag_drop(mapped_path)
                        executed_action = True

                if points:
                    logger.info(f"🔄 拖拽题检测到模型返回点击坐标 ({len(points)} 个)，自适应执行点击操作")
                    for point in points:
                        if isinstance(point, dict):
                            px, py = point.get("x", 0), point.get("y", 0)
                        else:
                            px, py = point.x, point.y
                        target_x, target_y = _map_point_to_page(px, py, bbox)
                        logger.info(f"🎯 [hCaptcha精准点击] 原始坐标({px}, {py}) -> 页面绝对坐标({target_x:.1f}, {target_y:.1f})")
                        await self.page.mouse.click(target_x, target_y, delay=180)
                        await self.page.wait_for_timeout(500)
                        executed_action = True

                if executed_action:
                    with suppress(Exception):
                        _, btn_label = await _robust_click_submit(frame_challenge, self)
                        if _note_skip(self, btn_label):
                            break
                        if not await _is_challenge_active(self.page) or "verify" in btn_label or "submit" in btn_label or ("next" not in btn_label and btn_label):
                            logger.info(f"✅ 拖拽挑战提交完成 (按钮={btn_label!r})，结束多轮 crumb 循环")
                            break
                else:
                    logger.warning("⚠️ 模型未返回有效 points 或 paths，尝试直接提交")
                    with suppress(Exception):
                        _, btn_label = await _robust_click_submit(frame_challenge, self)
                        if _note_skip(self, btn_label):
                            break
                        if not await _is_challenge_active(self.page) or "verify" in btn_label or "submit" in btn_label or ("next" not in btn_label and btn_label):
                            logger.info(f"✅ 拖拽挑战提交完成 (按钮={btn_label!r})，结束多轮 crumb 循环")
                            break

        def patched_match_user_prompt(self, job_type: ChallengeTypeEnum) -> str:
            challenge_prompt = ""
            if self.captcha_payload:
                with suppress(Exception):
                    challenge_prompt = self.captcha_payload.get_requester_question() or ""
            if not challenge_prompt and self._challenge_prompt:
                challenge_prompt = self._challenge_prompt

            skill_text = ""
            try:
                if challenge_prompt:
                    skill_text = self._skill_manager.get_skill(challenge_prompt, job_type)
            except Exception as e:
                logger.warning(f"Error while processing captcha payload: {e}")

            prompt_parts = []
            if challenge_prompt:
                prompt_parts.append(f"Task Instruction: {challenge_prompt}")
            if skill_text and not skill_text.startswith("JobType:"):
                prompt_parts.append(f"Domain Guidance:\n{skill_text}")
            prompt_parts.append(f"Current task type: {job_type.value}")
            return "\n\n".join(prompt_parts)

        import hcaptcha_challenger.models as h_models
        import hcaptcha_challenger.agent.challenger as h_challenger
        from pydantic import Field

        class PatchedImageAreaSelectChallenge(h_models.BaseModel):
            challenge_prompt: str
            points: list[h_models.PointCoordinate] = Field(default_factory=list)
            paths: list[h_models.SpatialPath] = Field(default_factory=list)

            @property
            def log_message(self) -> str:
                _coordinates = [{"x": i.x, "y": i.y} for i in (self.points or [])]
                bundle = {"Challenge Prompt": self.challenge_prompt, "Coordinates": str(_coordinates)}
                if self.paths:
                    bundle["Paths"] = [
                        {
                            "from": i.start_point.model_dump(mode='json'),
                            "to": i.end_point.model_dump(mode='json'),
                        }
                        for i in self.paths
                    ]
                return json.dumps(bundle, indent=2, ensure_ascii=False)

        class PatchedImageDragDropChallenge(h_models.BaseModel):
            challenge_prompt: str
            paths: list[h_models.SpatialPath] = Field(default_factory=list)
            points: list[h_models.PointCoordinate] = Field(default_factory=list)

            @property
            def log_message(self) -> str:
                _coordinates = [
                    {
                        "from": i.start_point.model_dump(mode='json'),
                        "to": i.end_point.model_dump(mode='json'),
                    }
                    for i in (self.paths or [])
                ]
                bundle = {"Challenge Prompt": self.challenge_prompt, "Coordinates": str(_coordinates)}
                if self.points:
                    bundle["Points"] = [{"x": i.x, "y": i.y} for i in self.points]
                return json.dumps(bundle, indent=2, ensure_ascii=False)

            def get_approximate_paths(self, bbox) -> list[h_models.SpatialPath]:
                if not self.paths:
                    return []
                if len(self.paths) > 1:
                    return self.paths
                path = self.paths[0]
                start_x, start_y = path.start_point.x, path.start_point.y
                if start_x > bbox["x"] + (bbox["width"] / 2) and start_y < bbox["y"] + (bbox["height"] / 2):
                    path.start_point.x = int(bbox["x"] + (bbox["width"] * 0.875))
                    path.start_point.y = int(bbox["y"] + (bbox["height"] * 0.393))
                return [path]

        h_models.ImageAreaSelectChallenge = PatchedImageAreaSelectChallenge
        h_models.ImageDragDropChallenge = PatchedImageDragDropChallenge
        h_challenger.ImageAreaSelectChallenge = PatchedImageAreaSelectChallenge
        h_challenger.ImageDragDropChallenge = PatchedImageDragDropChallenge

        async def patched_spatial_point_call(
            self,
            *,
            challenge_screenshot: Any,
            grid_divisions: Any,
            auxiliary_information: str | None = None,
            **kwargs,
        ):
            from pathlib import Path
            return await self._invoke_spatial(
                challenge_screenshot=Path(challenge_screenshot),
                grid_divisions=Path(grid_divisions),
                auxiliary_information=auxiliary_information,
                response_schema=PatchedImageAreaSelectChallenge,
                **kwargs,
            )

        async def patched_spatial_path_call(
            self,
            *,
            challenge_screenshot: Any,
            grid_divisions: Any,
            auxiliary_information: str | None = None,
            **kwargs,
        ):
            from pathlib import Path
            return await self._invoke_spatial(
                challenge_screenshot=Path(challenge_screenshot),
                grid_divisions=Path(grid_divisions),
                auxiliary_information=auxiliary_information,
                response_schema=PatchedImageDragDropChallenge,
                **kwargs,
            )

        from hcaptcha_challenger.agent.challenger import SpatialPointReasoner, SpatialPathReasoner
        SpatialPointReasoner.__call__ = patched_spatial_point_call
        SpatialPathReasoner.__call__ = patched_spatial_path_call

        orig_get_frame = RoboticArm.get_challenge_frame_locator

        async def patched_get_challenge_frame_locator(self):
            with suppress(Exception):
                frame = await select_visible_challenge_frame(self.page)
                if frame is not None:
                    return frame
            return await orig_get_frame(self)

        RoboticArm.get_challenge_frame_locator = patched_get_challenge_frame_locator
        RoboticArm.click_by_mouse = patched_click_by_mouse
        RoboticArm.challenge_image_label_select = patched_challenge_image_label_select
        RoboticArm.challenge_image_label_binary = patched_challenge_image_label_binary
        RoboticArm.challenge_image_drag_drop = patched_challenge_image_drag_drop
        RoboticArm._match_user_prompt = patched_match_user_prompt

        AgentV.__init__ = patched_init
        AgentV._review_challenge_type = patched_review
        AgentV.wait_for_challenge = patched_wait_for_challenge
        AgentV._kiosk_patched = True
        logger.debug("✅ 已成功挂载 AgentV 防卡死猴子补丁 (RESPONSE_TIMEOUT 优化)")
        logger.info("✅ 已成功挂载 AgentV 深度防死锁/双轨判定猴子补丁 (含 RoboticArm 提交强化与 Schema 容错)")
    except Exception as e:
        logger.warning(f"挂载 AgentV 猴子补丁失败: {e}")


_apply_agentv_patch()


class CaptchaSolveStatus(str, Enum):
    SUCCESS = "success"
    RETRY = "retry"
    TIMEOUT = "timeout"
    FAILED = "failed"
    MANUAL_REQUIRED = "manual_required"
    DISABLED = "disabled"


@dataclass(slots=True)
class CaptchaSolveResult:
    status: CaptchaSolveStatus
    signal: str | None = None
    message: str = ""
    token: str | None = None
    provider: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == CaptchaSolveStatus.SUCCESS


class CaptchaSolver(Protocol):
    async def solve(self) -> CaptchaSolveResult:
        ...


class HCaptchaChallengerSolver:
    """Minimal hcaptcha-challenger provider wrapper."""

    def __init__(self, agent: AgentV):
        self.agent = agent

    async def solve(self) -> CaptchaSolveResult:
        try:
            signal = await self.agent.wait_for_challenge()
        except TimeoutError as exc:
            logger.warning(f"Captcha solver timeout: {exc}")
            return CaptchaSolveResult(CaptchaSolveStatus.TIMEOUT, message=str(exc))
        except Exception as exc:
            logger.warning(f"Captcha solver exception: {exc}")
            return CaptchaSolveResult(CaptchaSolveStatus.FAILED, message=str(exc))

        signal_value = getattr(signal, "value", str(signal))
        if signal == ChallengeSignal.SUCCESS:
            return CaptchaSolveResult(CaptchaSolveStatus.SUCCESS, signal_value)
        if signal in {ChallengeSignal.RETRY, ChallengeSignal.START}:
            return CaptchaSolveResult(CaptchaSolveStatus.RETRY, signal_value)
        if signal in {ChallengeSignal.EXECUTION_TIMEOUT, ChallengeSignal.RESPONSE_TIMEOUT}:
            return CaptchaSolveResult(CaptchaSolveStatus.TIMEOUT, signal_value)
        return CaptchaSolveResult(CaptchaSolveStatus.FAILED, signal_value)


class TwoCaptchaTokenSolver:
    """2Captcha hCaptcha token solver.

    This solver is disabled unless an API key is explicitly configured. It only
    returns a hCaptcha response token; the caller decides how to apply it to the
    current browser page.
    """

    IN_URL = "https://2captcha.com/in.php"
    RES_URL = "https://2captcha.com/res.php"

    def __init__(
        self,
        *,
        api_key: str,
        site_key: str,
        page_url: str,
        timeout_seconds: int = 180,
        poll_interval_seconds: int = 5,
        invisible: bool = False,
        session: Any | None = None,
    ):
        self.api_key = api_key.strip()
        self.site_key = site_key.strip()
        self.page_url = page_url.strip()
        self.timeout_seconds = timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        # Epic 的 hCaptcha 是 size=invisible（实测三份现场一致）。2captcha 需要
        # 显式 invisible=1，否则按普通 hCaptcha 提交，出票 token 很可能被 Epic
        # 判无效。默认 False 保持原行为不变。
        self.invisible = bool(invisible)
        self.session = session or requests.Session()

    async def solve(self) -> CaptchaSolveResult:
        if not self.api_key:
            return CaptchaSolveResult(
                CaptchaSolveStatus.DISABLED,
                provider="2captcha",
                message="2Captcha API key is not configured",
            )
        if not self.site_key or not self.page_url:
            return CaptchaSolveResult(
                CaptchaSolveStatus.FAILED,
                provider="2captcha",
                message="hCaptcha sitekey or page URL is missing",
            )
        return await asyncio.to_thread(self._solve_sync)

    def _solve_sync(self) -> CaptchaSolveResult:
        payload = {
            "key": self.api_key,
            "method": "hcaptcha",
            "sitekey": self.site_key,
            "pageurl": self.page_url,
            "json": 1,
        }
        if self.invisible:
            payload["invisible"] = 1
        try:
            submit = self.session.post(
                self.IN_URL,
                data=payload,
                timeout=30,
            )
            submit.raise_for_status()
            submitted = submit.json()
        except Exception as exc:
            return CaptchaSolveResult(
                CaptchaSolveStatus.FAILED,
                provider="2captcha",
                message=f"submit failed: {exc}",
            )

        if submitted.get("status") != 1:
            return CaptchaSolveResult(
                CaptchaSolveStatus.FAILED,
                provider="2captcha",
                message=str(submitted.get("request", "submit rejected")),
            )

        captcha_id = str(submitted.get("request", ""))
        deadline = time.monotonic() + self.timeout_seconds
        while time.monotonic() < deadline:
            time.sleep(self.poll_interval_seconds)
            try:
                response = self.session.get(
                    self.RES_URL,
                    params={
                        "key": self.api_key,
                        "action": "get",
                        "id": captcha_id,
                        "json": 1,
                    },
                    timeout=30,
                )
                response.raise_for_status()
                payload = response.json()
            except Exception as exc:
                return CaptchaSolveResult(
                    CaptchaSolveStatus.FAILED,
                    provider="2captcha",
                    message=f"poll failed: {exc}",
                )

            request_value = str(payload.get("request", ""))
            if payload.get("status") == 1 and request_value:
                return CaptchaSolveResult(
                    CaptchaSolveStatus.SUCCESS,
                    provider="2captcha",
                    token=request_value,
                )
            if request_value != "CAPCHA_NOT_READY":
                return CaptchaSolveResult(
                    CaptchaSolveStatus.FAILED,
                    provider="2captcha",
                    message=request_value or "poll rejected",
                )

        return CaptchaSolveResult(
            CaptchaSolveStatus.TIMEOUT,
            provider="2captcha",
            message="2Captcha solve timed out",
        )


async def inject_hcaptcha_token(page: Page, token: str, container: str = "") -> None:
    """Inject a provider token and unblock Epic's login form.

    container 取自挑战 frame URL 的 challenge-container 参数，例如
    h_captcha_challenge_email_exists_prod。原实现把三处容器名硬编码为
    login_prod，对 email_exists_prod / account_management_prod 场景无效 ——
    token 注入了但 talon 遮罩不会被关掉，可能继续挡住 #sign-in 的点击。
    不传时回落 login_prod，保持原行为。
    """
    suffix = container.removeprefix("h_captcha_challenge_").strip() or "login_prod"
    await page.evaluate(
        """
        ({token, suffix}) => {
          const touched = new Set();
          const writeToken = (field) => {
            if (!field || touched.has(field)) {
              return;
            }
            touched.add(field);
            field.value = token;
            field.innerHTML = token;
            field.textContent = token;
            field.dispatchEvent(new Event('input', { bubbles: true }));
            field.dispatchEvent(new Event('change', { bubbles: true }));
          };

          const selectors = [
            'textarea[name="h-captcha-response"]',
            'textarea[name="g-recaptcha-response"]',
            'textarea[id^="h-captcha-response"]',
            'textarea[id^="g-recaptcha-response"]',
          ];
          selectors.forEach((selector) => {
            document.querySelectorAll(selector).forEach(writeToken);
          });

          document.querySelectorAll('iframe[data-hcaptcha-widget-id]').forEach((frame) => {
            frame.setAttribute('data-hcaptcha-response', token);
            frame.dataset.hcaptchaResponse = token;
          });

          document.querySelectorAll('[data-callback]').forEach((node) => {
            const callbackName = node.getAttribute('data-callback');
            if (!callbackName) {
              return;
            }
            const callback = callbackName.split('.').reduce((current, key) => current && current[key], window);
            if (typeof callback === 'function') {
              try {
                callback(token);
              } catch (_error) {}
            }
          });

          const signInButton = document.querySelector('#sign-in');
          if (signInButton) {
            signInButton.disabled = false;
            signInButton.removeAttribute('disabled');
            signInButton.removeAttribute('aria-disabled');
            signInButton.tabIndex = 0;
            signInButton.dispatchEvent(new Event('input', { bubbles: true }));
            signInButton.dispatchEvent(new Event('change', { bubbles: true }));
          }

          const talonOverlay = document.querySelector('#talon_container_' + suffix);
          if (talonOverlay) {
            talonOverlay.style.display = 'none';
            talonOverlay.style.visibility = 'hidden';
            talonOverlay.setAttribute('aria-hidden', 'true');
          }

          const challengeContainer = document.querySelector('#h_captcha_challenge_' + suffix);
          if (challengeContainer) {
            challengeContainer.style.display = 'none';
            challengeContainer.style.visibility = 'hidden';
          }

          if (window.talon && typeof window.talon.close === 'function') {
            try {
              window.talon.close(suffix);
            } catch (_error) {}
          }

          document.querySelectorAll('form').forEach((form) => {
            form.dispatchEvent(new Event('input', { bubbles: true }));
            form.dispatchEvent(new Event('change', { bubbles: true }));
          });
        }
        """,
        {"token": token, "suffix": suffix},
    )
