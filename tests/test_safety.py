import ast
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.alerts import evaluate_conditions
from app.safety import (
    PurchaseReviewRequired,
    check_free_action,
    driver_disconnected,
    free_offer,
    redact_message,
)


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.offer = {
            "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0},
            "startDate": self.now.isoformat(),
            "endDate": (self.now + timedelta(seconds=60)).isoformat(),
        }
        self.item = {
            "price": {"totalPrice": {"discountPrice": 0}},
            "promotions": {"promotionalOffers": [{"promotionalOffers": [self.offer]}]},
        }

    def test_offer_boundary_is_half_open(self):
        self.assertEqual(free_offer(self.item, self.now), self.offer)
        self.assertIsNone(free_offer(self.item, self.now - timedelta(seconds=1)))
        self.assertIsNone(free_offer(self.item, self.now + timedelta(seconds=60)))
        self.offer["endDate"] = "bad"
        self.assertIsNone(free_offer(self.item, self.now))

    def test_nonzero_or_unavailable_price_is_never_free(self):
        for value in [None, False, "0", -1, 1, 3.14]:
            self.item["price"]["totalPrice"]["discountPrice"] = value
            self.assertIsNone(free_offer(self.item, self.now))
        for value in (None, [], {}, {"price": None}):
            self.assertIsNone(free_offer(value, self.now))

    def test_ambiguous_and_paid_actions_are_rejected(self):
        for text in (
            "Purchase",
            "Place order",
            "Buy now",
            "Pre-purchase",
            "Get $5",
            "Confirm",
            "Add to Cart",
            "Add to Library $9",
            "",
            None,
        ):
            for checkout in (False, True):
                with self.assertRaises(PurchaseReviewRequired):
                    check_free_action(text, checkout=checkout)
        check_free_action(" Get ")
        check_free_action("Add to Library", checkout=True)

    def test_driver_exceptions_use_type_and_message(self):
        for kind in ("TargetClosedError", "PageClosedError", "BrowserClosedError"):
            self.assertTrue(driver_disconnected(type(kind, (Exception,), {})()))
        self.assertTrue(driver_disconnected("Target page, context or browser has been closed"))
        self.assertFalse(driver_disconnected("network timeout"))

    def test_private_fields_and_parameters_are_redacted(self):
        marker = secrets.token_hex(8)
        for message in [
            "Authorization: Bearer " + marker,
            "Cookie: a=1; b=" + marker,
            "Bearer " + marker,
            '{"access_token":"' + marker + '"}',
            '{"password":"a b ' + marker + '"}',
            "https://example.invalid/p?purchaseToken=" + marker,
            "api_key=" + marker,
            marker + "@example.invalid",
        ]:
            self.assertNotIn(marker, redact_message(message))
        self.assertEqual(redact_message("FAILURE_SIGNATURE:stage:x"), "FAILURE_SIGNATURE:stage:x")

    def test_never_success_alert_has_a_grace_period(self):
        progress = {"done": 0, "total": 5, "age_seconds": 1}
        snapshot = {"cycle_progress": progress, "last_success_age_seconds": None}
        self.assertFalse(evaluate_conditions(snapshot)["zero_success"][0])
        progress["age_seconds"] = 48 * 3600
        self.assertTrue(evaluate_conditions(snapshot)["zero_success"][0])
        progress["unavailable"] = 5
        self.assertFalse(evaluate_conditions(snapshot)["zero_success"][0])

    def test_timeout_diagnostics_do_not_modify_shared_configuration(self):
        # 仅检查信号分类。CI 无浏览器依赖，也不启动任何真实验证流程。
        file = Path(__file__).resolve().parents[1] / "app/services/captcha/solver.py"
        tree = ast.parse(file.read_text(encoding="utf-8"))
        methods = {
            n.name: n
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for node in ast.walk(methods["patched_init"]):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                self.assertNotIn(node.attr, {"RESPONSE_TIMEOUT", "EXECUTION_TIMEOUT"})
        wait = methods["patched_wait_for_challenge"]
        self.assertEqual(ast.unparse(wait.body[-1]), "return ChallengeSignal.RESPONSE_TIMEOUT")
        self.assertIn("return ChallengeSignal.EXECUTION_TIMEOUT", ast.unparse(wait))
