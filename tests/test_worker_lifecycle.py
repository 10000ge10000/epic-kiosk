"""模拟进程和 Redis 的测试。执行期间不启动浏览器、不接触真实账号。"""

import json
import os
import secrets
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import redis
from cryptography.fernet import Fernet

from app import secure_store as store


class WorkerTests(unittest.TestCase):
    email = "task@example.invalid"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "test.db")
        store.ensure_schema(self.path)
        self.cipher = store.CredentialCipher([Fernet.generate_key().decode()])
        self.value = secrets.token_urlsafe()
        self.cache = MagicMock()
        self.cache.get.return_value = None
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(
            patch.dict(
                os.environ,
                {"DATA_DIR": tmp.name, "INTERNAL_API_TOKEN_FILE": "", "ALERT_WEBHOOK_URL": ""},
            )
        )
        import worker

        self.worker = worker
        self.stack.enter_context(
            patch.multiple(
                worker,
                DB_PATH=self.path,
                DATA_DIR=tmp.name,
                r=self.cache,
            )
        )
        for name in (
            "ensure_warp_ready",
            "cleanup_residual_browser_processes",
            "reap_child_processes",
            "clean_user_profile",
            "clean_tmp_runtime_artifacts",
            "log_worker_runtime_health",
            "terminate_process_group",
            "report_success",
            "iter_process_output",
            "restart_warp_for_retry",
            "record_proxy_pool_success",
        ):
            setattr(self, name, self.stack.enter_context(patch.object(worker, name)))
        self.ensure_warp_ready.return_value = (True, 0)
        self.report_success.return_value = True
        self.child = self.stack.enter_context(patch("worker.subprocess.Popen")).return_value
        self.child.wait.return_value = 0
        self.child.poll.return_value = 0

    def create(self, mode="verify"):
        run, token = store.create_task_run(self.path, self.cipher, self.email, "verify", self.value)
        if mode == "claim":
            store.update_task(self.path, run, state="succeeded")
            store.confirm_pending_account(self.path, run, token)
            games = [{"id": "a", "title": "A"}, {"id": "b", "title": "B"}]
            cycle, _ = store.set_active_promotion_cycle(self.path, games)
            [(run, _)] = store.create_cycle_assignments(
                self.path, cycle, games, start_at=1, batch_size=1, batch_interval_seconds=0
            )
        store.update_task(self.path, run, state="running")
        return run

    def simulate(self, lines, mode="verify"):
        run = self.create(mode)
        context = store.load_task_context(self.path, self.cipher, run)
        self.iter_process_output.return_value = lines
        self.worker.run_task(vars(context).copy())
        return self.result(run)

    def result(self, run):
        with store.connect(self.path) as conn:
            return tuple(
                conn.execute(
                    "SELECT state, error_type FROM task_runs WHERE run_id=?", (run,)
                ).fetchone()
            )

    @staticmethod
    def game(title, status):
        return "GAME_RESULT:" + json.dumps({"title": title, "status": status})

    def test_session_mode_rejects_login_before_decryption(self):
        run, _ = store.create_task_run(self.path, self.cipher, self.email, "verify", self.value)
        with (
            patch.object(self.worker, "SESSION_ONLY", True),
            patch.object(self.worker, "load_task_context") as load,
        ):
            self.worker._consume_task(json.dumps({"run_id": run}), None)
        load.assert_not_called()
        self.ensure_warp_ready.assert_not_called()
        self.assertEqual(self.result(run), ("manual_required", "session_only"))

    def test_session_verification_stops_without_fallback(self):
        from datetime import datetime, timedelta, timezone

        self.create("claim")
        now = datetime.now(timezone.utc)
        games = [
            dict(
                id="offer",
                title="A",
                namespace="shared",
                promotion_start=(now - timedelta(hours=1)).isoformat(),
                promotion_end=(now + timedelta(hours=1)).isoformat(),
            )
        ]
        cycle, _ = store.set_active_promotion_cycle(self.path, games)
        with store.connect(self.path) as conn:
            conn.execute("INSERT INTO shared_promotion_namespaces VALUES ('shared')")
        [(run, _)] = store.create_cycle_assignments(
            self.path,
            cycle,
            games,
            start_at=1,
            batch_size=1,
            batch_interval_seconds=0,
            session_only=True,
        )
        store.update_task(self.path, run, state="queued")
        with (
            patch.object(self.worker, "SESSION_ONLY", True),
            patch.object(self.worker, "load_task_context") as load,
            patch.object(
                self.worker, "_session_browser", return_value="verification_required"
            ) as check,
        ):
            self.worker._consume_task(json.dumps({"run_id": run}), None)
        load.assert_not_called()
        check.assert_called_once()
        self.ensure_warp_ready.assert_not_called()
        self.cache.zadd.assert_not_called()
        self.report_success.assert_not_called()
        self.assertEqual(self.result(run), ("manual_required", "verification_required"))

    def test_legacy_failure_preserves_saved_account_and_profile(self):
        result = self.simulate(["context cookies is not available"], "claim")
        self.assertEqual(result, ("manual_required", "session_invalid"))
        self.assertIsNotNone(store.get_account(self.path, self.email))
        self.clean_user_profile.assert_not_called()
        self.cache.zadd.assert_not_called()

    def test_no_success_from_friendly_login_text(self):
        self.assertEqual(
            self.simulate(["✅ 登录成功", "already logged in"]), ("failed", "verification_failed")
        )

    def test_explicit_verification(self):
        self.assertEqual(self.simulate(["VERIFY_RESULT:verified"]), ("succeeded", None))

    def test_login_failure_after_success_marker_wins(self):
        self.assertEqual(
            self.simulate(["VERIFY_RESULT:verified", "FINAL_ERROR:two_factor_required"]),
            ("manual_required", "two_factor_required"),
        )

    def test_process_exit_nonzero_cannot_confirm_account(self):
        self.child.wait.return_value = 1
        self.assertEqual(self.simulate(["VERIFY_RESULT:verified"])[0], "failed")

    def test_interruption_during_cleanup_does_not_overwrite_success(self):
        self.clean_tmp_runtime_artifacts.side_effect = OSError()
        self.assertEqual(self.simulate(["VERIFY_RESULT:verified"]), ("succeeded", None))

    def test_generic_log_never_creates_ownership(self):
        result = self.simulate(['发现: {"title":"A"}', "任务完成", "所有周免游戏已在库中"], "claim")
        self.assertEqual(result, ("manual_required", "unconfirmed"))
        self.report_success.assert_not_called()

    def test_two_positive_results_are_required_for_cycle(self):
        lines = [self.game("A", "owned"), self.game("B", "claimed")]
        self.assertEqual(self.simulate(lines, "claim"), ("succeeded", None))
        self.assertEqual(store.cycle_progress(self.path), {"done": 1, "total": 1})

    def test_mix_of_success_and_region_is_incomplete(self):
        lines = [self.game("A", "owned"), self.game("B", "region_unavailable")]
        self.assertEqual(self.simulate(lines, "claim"), ("failed", "region_unavailable"))
        self.report_success.assert_called_once()
        self.cache.zadd.assert_not_called()
        self.assertEqual(store.cycle_progress(self.path, details=True)["unavailable"], 1)

    def test_report_failure_needs_review_and_no_duplicate_claim(self):
        self.report_success.return_value = False
        lines = [self.game("A", "claimed"), self.game("B", "owned")]
        self.assertEqual(self.simulate(lines, "claim"), ("manual_required", "report_failed"))
        self.cache.zadd.assert_not_called()

    def test_purchase_stops_before_retry(self):
        self.assertEqual(
            self.simulate(["GAME_ERROR:purchase_review_required"], "claim"),
            ("manual_required", "purchase_review_required"),
        )
        self.cache.zadd.assert_not_called()

    def test_invalid_result_payload_does_not_create_a_result(self):
        for title, state in [(None, "owned"), (" ", "owned"), ("game", None), ("g", "typo")]:
            with self.assertRaises(ValueError):
                self.worker.parse_game_result_line(self.game(title, state))

    def test_captcha_manual_required_never_auto_retries(self):
        self.assertEqual(
            self.simulate(["FINAL_ERROR:captcha_manual_required"]),
            ("manual_required", "captcha_manual_required"),
        )
        self.cache.zadd.assert_not_called()

    def test_page_closed_preserved_across_generic_final_error(self):
        self.assertEqual(
            self.simulate(["PageClosedError", "FINAL_ERROR:unknown"]), ("deferred", "driver_crash")
        )

    def test_terminal_queue_duplicate_never_reads_credentials(self):
        run = self.create()
        store.update_task(self.path, run, state="manual_required")
        with patch.object(self.worker, "load_task_context") as load:
            self.worker._consume_task(json.dumps({"run_id": run}), self.cipher)
            load.assert_not_called()
        self.cache.delete.assert_not_called()

    def test_cache_write_error_does_not_lose_database_state(self):
        run = self.create()
        self.cache.set.side_effect = redis.ConnectionError()
        self.worker.set_task_feedback({"run_id": run}, status="ok", state="succeeded")
        self.assertEqual(self.result(run), ("succeeded", None))

    def test_startup_preserves_known_queue_members(self):
        run = self.create()
        with store.connect(self.path) as conn:
            conn.execute("UPDATE task_runs SET updated_at='2000-01-01', state='deferred'")
        self.assertEqual(store.reconcile_stale_running_tasks(self.path, queued_ids={run}), 0)
        self.assertEqual(store.reconcile_stale_running_tasks(self.path), 1)
