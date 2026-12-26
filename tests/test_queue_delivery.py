"""默认使用 fakeredis。容器验证时只接受专用临时 Unix 套接字。"""

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import redis
from cryptography.fernet import Fernet

from app import secure_store as store
from app.queue_ops import parse_run_id, publish_due, release_owned


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = str(Path(tmp.name) / "test.db")
        store.ensure_schema(self.db)
        socket = os.environ.get("KIOSK_TEST_REDIS_SOCKET")
        if socket:
            if socket != "/test-redis/kiosk-test.sock":
                raise ValueError("仅可使用隔离容器内的测试套接字")
            self.r = redis.Redis(unix_socket_path=socket, decode_responses=True)
        else:
            import fakeredis

            self.r = fakeredis.FakeRedis(decode_responses=True)
        self.addCleanup(self.r.close)
        with patch.dict(os.environ, {"DATA_DIR": tmp.name, "INTERNAL_API_TOKEN_FILE": ""}):
            import worker
        self.worker = worker
        changes = patch.multiple(worker, r=self.r, DB_PATH=self.db)
        changes.start()
        self.addCleanup(changes.stop)
        self.addCleanup(
            self.r.delete, "task_queue", worker.SCHEDULED_TASK_QUEUE, worker.RETRY_QUEUE
        )
        self.run_id = str(uuid.uuid4())
        self.key = "task_lock:" + self.run_id
        self.payload = json.dumps({"run_id": self.run_id})

    def test_old_owner_cannot_release_replaced_lock(self):
        self.r.set(self.key, "new", ex=10)
        self.assertFalse(release_owned(self.r, self.key, "old"))
        self.assertEqual(self.r.get(self.key), "new")
        self.assertTrue(release_owned(self.r, self.key, "new"))

    def test_publish_is_atomic_and_only_once(self):
        queue = self.worker.RETRY_QUEUE
        self.r.zadd(queue, {self.payload: 10})
        self.assertFalse(publish_due(self.r, queue, self.payload, 9, self.run_id))
        self.assertTrue(publish_due(self.r, queue, self.payload, 10, self.run_id))
        self.assertFalse(publish_due(self.r, queue, self.payload, 10, self.run_id))
        self.assertEqual(self.r.lrange("task_queue", 0, -1), [self.payload])

    def test_broken_destination_preserves_scheduled_entry(self):
        queue = self.worker.RETRY_QUEUE
        self.r.zadd(queue, {self.payload: 10})
        self.r.set("task_queue", "wrong-type", ex=10)
        with self.assertRaises(redis.ResponseError):
            publish_due(self.r, queue, self.payload, 10, self.run_id)
        self.assertEqual(self.r.zscore(queue, self.payload), 10)

    def task(self, state):
        cipher = store.CredentialCipher([Fernet.generate_key().decode()])
        run, _ = store.create_task_run(
            self.db, cipher, self.run_id + "@example.invalid", "verify", uuid.uuid4().hex
        )
        store.update_task(self.db, run, state=state)
        payload = json.dumps({"run_id": run, "ignored": "must not reach queue"})
        self.r.zadd(self.worker.RETRY_QUEUE, {payload: 1})
        return run, payload

    def test_duplicate_delayed_message_cannot_resurrect_terminal_task(self):
        run, _ = self.task("manual_required")
        self.assertEqual(self.worker.move_due_retry_tasks(), 0)
        self.assertEqual(self.r.llen("task_queue"), 0)
        self.assertEqual(self.r.zcard(self.worker.RETRY_QUEUE), 0)
        self.assertTrue(store.task_run_is_terminal(self.db, run))

    def test_dispatch_only_carries_id_and_handles_bad_payload(self):
        run, _ = self.task("deferred")
        self.r.zadd(self.worker.RETRY_QUEUE, {"[]": 1, "{": 1, "null": 1})
        self.assertEqual(self.worker.move_due_retry_tasks(), 1)
        self.assertEqual(json.loads(self.r.lpop("task_queue")), {"run_id": run})
        self.assertEqual(self.worker.move_due_retry_tasks(), 0)

    def test_retry_recovers_if_redis_write_fails_after_sqlite(self):
        run, payload = self.task("deferred")
        self.r.set("task_queue", "wrong-type", ex=10)
        with self.assertRaises(redis.ResponseError):
            self.worker.move_due_retry_tasks()
        self.assertEqual(self.r.zscore(self.worker.RETRY_QUEUE, payload), 1)
        self.r.delete("task_queue")
        self.assertEqual(self.worker.move_due_retry_tasks(), 1)
        self.assertEqual(parse_run_id(self.r.lpop("task_queue")), run)

    def test_delayed_task_cannot_replace_other_lock(self):
        run, payload = self.task("deferred")
        lock = "task_lock:" + store.account_ref(self.run_id + "@example.invalid")
        self.r.set(lock, "different", ex=10)
        self.assertEqual(self.worker.move_due_retry_tasks(), 0)
        self.assertEqual(self.r.get(lock), "different")
        self.assertGreater(self.r.zscore(self.worker.RETRY_QUEUE, payload), 1)
        self.assertFalse(store.task_run_is_terminal(self.db, run))
