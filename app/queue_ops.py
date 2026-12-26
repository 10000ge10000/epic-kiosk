"""任务锁及队列的原子操作， Redis 只存运行 ID。"""

from __future__ import annotations

import json

DEPLOY_PAUSE = "deploy:pause"


def release_owned(client, key: str, owner: str) -> bool:
    """旧任务或超时的调度器不得释放新持有者的锁。"""
    return bool(
        client.eval(
            """if redis.call('GET', KEYS[1]) == ARGV[1] then
               return redis.call('DEL', KEYS[1])
           end
           return 0""",
            1,
            key,
            owner,
        )
    )


def publish_due(client, queue: str, member: str, now: int, run_id: str) -> bool:
    """先入主队列再移除定时记录。写入失败时仍能找到原任务。"""
    return bool(
        client.eval(
            """local score = redis.call('ZSCORE', KEYS[1], ARGV[1])
           if not score or tonumber(score) > tonumber(ARGV[2]) then return 0 end
           redis.call('RPUSH', KEYS[2], ARGV[3])
           redis.call('ZREM', KEYS[1], ARGV[1])
           return 1""",
            2,
            queue,
            "task_queue",
            member,
            now,
            json.dumps({"run_id": run_id}),
        )
    )


def parse_run_id(payload: str) -> str:
    entry = json.loads(payload)
    run_id = entry.get("run_id") if isinstance(entry, dict) else None
    if not isinstance(run_id, str) or not run_id.strip() or len(run_id) > 128:
        raise ValueError("Missing task identifier")
    return run_id
