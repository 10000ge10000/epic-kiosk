"""仅在断网的 Worker 候选镜像内运行。所有外部动作均为模拟。"""

import os
import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from app import deploy
from safety import PurchaseReviewRequired
from services.epic_authorization_service import ErrorType
from services.epic_games_service import EpicGames, RegionUnavailableError


class ImageTests(unittest.IsolatedAsyncioTestCase):
    def test_session_browser_with_synthetic_pages(self):
        import subprocess

        subprocess.run(
            [
                os.environ["SESSION_BROWSER_PYTHON"],
                "-c",
                """
import tempfile
from playwright.sync_api import sync_playwright
from app.session_claim import guard, Stop
with tempfile.TemporaryDirectory() as profile, sync_playwright() as pw:
    with pw.firefox.launch_persistent_context(profile,headless=True,timeout=15000) as browser:
        page=browser.pages[0]
        assert page.url=="about:blank"
        for content, reason in [
            ("<button>Sign In</button>", "session_invalid"),
            ("<dialog open>Verification code</dialog>", "verification_required"),
            ("<p>Enter your age</p>", "verification_required"),
            ("<p>Unavailable in your platform or region</p>", "region_unavailable"),
        ]:
            page.set_content(content)
            try:
                guard(page, page.url, [])
            except Stop as exc:
                assert str(exc)==reason
            else:
                raise AssertionError("Expected manual stop")
""",
            ],
            check=True,
            timeout=45,
        )

    def test_access_denial_categories(self):
        from app.session_claim import response_stop
        from types import SimpleNamespace

        for status, reason in [
            (401, "session_invalid"),
            (403, "document_denied"),
            (407, "proxy_auth_required"),
            (429, "rate_limited"),
            (503, "upstream_error"),
            (200, None),
        ]:
            self.assertEqual(
                response_stop(SimpleNamespace(status=status, headers={}), document=True), reason
            )
        self.assertEqual(
            response_stop(
                SimpleNamespace(status=403, headers={"cf-mitigated": "challenge"}), document=True
            ),
            "verification_required",
        )
        self.assertEqual(response_stop(SimpleNamespace(status=403, headers={})), "frame_denied")

    def test_browser_version_guard(self):
        from app.session_claim import check_profile_version, Stop

        with self.assertRaises(Stop):
            check_profile_version("LastVersion=159.0_2026", "142.0.1")
        check_profile_version("LastVersion=159.0_2026", "159.0")

    async def test_verify_mode_emits_explicit_marker_and_skips_claim(self):
        browser = MagicMock()
        browser.__aenter__.return_value.pages = [object()]
        auth = MagicMock()
        auth.invoke = AsyncMock(return_value=ErrorType.SUCCESS)
        with (
            patch.dict(os.environ, {"EPIC_VERIFY_ONLY": "1"}),
            patch.object(deploy.settings, "EPIC_PROFILE_ID", str(uuid.uuid4())),
            patch.object(deploy, "AsyncCamoufox", return_value=browser),
            patch.object(deploy, "EpicAuthorization", return_value=auth),
            patch.object(deploy, "EpicAgent") as claim,
            patch.object(deploy.logger, "success") as log,
        ):
            self.assertEqual(await deploy.execute_browser_tasks(), ErrorType.SUCCESS)
            log.assert_called_once_with("VERIFY_RESULT:verified")
            claim.assert_not_called()

    async def test_driver_disconnect_is_not_network_timeout(self):
        with (
            patch.object(deploy.settings, "EPIC_PROFILE_ID", str(uuid.uuid4())),
            patch.object(deploy, "AsyncCamoufox", side_effect=RuntimeError("PageClosedError")),
        ):
            self.assertEqual(await deploy.execute_browser_tasks(), ErrorType.DRIVER_CRASH)

    async def test_region_blocked_prevents_whole_cycle_success(self):
        games = EpicGames(MagicMock())
        games.add_promotion_to_cart = AsyncMock(
            return_value=(False, {"A": "claimed", "B": "region_unavailable"})
        )
        with self.assertRaises(RegionUnavailableError):
            await games.collect_weekly_games([])

    async def test_no_payment_on_unknown_or_paid_button(self):
        for label in ("Buy Now", "Place order", "Checkout", "Confirm", ""):
            button = AsyncMock()
            button.inner_text.return_value = label
            with self.assertRaises(PurchaseReviewRequired):
                await EpicGames._click_checkout_cta(None, button)
            button.click.assert_not_awaited()
            button.evaluate.assert_not_awaited()

    async def test_cart_is_never_changed(self):
        games = EpicGames(MagicMock())
        games.add_promotion_to_cart = AsyncMock(return_value=(True, {"A": "cart"}))
        with self.assertRaises(PurchaseReviewRequired):
            await games.collect_weekly_games([])

    async def test_non_free_product_stops_before_click(self):
        page = MagicMock()
        button = AsyncMock()
        button.inner_text.return_value = "Pre-Purchase"
        page.locator.return_value.first = button
        with self.assertRaises(PurchaseReviewRequired):
            await EpicGames._click_product_page_cta(page)
        button.click.assert_not_awaited()
        page.evaluate.assert_not_called()
