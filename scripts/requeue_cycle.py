"""为当前周期尚未领到的账号重新排期（在 web 容器内运行）。

    docker compose exec -T web python3 scripts/requeue_cycle.py --dry-run
    docker compose exec -T web python3 scripts/requeue_cycle.py --limit 1
    docker compose exec -T web python3 scripts/requeue_cycle.py --batch 5 --interval 600

排除本周期所有游戏均已确认、已写入完成记录、需人工处理或当前有在途任务
（scheduled/queued/running/deferred）的账号。target_games 置为 {}，
由 worker 依据订单历史自动补齐全部缺失游戏。
适用于修复上线后补跑那些已经耗尽自动尝试次数的账号；不会改动已有记录。
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import redis  # noqa: E402

from app.secure_store import (  # noqa: E402
    MANUAL_ERRORS,
    NON_RETRIABLE_CYCLE_ERRORS,
    SUCCESSFUL_GAME_STATES,
    account_ref,
    hash_token,
    utc_now,
)

IN_FLIGHT = ("scheduled", "queued", "running", "deferred")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", type=int, default=int(os.getenv("CLAIM_BATCH_SIZE", "5")))
    parser.add_argument("--interval", type=int, default=600, help="批次间隔秒数")
    parser.add_argument("--delay", type=int, default=60, help="首批延迟秒数")
    parser.add_argument("--limit", type=int, default=0, help="最多排期多少个账号，0 表示不限")
    parser.add_argument("--email-prefix", default="", help="只处理邮箱以此开头的账号")
    parser.add_argument(
        "--include-non-retriable",
        action="store_true",
        help="允许重新评估已修复的流程错误。不能覆盖账号验证、地区限制或人工处理状态。",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.limit < 0 or args.batch < 1 or args.interval < 0 or args.delay < 0:
        parser.error("批次必须为正数，其余参数不能为负")
    db = Path(os.getenv("DATA_DIR", "/app/data")) / "kiosk.db"
    mode = "ro" if args.dry_run else "rw"
    conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode={mode}", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN" if args.dry_run else "BEGIN IMMEDIATE")
    state = conn.execute(
        "SELECT cycle_id, games_json FROM promotion_state WHERE singleton_id=1"
    ).fetchone()
    if not state:
        conn.close()
        print("没有活动周期")
        return 1
    cycle = state["cycle_id"]
    expected_games = json.loads(state["games_json"])
    expected_titles = [str(game.get("title", "")) for game in expected_games if game.get("title")]
    retry_data = json.dumps(
        {"cycle_id": cycle, "target_games": {}, "expected_games": expected_games},
        ensure_ascii=True,
    )
    skip_errors = (
        (MANUAL_ERRORS | {"region_unavailable"})
        if args.include_non_retriable
        else NON_RETRIABLE_CYCLE_ERRORS
    )
    rows = conn.execute(
        f"""
        SELECT a.email, tr.state, tr.error_type
        FROM accounts a
        JOIN claim_cycle_assignments s ON s.email=a.email AND s.cycle_id=?
        JOIN task_runs tr ON tr.run_id=s.run_id
        WHERE a.credential_ciphertext IS NOT NULL
          AND tr.state='failed'
          AND instr(lower(a.email),lower(?))=1
          AND NOT EXISTS (SELECT 1 FROM claim_cycle_completions c
                          WHERE c.email=a.email AND c.cycle_id=?)
          AND NOT EXISTS (SELECT 1 FROM task_runs t WHERE t.email=a.email
                          AND t.state IN ({",".join("?" * len(IN_FLIGHT))}))
        ORDER BY a.email
        """,
        (cycle, args.email_prefix, cycle, *IN_FLIGHT),
    ).fetchall()
    # 只跳过"本周期所有预期游戏都已 claimed/owned"的账号。
    # 不能因为某一款游戏已领取就跳过整个账号：免费游戏每周通常有 2 个，
    # 常见的真实状态是 Firestone 已入库、Bread 仍 unconfirmed，这类账号必须补跑。
    filtered = []
    for row in rows:
        if row["error_type"] in skip_errors:
            continue
        confirmed = set()
        for result in conn.execute(
            """SELECT g.game_title, g.status
               FROM task_runs t JOIN task_game_results g ON g.run_id=t.run_id
               WHERE t.email=? AND t.mode='claim'
                 AND CASE WHEN json_valid(t.retry_data)
                          THEN json_extract(t.retry_data,'$.cycle_id') END=?""",
            (row["email"], cycle),
        ):
            if result["status"] in SUCCESSFUL_GAME_STATES:
                confirmed.add(result["game_title"].strip().casefold())
        missing = [title for title in expected_titles if title.strip().casefold() not in confirmed]
        if missing:
            filtered.append(row)
    rows = filtered
    if args.limit:
        rows = rows[: args.limit]

    start = int(time.time()) + args.delay
    plan = [
        (row["email"], start + (i // max(args.batch, 1)) * args.interval)
        for i, row in enumerate(rows)
    ]
    for email, at in plan:
        print(f"{account_ref(email)} {time.strftime('%H:%M', time.gmtime(at))}Z")
    if args.dry_run or not plan:
        conn.close()
        print(f"dry_run={args.dry_run} candidates={len(plan)}")
        return 0

    r = redis.Redis(host=os.getenv("REDIS_HOST", "redis"), port=6379, decode_responses=True)
    now = utc_now()
    runs = []
    with conn:
        for email, at in plan:
            run_id = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO task_runs(run_id, email, mode, state, access_token_hash, retry_data, created_at, updated_at)
                   VALUES (?, ?, 'claim', 'scheduled', ?, ?, ?, ?)""",
                (run_id, email, hash_token(secrets.token_urlsafe(32)), retry_data, now, now),
            )
            conn.execute(
                "UPDATE claim_cycle_assignments SET run_id=?, scheduled_for=? WHERE email=? AND cycle_id=?",
                (run_id, at, email, cycle),
            )
            runs.append((run_id, at))
    conn.close()
    r.zadd(
        "task_scheduled_queue",
        {
            json.dumps({"run_id": run_id}, ensure_ascii=True, separators=(",", ":")): at
            for run_id, at in runs
        },
    )
    print(
        f"scheduled={len(runs)} first={time.strftime('%H:%M', time.gmtime(runs[0][1]))}Z "
        f"last={time.strftime('%H:%M', time.gmtime(runs[-1][1]))}Z"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
