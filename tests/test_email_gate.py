import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from hcaptcha_challenger.models import ChallengeSignal
from services import epic_authorization_service as auth


class EmailGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_password_page_cancels_pending_provider(self):
        page = MagicMock()
        locator = page.locator.return_value.first
        locator.is_visible = AsyncMock(return_value=False)
        locator.count = AsyncMock(return_value=1)
        locator.get_attribute = AsyncMock(return_value="visibility: visible")
        locator.wait_for = AsyncMock()
        login = auth.EpicAuthorization(page)
        login._email_not_found = AsyncMock(return_value=False)
        login._prepare_hcaptcha_challenge = AsyncMock()
        pending = asyncio.Future()

        async def solve():
            await pending

        with patch.object(auth, "AgentV"), patch.object(auth, "HCaptchaChallengerSolver") as provider:
            provider.return_value.solve = solve
            self.assertTrue(await asyncio.wait_for(login._wait_for_email_step_gate(), 1))
        self.assertTrue(pending.cancelled())
        page.locator.assert_called_with("#sign-in")

    async def test_visible_challenge_response_timeout_preserves_config(self):
        page = MagicMock(frames=[])
        frame = page.locator.return_value.first
        frame.is_visible = AsyncMock(return_value=True)
        frame.bounding_box = AsyncMock(return_value={"width": 400, "height": 400})
        config = SimpleNamespace(EXECUTION_TIMEOUT=180, RESPONSE_TIMEOUT=0)
        with patch("hcaptcha_challenger.agent.challenger.RoboticArm", return_value=None):
            agent = auth.AgentV(page=page, agent_config=config)
        self.assertEqual((config.EXECUTION_TIMEOUT, config.RESPONSE_TIMEOUT), (180, 0))
        agent._solve_captcha = AsyncMock()
        with patch("asyncio.wait_for", wraps=asyncio.wait_for) as wait:
            self.assertEqual(await agent.wait_for_challenge(), ChallengeSignal.RESPONSE_TIMEOUT)
        self.assertEqual(wait.call_args.kwargs["timeout"], 120)

    async def test_expired_gate_requires_sign_in(self):
        page = MagicMock()
        page.locator.return_value.first.is_visible = AsyncMock(return_value=False)
        self.assertFalse(await auth.EpicAuthorization(page)._wait_for_email_step_gate(0))
        page.locator.assert_called_once_with("#sign-in")
