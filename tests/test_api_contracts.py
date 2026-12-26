"""只使用临时数据库和内存缓存，不访问真实用户或外部站点。"""

import json
import os
import secrets
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import redis
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import secure_store as store


class ApiTests(unittest.TestCase):
    email = "owner@example.invalid"

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        with patch.dict(
            os.environ,
            {"DATA_DIR": tmp.name, "ENABLE_APSCHEDULER": "false", "INTERNAL_API_TOKEN_FILE": ""},
        ):
            import main
        cls.main = main

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = str(self.root / "db")
        store.ensure_schema(self.db)
        self.cache = MagicMock()
        self.cache.get.return_value = None
        self.cache.incr.return_value = 1
        self.cache.exists.return_value = 0
        self.cache.llen.return_value = 0
        self.cache.zcard.return_value = 0
        self.cache.smembers.return_value = set()
        self.cache.ttl.return_value = -2
        self.cache.lrange.return_value = []
        self.cache.set.return_value = True
        key = secrets.token_urlsafe()
        self.headers = {"Authorization": "Bearer " + key}
        self.cipher = store.CredentialCipher([Fernet.generate_key().decode()])
        changes = patch.multiple(
            self.main,
            DATA_DIR=tmp.name,
            DB_PATH=self.db,
            r=self.cache,
            get_cipher=lambda: self.cipher,
            INTERNAL_API_TOKEN=key,
            ENABLE_APSCHEDULER=False,
            MAINTENANCE_MODE=False,
            MANUAL_LOGIN_DIR=tmp.name,
            USER_DATA_DIR=tmp.name,
        )
        changes.start()
        self.addCleanup(changes.stop)
        self.client = TestClient(self.main.app)
        self.addCleanup(self.client.close)

    def verify(self):
        run, token = store.create_task_run(
            self.db, self.cipher, self.email, "verify", secrets.token_urlsafe()
        )
        store.update_task(self.db, run, state="succeeded")
        return run, token

    def test_shared_namespace_does_not_collapse_distinct_offers(self):
        now = datetime.now(timezone.utc)
        offer = {
            "startDate": (now - timedelta(hours=2)).isoformat(),
            "endDate": (now + timedelta(hours=2)).isoformat(),
            "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0},
        }
        items = [
            {
                "id": key,
                "namespace": "shared",
                "title": key,
                "promotions": {"promotionalOffers": [{"promotionalOffers": [offer]}]},
                "price": {"totalPrice": {"discountPrice": 0}},
            }
            for key in ["a", "b"]
        ]
        source = {"data": {"Catalog": {"searchStore": {"elements": items}}}}
        games = self.main._parse_current_free_games(source)
        self.assertEqual([g["id"] for g in games], ["a", "b"])
        self.assertEqual(games[0]["promotion_start"], offer["startDate"])
        items[0].pop("id")
        with self.assertRaises(ValueError):
            self.main._parse_current_free_games(source)

    def test_health_and_template(self):
        for path in ("/", "/preview/v4", "/health/ready", "/health/live"):
            self.assertEqual(self.client.get(path).status_code, 200)
        version = self.client.get("/health/version").json()
        self.assertEqual(version["version"], self.main.APP_VERSION)
        self.assertEqual(self.client.get("/api/admin/health").status_code, 401)
        self.assertEqual(
            self.client.get("/api/admin/health", headers=self.headers).status_code, 200
        )

    def test_admin_metrics_include_disk_and_queue(self):
        result = self.client.get("/api/admin/metrics", headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertIn("disk_used_percent", result.json())
        self.assertEqual(result.json()["queue"]["retry"], 0)

    def test_stale_heartbeat_refuses_new_credentials(self):
        for heartbeat in (None, "NaN", str(time.time() - 500)):
            self.cache.get.return_value = heartbeat
            response = self.client.post(
                "/api/deposit", json={"email": self.email, "password": secrets.token_urlsafe()}
            )
            self.assertEqual(response.json()["status"], "degraded")
        self.cache.rpush.assert_not_called()
        with store.connect(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM pending_credentials").fetchone())

    def test_legacy_region_task_explains_the_limit_without_rewriting_history(self):
        run, token = store.create_task_run(
            self.db, self.cipher, self.email, "verify", secrets.token_urlsafe()
        )
        store.update_task(
            self.db,
            run,
            state="manual_required",
            error_type="deterministic_failure",
            hint="失败签名 product:region_unavailable，需排查页面流程后手动重排",
        )
        data = self.client.get(
            "/api/tasks/" + run, headers={"Authorization": "Bearer " + token}
        ).json()
        self.assertEqual(data["error_type"], "region_unavailable")
        self.assertIn("地区", data["msg"])
        self.assertNotIn("重排", data["hint"])
        self.assertEqual(
            store.task_for_token(self.db, run, token)["error_type"], "deterministic_failure"
        )

    def test_lobby_shows_no_raw_logs_or_account_identifiers(self):
        marker = secrets.token_hex()
        info = json.dumps(
            {
                "started_at": int(time.time()) - 5,
                "finished_at": int(time.time()) - 2,
                "duration_seconds": 3,
                "mode": "claim",
                "run_id": marker,
                "status": marker,
                "account_ref": marker,
            }
        )
        self.cache.get.return_value = info
        self.cache.lrange.return_value = [marker]
        response = self.client.get("/api/active_task/logs")
        self.assertTrue(response.json()["active"])
        self.assertNotIn(marker, response.text)
        self.assertNotIn("account_ref", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.cache.lrange.assert_not_called()

    def test_standby_does_not_claim_the_cycle_is_complete(self):
        for raw in (None, "[1]", "null", "bad-json", '{"started_at":1}'):
            self.cache.get.return_value = raw
            data = self.client.get("/api/active_task/logs").json()
            self.assertFalse(data["active"])
            self.assertNotIn("均已完成", data["msg"])

    def test_task_requires_own_token_and_verification_can_only_be_confirmed_once(self):
        run, token = self.verify()
        headers = {"Authorization": "Bearer " + token}
        for h in ({}, self.headers):
            self.assertEqual(self.client.get("/api/tasks/" + run, headers=h).status_code, 401)
        self.assertEqual(self.client.get("/api/tasks/" + run, headers=headers).status_code, 200)
        for status in (200, 401):
            response = self.client.post(
                "/api/confirm_success", headers=headers, json={"task_id": run}
            )
            self.assertEqual(response.status_code, status)

    def test_save_failure_does_not_leave_orphaned_credential(self):
        self.cache.get.return_value = str(time.time())
        self.cache.rpush.side_effect = redis.ConnectionError()
        res = self.client.post(
            "/api/deposit", json={"email": self.email, "password": secrets.token_urlsafe()}
        )
        self.assertEqual(res.status_code, 503)
        with store.connect(self.db) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM pending_credentials").fetchone()[0], 0
            )
            self.assertEqual(conn.execute("SELECT state FROM task_runs").fetchone()[0], "failed")

    def test_deploy_pause_and_breaker_do_not_create_tasks(self):
        for paused in ("deploy:pause", "breaker:proxy_pool"):
            self.cache.exists.side_effect = lambda key: int(key == paused)
            res = self.client.post(
                "/api/deposit", json={"email": self.email, "password": secrets.token_urlsafe()}
            )
            self.assertEqual(res.json()["status"], "degraded")
        self.cache.rpush.assert_not_called()
        with store.connect(self.db) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM task_runs").fetchall())

    def test_cache_offline_is_explicit(self):
        self.cache.incr.side_effect = redis.ConnectionError()
        self.cache.ping.side_effect = redis.ConnectionError()
        self.assertEqual(self.client.get("/api/system_stats").status_code, 503)
        self.assertEqual(self.client.get("/health/ready").status_code, 503)
        self.assertEqual(self.client.get("/health/live").status_code, 200)

    def test_only_confirmed_claims_update_health(self):
        run, token = self.verify()
        store.confirm_pending_account(self.db, run, token)
        self.cache.get.return_value = "NaN"
        snapshot = self.client.get("/api/system_stats").json()
        self.assertIsNone(snapshot["last_success_age_seconds"])
        self.assertIsNone(snapshot["worker_heartbeat_age_seconds"])
        claim, _ = store.create_task_run(self.db, self.cipher, self.email, "claim")
        store.update_task(self.db, claim, state="succeeded")
        self.assertIsNone(self.main._alert_snapshot()["last_success_age_seconds"])
        store.record_game_result(self.db, claim, "A", "claimed")
        self.assertIsNotNone(self.main._alert_snapshot()["last_success_age_seconds"])

    def test_report_matches_existing_evidence_and_is_idempotent(self):
        run, token = self.verify()
        store.confirm_pending_account(self.db, run, token)
        claim, _ = store.create_task_run(self.db, self.cipher, self.email, "claim")
        store.update_task(self.db, claim, state="running")
        payload = {"run_id": claim, "email": self.email, "game_title": "A", "image_filename": ""}
        path = "/api/report_game"
        self.assertEqual(self.client.post(path, json=payload).status_code, 401)
        self.assertEqual(
            self.client.post(path, headers=self.headers, json=payload).status_code, 409
        )
        store.record_game_result(self.db, claim, "A", "owned")
        for bad in ({"email": "other@example.invalid"}, {"run_id": run}, {"game_title": "B"}):
            res = self.client.post(path, headers=self.headers, json={**payload, **bad})
            self.assertEqual(res.status_code, 409)
        for expected in ("recorded", "skipped"):
            res = self.client.post(path, headers=self.headers, json=payload)
            self.assertEqual(res.json()["status"], expected)
        with store.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT status FROM task_game_results").fetchone()[0], "owned"
            )

    def test_worker_cannot_erase_account(self):
        run, token = self.verify()
        store.confirm_pending_account(self.db, run, token)
        for h, status in [({}, 401), (self.headers, 410)]:
            response = self.client.post("/api/nuke_account", json={"email": self.email}, headers=h)
            self.assertEqual(response.status_code, status)
        self.assertIsNotNone(store.get_account(self.db, self.email))

    def test_manual_image_expires_with_session(self):
        sid = secrets.token_hex(20)
        image = self.root / (sid + ".jpg")
        image.write_bytes(b"test")
        path = "/manual_login/" + sid + ".jpg"
        self.assertEqual(self.client.get(path).status_code, 404)
        self.cache.exists.return_value = 1
        self.cache.get.return_value = json.dumps(
            {"status": "waiting", "msg": "ok", "url": "private", "email": self.email}
        )
        res = self.client.get(path)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["cache-control"], "no-store")
        status = self.client.get("/api/manual_login/status/" + sid).json()
        self.assertEqual(status, {"status": "waiting", "msg": "ok"})
        self.cache.get.return_value = '{"status":"success"}'
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(
            self.client.post(
                "/api/manual_login/control", json={"type": "click", "session_id": sid}
            ).status_code,
            404,
        )

    def test_promotion_cache_never_outlives_window(self):
        end = datetime.now(timezone.utc) + timedelta(minutes=4)
        self.cache.get.return_value = '[{"promotion_end":"2000-01-01T00:00:00Z"}]'
        with patch.object(
            self.main,
            "_fetch_current_free_game_samples",
            return_value=[[{"promotion_end": end.isoformat()}]],
        ):
            result = self.client.get("/api/free_games").json()
        self.assertFalse(result["cached"])
        self.assertLessEqual(self.cache.set.call_args.kwargs["ex"], 240)

    def test_password_validation_never_echoes_input(self):
        supplied = secrets.token_urlsafe(600)
        res = self.client.post("/api/session", json={"email": self.email, "password": supplied})
        self.assertEqual(res.status_code, 422)
        self.assertNotIn(supplied, res.text)
