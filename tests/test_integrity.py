"""独立临时库回归测试。不读取宿主机的账号或密钥。"""

import json
from datetime import datetime, timedelta, timezone
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cryptography.fernet import Fernet

from app import secure_store as db


class StoreTests(unittest.TestCase):
    email = "sample@example.invalid"
    games = [{"id": "a", "title": "Game A"}, {"id": "b", "title": "Game B"}]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "test.db")
        db.ensure_schema(self.path)
        self.cipher = db.CredentialCipher([Fernet.generate_key().decode()])
        self.value = "本地测试🔐"
        self.save()

    def task(self):
        return db.create_task_run(self.path, self.cipher, self.email, "verify", self.value)

    def save(self):
        run, token = self.task()
        db.update_task(self.path, run, state="succeeded")
        db.confirm_pending_account(self.path, run, token)

    def cycle(self):
        cycle, _ = db.set_active_promotion_cycle(self.path, self.games)
        [(run, _)] = db.create_cycle_assignments(
            self.path, cycle, self.games, start_at=1, batch_size=1, batch_interval_seconds=0
        )
        return cycle, run

    def query(self, sql, args=()):
        with db.connect(self.path) as conn:
            return conn.execute(sql, args).fetchone()

    def offer(self):
        now = datetime.now(timezone.utc)
        return {
            "id": "offer-1",
            "namespace": "common",
            "title": "Game A",
            "promotion_start": (now - timedelta(hours=1)).isoformat(),
            "promotion_end": (now + timedelta(hours=1)).isoformat(),
        }

    def test_shared_namespace_and_repeated_offer_have_distinct_cycles(self):
        game = self.offer()
        other = dict(game, id="offer-2", title="Game B")
        again = dict(
            game, promotion_end=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        )
        self.assertEqual(len({db.promotion_cycle_id([g]) for g in (game, other, again)}), 3)
        self.assertEqual(db.promotion_cycle_id([game, other]), db.promotion_cycle_id([other, game]))
        self.assertEqual(
            db.promotion_cycle_id([game]), db.promotion_cycle_id([dict(game, title="翻译")])
        )
        self.assertEqual(
            db.promotion_cycle_id([game]),
            db.promotion_cycle_id(
                [dict(game, promotion_end=game["promotion_end"].replace("+00:00", "Z"))]
            ),
        )

    def test_partial_or_conflicting_window_rejected(self):
        game = self.offer()
        for fields in (
            {"promotion_start": None},
            {"promotion_start": game["promotion_end"]},
            {"promotion_end": "2025-01-01T00:00:00"},
        ):
            with self.assertRaises(ValueError):
                db.promotion_cycle_id([dict(game, **fields)])

    def test_split_dry_run_and_replay_preserve_evidence(self):
        game = self.offer()
        old = [{"id": "common", "title": "Game A"}]
        cycle, _ = db.set_active_promotion_cycle(self.path, old)
        [(run, _)] = db.create_cycle_assignments(
            self.path, cycle, old, start_at=1, batch_size=1, batch_interval_seconds=0
        )
        db.record_game_result(self.path, run, "Game A", "owned")
        self.assertTrue(db.mark_cycle_complete_if_ready(self.path, run))
        db.update_task(self.path, run, state="succeeded")
        previous, _ = db.create_task_run(self.path, self.cipher, self.email, "claim")
        db.update_task(
            self.path,
            previous,
            state="failed",
            retry_data={
                "cycle_id": cycle,
                "expected_games": [
                    {"id": "common", "title": "Older", "promotion_end": game["promotion_start"]}
                ],
            },
        )
        with self.assertRaises(ValueError):
            db.set_active_promotion_cycle(self.path, [game])
        self.assertEqual(db.split_legacy_cycle(self.path, [game])["groups"], 2)
        self.assertEqual(db.get_active_promotion_cycle(self.path)[0], cycle)
        self.assertTrue(db.split_legacy_cycle(self.path, [game], apply=True)["changed"])
        self.assertFalse(db.split_legacy_cycle(self.path, [game], apply=True)["changed"])
        self.assertEqual(db.cycle_progress(self.path), {"done": 1, "total": 1})
        self.assertEqual(self.query("SELECT COUNT(*) FROM task_game_results")[0], 1)
        successor = dict(game, id="offer-2", title="Game B")
        new, _ = db.set_active_promotion_cycle(self.path, [successor])
        self.assertEqual(db.cycle_progress(self.path, details=True)["unattempted"], 1)
        self.assertEqual(
            db.create_cycle_assignments(
                self.path, new, [successor], start_at=1, batch_size=1, batch_interval_seconds=0
            ),
            [],
        )

    def test_split_rejects_in_flight_and_expired_offer(self):
        game = self.offer()
        old = [{"id": "common", "title": "Game A"}]
        cycle, _ = db.set_active_promotion_cycle(self.path, old)
        db.create_cycle_assignments(
            self.path, cycle, old, start_at=1, batch_size=1, batch_interval_seconds=0
        )
        with self.assertRaises(ValueError):
            db.split_legacy_cycle(self.path, [game], apply=True)
        with self.assertRaises(ValueError):
            db.split_legacy_cycle(
                self.path, [dict(game, promotion_end=game["promotion_start"])], apply=True
            )
        self.assertEqual(db.get_active_promotion_cycle(self.path)[0], cycle)

    def test_unicode_secret_comparison(self):
        for supplied, expected in ((self.value, True), ("另一段测试", False)):
            self.assertEqual(
                db.verify_account_password(self.path, self.cipher, self.email, supplied), expected
            )

    def test_deferred_is_pending(self):
        run, token = self.task()
        db.update_task(self.path, run, state="deferred", error_type="network_timeout")
        self.assertIsNone(db.task_for_token(self.path, run, token)["finished_at"])
        self.assertFalse(db.task_run_is_terminal(self.path, run))
        db.update_task(self.path, run, state="running")
        self.assertIsNone(db.task_for_token(self.path, run, token)["error_type"])

    def test_terminal_results_are_immutable(self):
        for state in ("succeeded", "failed", "manual_required"):
            with self.subTest(state=state):
                run, token = self.task()
                db.update_task(self.path, run, state=state, status_message="final")
                self.assertTrue(db.task_run_is_terminal(self.path, run))
                for next_state in ("scheduled", "queued", "running", "deferred", "failed", None):
                    db.update_task(self.path, run, state=next_state, status_message="late")
                result = db.task_for_token(self.path, run, token)
                self.assertEqual((result["state"], result["status_message"]), (state, "final"))
                self.assertIsNotNone(result["finished_at"])

    def test_verify_does_not_reuse_stored_credential(self):
        run, _ = self.task()
        with db.connect(self.path) as conn:
            conn.execute("DELETE FROM pending_credentials WHERE run_id=?", (run,))
        with self.assertRaises(db.CredentialError):
            db.load_task_context(self.path, self.cipher, run)

    def test_confirmation_is_single_use_under_contention(self):
        run, token = self.task()
        db.update_task(self.path, run, state="succeeded")
        gate = threading.Barrier(8)

        def confirm(_):
            gate.wait(timeout=10)
            try:
                return db.confirm_pending_account(self.path, run, token) == self.email
            except (PermissionError, KeyError):
                return False

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(confirm, range(8))), 1)

    def test_expired_confirmation_discards_pending_data(self):
        run, token = self.task()
        db.update_task(self.path, run, state="succeeded")
        with db.connect(self.path) as conn:
            conn.execute("UPDATE pending_credentials SET expires_at='2000-01-01'")
        with self.assertRaises(PermissionError):
            db.confirm_pending_account(self.path, run, token)
        self.assertEqual(self.query("SELECT COUNT(*) FROM pending_credentials")[0], 0)

    def test_interrupted_verification_has_no_pending_credentials(self):
        run, _ = self.task()
        db.update_task(self.path, run, state="running")
        self.assertEqual(db.reconcile_stale_running_tasks(self.path), 1)
        self.assertEqual(self.query("SELECT COUNT(*) FROM pending_credentials")[0], 0)

    def test_account_removal_revokes_pending_verification(self):
        run, token = self.task()
        db.update_task(self.path, run, state="succeeded")
        queued, _ = self.task()
        db.delete_account_record(self.path, self.email)
        with self.assertRaises((PermissionError, KeyError)):
            db.confirm_pending_account(self.path, run, token)
        self.assertTrue(db.task_run_is_terminal(self.path, queued))
        self.assertEqual(self.query("SELECT COUNT(*) FROM pending_credentials")[0], 0)
        self.assertIsNone(db.get_account(self.path, self.email))

    def test_manual_and_region_failures_are_not_requeued(self):
        cycle, run = self.cycle()
        for state, error in [
            ("manual_required", "unconfirmed"),
            ("failed", "captcha_manual_required"),
            ("failed", "region_unavailable"),
            ("failed", "two_factor_required"),
        ]:
            with self.subTest(state=state, error=error):
                with db.connect(self.path) as conn:
                    conn.execute(
                        "UPDATE task_runs SET state=?, error_type=? WHERE run_id=?",
                        (state, error, run),
                    )
                self.assertEqual(
                    db.retry_uncompleted_cycle_assignments(
                        self.path, cycle, self.games, 1, min_cooldown_seconds=0
                    ),
                    [],
                )

    def test_other_in_flight_task_blocks_automatic_rescheduling(self):
        cycle, run = self.cycle()
        db.update_task(self.path, run, state="failed", error_type="network_timeout")
        self.task()
        self.assertEqual(
            db.retry_uncompleted_cycle_assignments(
                self.path, cycle, self.games, 1, min_cooldown_seconds=0
            ),
            [],
        )

    def test_cross_run_evidence_requires_same_cycle(self):
        cycle, run = self.cycle()
        old, _ = db.create_task_run(self.path, self.cipher, self.email, "claim")
        db.update_task(self.path, old, state="failed", retry_data={"cycle_id": "old"})
        db.record_game_result(self.path, old, "Game B", "owned")
        db.record_game_result(self.path, run, "Game A", "claimed")
        db.record_game_result(self.path, run, "Game B", "region_unavailable")
        self.assertFalse(db.mark_cycle_complete_if_ready(self.path, run))
        self.assertEqual(db.cycle_progress(self.path)["done"], 0)
        db.update_task(self.path, run, state="failed", error_type="network_timeout")
        [(new, _)] = db.retry_uncompleted_cycle_assignments(
            self.path, cycle, self.games, 1, min_cooldown_seconds=0
        )
        db.record_game_result(self.path, new, "Game B", "owned")
        self.assertTrue(db.mark_cycle_complete_if_ready(self.path, new))
        self.assertTrue(db.mark_cycle_complete_if_ready(self.path, new))
        self.assertEqual(db.cycle_progress(self.path)["done"], 1)

    def test_legacy_region_signature_is_not_an_instruction_to_login(self):
        _, run = self.cycle()
        hint = "失败签名 product:region_unavailable，需排查页面流程后手动重排"
        db.update_task(
            self.path, run, state="manual_required", error_type="deterministic_failure", hint=hint
        )
        data = db.cycle_progress(self.path, details=True)
        self.assertEqual((data["unavailable"], data["manual"], data["done"]), (1, 0, 0))
        self.assertEqual(data["failed"] + data["pending"], 0)
        self.assertEqual(
            tuple(self.query("SELECT state,error_type,hint FROM task_runs WHERE run_id=?", (run,))),
            ("manual_required", "deterministic_failure", hint),
        )

    def test_unrelated_signature_remains_manual(self):
        _, run = self.cycle()
        db.update_task(
            self.path,
            run,
            state="manual_required",
            error_type="deterministic_failure",
            hint="失败签名 product:region_unavailable_ambiguous，需排查页面流程后手动重排",
        )
        data = db.cycle_progress(self.path, details=True)
        self.assertEqual((data["unavailable"], data["manual"]), (0, 1))

    def test_no_credit_for_unassigned_completed_rows(self):
        cycle, run = self.cycle()
        with db.connect(self.path) as conn:
            conn.execute("DELETE FROM claim_cycle_assignments")
            conn.execute(
                "INSERT INTO claim_cycle_completions VALUES(?,?,?,?,?)",
                (self.email, cycle, json.dumps(self.games), run, db.utc_now()),
            )
        progress = db.cycle_progress(self.path)
        self.assertLessEqual(progress["done"], progress["total"])

    def test_unrelated_task_does_not_complete_current_cycle(self):
        self.cycle()
        run, _ = self.task()
        for game in self.games:
            db.record_game_result(self.path, run, game["title"], "claimed")
        self.assertFalse(db.mark_cycle_complete_if_ready(self.path, run))
        self.assertEqual(db.cycle_progress(self.path)["done"], 0)

    def test_duplicate_display_titles_are_ambiguous(self):
        with self.assertRaises(ValueError):
            db.canonicalize_promotion_games([self.games[0], {"id": "z", "title": "game a"}])
