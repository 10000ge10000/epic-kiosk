from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from contextlib import suppress
import sqlite3
import uuid
from typing import Any
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}$")
TERMINAL_TASK_STATES = frozenset({"succeeded", "failed", "manual_required"})
SUCCESSFUL_GAME_STATES = frozenset({"claimed", "owned"})
GAME_STATES = SUCCESSFUL_GAME_STATES | {"failed", "deferred", "unconfirmed", "region_unavailable"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_email(value: str) -> str:
    email = value.strip().lower()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        raise ValueError("Invalid email address")
    return email


def account_ref(email: str) -> str:
    return hashlib.sha256(normalize_email(email).encode("utf-8")).hexdigest()[:12]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def read_secret(env_name: str, file_env_name: str) -> str:
    file_name = os.getenv(file_env_name, "").strip()
    if file_name:
        return Path(file_name).read_text(encoding="utf-8").strip()
    return os.getenv(env_name, "").strip()


class CredentialError(RuntimeError):
    pass


class CredentialCipher:
    def __init__(self, keys: list[str]):
        if not keys:
            raise CredentialError("No credential encryption key is configured")
        try:
            fernets = [Fernet(key.encode("ascii")) for key in keys]
        except (ValueError, TypeError) as exc:
            raise CredentialError("Credential encryption key is invalid") from exc
        self._cipher = MultiFernet(fernets)

    @classmethod
    def from_environment(cls) -> "CredentialCipher":
        raw = read_secret("EPIC_CREDENTIAL_KEYS", "EPIC_CREDENTIAL_KEYS_FILE")
        keys = [line.strip() for line in raw.splitlines() if line.strip()]
        return cls(keys)

    def encrypt(self, value: str) -> str:
        if not value:
            raise CredentialError("Credential must not be empty")
        return self._cipher.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, value: str) -> str:
        try:
            return self._cipher.decrypt(value.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError) as exc:
            raise CredentialError("Credential cannot be decrypted") from exc

    def rotate(self, value: str) -> str:
        try:
            return self._cipher.rotate(value.encode("ascii")).decode("ascii")
        except (InvalidToken, UnicodeError, ValueError) as exc:
            raise CredentialError("Credential cannot be rotated") from exc


_WAL_READY = False


def connect(db_path: str) -> sqlite3.Connection:
    global _WAL_READY
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    if not _WAL_READY:
        # 默认的 delete 模式下写事务会拿 EXCLUSIVE 锁、阻塞所有读者，
        # 而 web 与 worker 是两个容器并发读写同一个库文件。
        # WAL 是持久化在库文件头里的，设置一次即对两端永久生效。
        with suppress(sqlite3.Error):
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        _WAL_READY = True
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def ensure_schema(db_path: str) -> None:
    with connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                email TEXT PRIMARY KEY,
                password TEXT,
                auth_method TEXT DEFAULT 'password',
                login_updated_at TEXT,
                login_expires_hint TEXT
            )
            """
        )
        account_columns = _columns(conn, "accounts")
        additions = {
            "credential_ciphertext": "TEXT",
            "credential_version": "INTEGER NOT NULL DEFAULT 1",
            "profile_id": "TEXT",
            "access_token_hash": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in account_columns:
                conn.execute(f'ALTER TABLE accounts ADD COLUMN "{name}" {declaration}')

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT,
                game_title TEXT,
                image_url TEXT,
                claim_time TEXT
            );
            CREATE TABLE IF NOT EXISTS task_runs (
                run_id TEXT PRIMARY KEY,
                email TEXT NOT NULL,
                mode TEXT NOT NULL CHECK(mode IN ('verify', 'claim')),
                state TEXT NOT NULL,
                access_token_hash TEXT NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 0,
                parent_run_id TEXT,
                retry_data TEXT NOT NULL DEFAULT '{}',
                error_type TEXT,
                status_message TEXT,
                hint TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(parent_run_id) REFERENCES task_runs(run_id)
            );
            CREATE INDEX IF NOT EXISTS idx_task_runs_email_created
                ON task_runs(email, created_at DESC);

            CREATE TABLE IF NOT EXISTS pending_credentials (
                run_id TEXT PRIMARY KEY,
                email TEXT NOT NULL,
                credential_ciphertext TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY(run_id) REFERENCES task_runs(run_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS task_game_results (
                run_id TEXT NOT NULL,
                game_title TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(run_id, game_title),
                FOREIGN KEY(run_id) REFERENCES task_runs(run_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS shared_promotion_namespaces (
                namespace TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS promotion_state (
                singleton_id INTEGER PRIMARY KEY CHECK(singleton_id = 1),
                cycle_id TEXT NOT NULL,
                games_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS claim_cycle_assignments (
                email TEXT NOT NULL,
                cycle_id TEXT NOT NULL,
                run_id TEXT NOT NULL UNIQUE,
                scheduled_for INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(email, cycle_id),
                FOREIGN KEY(email) REFERENCES accounts(email) ON DELETE CASCADE,
                FOREIGN KEY(run_id) REFERENCES task_runs(run_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_cycle_assignments_schedule
                ON claim_cycle_assignments(cycle_id, scheduled_for);

            CREATE TABLE IF NOT EXISTS claim_cycle_completions (
                email TEXT NOT NULL,
                cycle_id TEXT NOT NULL,
                expected_games_json TEXT NOT NULL,
                run_id TEXT NOT NULL,
                completed_at TEXT NOT NULL,
                PRIMARY KEY(email, cycle_id),
                FOREIGN KEY(email) REFERENCES accounts(email) ON DELETE CASCADE,
                FOREIGN KEY(run_id) REFERENCES task_runs(run_id)
            );
            """
        )


@dataclass(frozen=True)
class TaskContext:
    run_id: str
    email: str
    password: str
    profile_id: str
    mode: str
    attempt: int
    retry_data: dict[str, object]

    @property
    def account_ref(self) -> str:
        return account_ref(self.email)


def get_account(db_path: str, email: str) -> sqlite3.Row | None:
    with connect(db_path) as conn:
        return conn.execute("SELECT * FROM accounts WHERE email=?", (normalize_email(email),)).fetchone()


def verify_account_password(
    db_path: str, cipher: CredentialCipher, email: str, password: str
) -> bool:
    row = get_account(db_path, email)
    if not row or not row["credential_ciphertext"]:
        return False
    actual = cipher.decrypt(row["credential_ciphertext"])
    return secrets.compare_digest(actual.encode("utf-8"), password.encode("utf-8"))


def create_task_run(
    db_path: str,
    cipher: CredentialCipher,
    email: str,
    mode: str,
    password: str | None = None,
    parent_run_id: str | None = None,
    attempt: int = 0,
) -> tuple[str, str]:
    email = normalize_email(email)
    if mode not in {"verify", "claim"}:
        raise ValueError("Unsupported task mode")
    run_id = str(uuid.uuid4())
    access_token = secrets.token_urlsafe(32)
    now = utc_now()
    with connect(db_path) as conn:
        conn.execute("DELETE FROM pending_credentials WHERE expires_at <= ?", (now,))
        account = conn.execute(
            "SELECT email, profile_id FROM accounts WHERE email=?", (email,)
        ).fetchone()
        if mode == "claim" and not account:
            raise ValueError("Account does not exist")
        conn.execute(
            """
            INSERT INTO task_runs (
                run_id, email, mode, state, access_token_hash, attempt,
                parent_run_id, created_at, updated_at
            ) VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?)
            """,
            (run_id, email, mode, hash_token(access_token), attempt, parent_run_id, now, now),
        )
        if password is not None:
            expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(timespec="seconds")
            conn.execute(
                """
                INSERT INTO pending_credentials(
                    run_id, email, credential_ciphertext, profile_id, expires_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    email,
                    cipher.encrypt(password),
                    account["profile_id"] if account and account["profile_id"] else str(uuid.uuid4()),
                    expires_at,
                ),
            )
    return run_id, access_token


def load_task_context(db_path: str, cipher: CredentialCipher, run_id: str) -> TaskContext:
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT tr.*, pc.credential_ciphertext AS pending_ciphertext,
                   a.credential_ciphertext AS account_ciphertext,
                   COALESCE(pc.profile_id, a.profile_id) AS resolved_profile_id
            FROM task_runs tr
            LEFT JOIN pending_credentials pc ON pc.run_id=tr.run_id
            LEFT JOIN accounts a ON a.email=tr.email
            WHERE tr.run_id=?
            """,
            (run_id,),
        ).fetchone()
        if not row:
            raise KeyError("Task does not exist")
        pending = conn.execute(
            "SELECT expires_at FROM pending_credentials WHERE run_id=?", (run_id,)
        ).fetchone()
        if pending and pending["expires_at"] <= utc_now():
            conn.execute("DELETE FROM pending_credentials WHERE run_id=?", (run_id,))
            conn.commit()
            raise CredentialError("Task credential has expired")
        # 验证只能使用这次提交的凭据。过期或撤销后，不能回退到旧账号。
        ciphertext = row["pending_ciphertext"] if row["mode"] == "verify" else row["account_ciphertext"]
        if not ciphertext:
            raise CredentialError("Task credential is unavailable")
        profile_id = row["resolved_profile_id"] or str(uuid.uuid4())
        retry_data = json.loads(row["retry_data"] or "{}")
    return TaskContext(
        run_id=row["run_id"],
        email=row["email"],
        password=cipher.decrypt(ciphertext),
        profile_id=profile_id,
        mode=row["mode"],
        attempt=row["attempt"],
        retry_data=retry_data,
    )


def update_task(
    db_path: str,
    run_id: str,
    *,
    state: str | None = None,
    error_type: str | None = None,
    status_message: str | None = None,
    hint: str | None = None,
    retry_data: dict[str, object] | None = None,
    expected_state: str | None = None,
) -> bool:
    """在同一条 SQL 内判断当前状态并写入，迟到的消息不覆盖终态。"""
    fields: list[str] = ["updated_at=?"]
    values: list[object] = [utc_now()]
    for name, value in (
        ("state", state),
        ("error_type", error_type),
        ("status_message", status_message),
        ("hint", hint),
    ):
        if value is not None:
            fields.append(f"{name}=?")
            values.append(value)
    if retry_data is not None:
        fields.append("retry_data=?")
        values.append(json.dumps(retry_data, ensure_ascii=True, sort_keys=True))
    if state == "running":
        fields.append("started_at=?")
        values.append(utc_now())
    if state in {"scheduled", "queued", "running", "deferred"}:
        fields.append("finished_at=NULL")
    if state in {"running", "queued", "succeeded"}:
        if error_type is None:
            fields.append("error_type=NULL")
        if hint is None:
            fields.append("hint=NULL")
    if state in TERMINAL_TASK_STATES:
        fields.append("finished_at=?")
        values.append(utc_now())
    marks = ",".join("?" for _ in TERMINAL_TASK_STATES)
    where = f"run_id=? AND state NOT IN ({marks})"
    values.extend([run_id, *sorted(TERMINAL_TASK_STATES)])
    if expected_state is not None:
        where += " AND state=?"
        values.append(expected_state)
    with connect(db_path) as conn:
        cursor = conn.execute(f"UPDATE task_runs SET {', '.join(fields)} WHERE {where}", values)
        if cursor.rowcount != 1:
            if not conn.execute("SELECT 1 FROM task_runs WHERE run_id=?", (run_id,)).fetchone():
                raise KeyError("Task does not exist")
            return False
        if state in {"failed", "manual_required"}:
            conn.execute("DELETE FROM pending_credentials WHERE run_id=?", (run_id,))
    return True


def task_for_token(db_path: str, run_id: str, token: str) -> sqlite3.Row | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM task_runs WHERE run_id=?", (run_id,)).fetchone()
    if not row or not secrets.compare_digest(row["access_token_hash"], hash_token(token)):
        return None
    return row


def issue_account_token(db_path: str, email: str) -> str:
    token = secrets.token_urlsafe(32)
    with connect(db_path) as conn:
        cursor = conn.execute(
            "UPDATE accounts SET access_token_hash=? WHERE email=?",
            (hash_token(token), normalize_email(email)),
        )
        if cursor.rowcount != 1:
            raise KeyError("Account does not exist")
    return token


def account_for_token(db_path: str, token: str) -> sqlite3.Row | None:
    with connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM accounts WHERE access_token_hash=?", (hash_token(token),)
        ).fetchone()


def confirm_pending_account(db_path: str, run_id: str, token: str) -> str:
    with connect(db_path) as conn:
        # 令牌验证、落库和一次性凭据消费必须串行。并发确认只能成功一次。
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM task_runs WHERE run_id=?", (run_id,)).fetchone()
        if (
            not row
            or row["mode"] != "verify"
            or row["state"] != "succeeded"
            or not secrets.compare_digest(row["access_token_hash"], hash_token(token))
        ):
            raise PermissionError("Task cannot be confirmed")
        pending = conn.execute(
            "SELECT * FROM pending_credentials WHERE run_id=? AND email=?", (run_id, row["email"])
        ).fetchone()
        if not pending:
            raise KeyError("Pending credential does not exist")
        if pending["expires_at"] <= utc_now():
            conn.execute("DELETE FROM pending_credentials WHERE run_id=?", (run_id,))
            conn.commit()
            raise PermissionError("Pending credential has expired")
        profile_id = pending["profile_id"]
        conn.execute(
            """
            INSERT INTO accounts (
                email, password, auth_method, credential_ciphertext,
                credential_version, profile_id
            ) VALUES (?, NULL, 'password', ?, 1, ?)
            ON CONFLICT(email) DO UPDATE SET
                password=NULL,
                credential_ciphertext=excluded.credential_ciphertext,
                credential_version=excluded.credential_version,
                profile_id=COALESCE(accounts.profile_id, excluded.profile_id)
            """,
            (
                row["email"],
                pending["credential_ciphertext"],
                profile_id,
            ),
        )
        conn.execute("DELETE FROM pending_credentials WHERE run_id=?", (run_id,))
    return row["email"]


def record_game_result(
    db_path: str,
    run_id: str,
    game_title: str,
    status: str,
    detail: str | None = None,
    *,
    overwrite: bool = True,
) -> None:
    if status not in GAME_STATES:
        raise ValueError("Unsupported game result")
    conflict_clause = (
        """ON CONFLICT(run_id, game_title) DO UPDATE SET
                status=excluded.status, detail=excluded.detail, updated_at=excluded.updated_at"""
        if overwrite
        else "ON CONFLICT(run_id, game_title) DO NOTHING"
    )
    with connect(db_path) as conn:
        conn.execute(
            f"""
            INSERT INTO task_game_results(run_id, game_title, status, detail, updated_at)
            VALUES (?, ?, ?, ?, ?)
            {conflict_clause}
            """,
            (run_id, game_title, status, detail, utc_now()),
        )


def canonicalize_promotion_games(games: list[dict[str, str]]) -> list[dict[str, str]]:
    canonical: dict[str, dict[str, str]] = {}
    for game in games:
        game_id = str(game.get("id") or "").strip()
        title = str(game.get("title") or "").strip()
        if not game_id or not title:
            raise ValueError("Promotion game id and title are required")
        normalized_id = game_id.casefold()
        existing = canonical.get(normalized_id)
        if existing and existing["title"].casefold() != title.casefold():
            raise ValueError("Promotion game id is duplicated with a different title")
        entry = {"id": game_id, "title": title}
        if "promotion_start" in game or "promotion_end" in game:
            for field in ("promotion_start", "promotion_end"):
                stamp = datetime.fromisoformat(str(game.get(field)))
                if stamp.tzinfo is None:
                    raise ValueError("Promotion times must include a timezone")
                entry[field] = stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
            if entry["promotion_start"] >= entry["promotion_end"]:
                raise ValueError("Invalid promotion window")
            entry["namespace"] = str(game.get("namespace") or "").strip().casefold()
        if existing and existing != entry:
            raise ValueError("Conflicting promotion records")
        canonical[normalized_id] = entry
    if not canonical:
        raise ValueError("At least one promotion game is required")
    # 结果表按标题存储。两个不同商品同名时，单条证据不能用作两份。
    if len({item["title"].casefold() for item in canonical.values()}) != len(canonical):
        raise ValueError("Promotion titles are ambiguous")
    return [canonical[key] for key in sorted(canonical)]


def promotion_cycle_id(games: list[dict[str, str]]) -> str:
    canonical = canonicalize_promotion_games(games)
    if any("promotion_start" in g for g in canonical):
        if not all("promotion_start" in g for g in canonical):
            raise ValueError("Mixed promotion formats")
        identity = ["offer-v2", *[
            [g["namespace"], g["id"].casefold(), g["promotion_start"], g["promotion_end"]]
            for g in canonical
        ]]
    else:
        # 旧记录保留原始摘要，只有显式迁移才改变历史归属。
        identity = [game["id"].casefold() for game in canonical]
    payload = json.dumps(identity, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_active_promotion_cycle(db_path: str) -> tuple[str, list[dict[str, str]]] | None:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT cycle_id, games_json FROM promotion_state WHERE singleton_id=1"
        ).fetchone()
    if not row:
        return None
    return row["cycle_id"], canonicalize_promotion_games(json.loads(row["games_json"]))


def set_active_promotion_cycle(
    db_path: str, games: list[dict[str, str]]
) -> tuple[str, bool]:
    canonical = canonicalize_promotion_games(games)
    cycle_id = promotion_cycle_id(canonical)
    games_json = json.dumps(canonical, ensure_ascii=True, sort_keys=True)
    now = utc_now()
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT cycle_id, games_json FROM promotion_state WHERE singleton_id=1"
        ).fetchone()
        changed = not previous or previous["cycle_id"] != cycle_id
        if previous and changed and "promotion_start" in canonical[0]:
            legacy = json.loads(previous["games_json"])
            if any("promotion_start" not in g for g in legacy) and (
                {g["id"].casefold() for g in legacy} & {g["namespace"] for g in canonical}
            ):
                raise ValueError("Legacy promotion requires explicit reconciliation")
            for g in canonical:
                if g["namespace"] and any(
                    item.get("namespace") == g["namespace"] and item["id"] != g["id"]
                    for item in legacy
                ):
                    conn.execute("INSERT OR IGNORE INTO shared_promotion_namespaces VALUES (?)",
                                 (g["namespace"],))
        if len({g.get("namespace") for g in canonical}) < len(canonical):
            for g in canonical:
                ns = g.get("namespace")
                if ns and sum(x.get("namespace") == ns for x in canonical) > 1:
                    conn.execute("INSERT OR IGNORE INTO shared_promotion_namespaces VALUES (?)", (ns,))
        conn.execute(
            """
            INSERT INTO promotion_state(singleton_id, cycle_id, games_json, updated_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(singleton_id) DO UPDATE SET
                cycle_id=excluded.cycle_id,
                games_json=excluded.games_json,
                updated_at=excluded.updated_at
            """,
            (cycle_id, games_json, now),
        )
    return cycle_id, changed


def split_legacy_cycle(db_path: str, games: list[dict[str, str]], *, apply: bool = False) -> dict:
    """拆分被复用的单商品周期。默认在事务内演练，原任务时间、状态和游戏证据不变。"""
    current = canonicalize_promotion_games(games)
    if len(current) != 1 or not current[0].get("namespace"):
        raise ValueError("Expected one verified active offer")
    game = current[0]
    start = datetime.fromisoformat(game["promotion_start"])
    end = datetime.fromisoformat(game["promotion_end"])
    if not start <= datetime.now(timezone.utc) < end:
        raise ValueError("Inactive offer")
    new_id = promotion_cycle_id(current)
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute("SELECT * FROM promotion_state WHERE singleton_id=1").fetchone()
        if not active:
            raise ValueError("Missing active promotion")
        old_id = active["cycle_id"]
        if old_id == new_id:
            return {"changed": False}
        old_games = json.loads(active["games_json"])
        if (len(old_games) != 1 or old_games[0]["id"].casefold() != game["namespace"]
                or old_games[0]["title"].casefold() != game["title"].casefold()
                or promotion_cycle_id(old_games) != old_id or "promotion_start" in old_games[0]):
            raise ValueError("Legacy promotion mismatch")
        rows = conn.execute(
            """SELECT run_id, created_at, retry_data, mode, state FROM task_runs
               WHERE CASE WHEN json_valid(retry_data) THEN json_extract(retry_data,'$.cycle_id') END=?""",
            (old_id,),
        ).fetchall()
        if not rows:
            raise ValueError("Missing legacy tasks")
        mapped = {}
        for row in rows:
            if row["mode"] != "claim" or row["state"] not in TERMINAL_TASK_STATES:
                raise ValueError("Unresolved legacy task")
            data = json.loads(row["retry_data"])
            # 旧版重试记录可能只保存结束时间，不把它当作完整的新格式。
            original = data["expected_games"]
            expected = canonicalize_promotion_games(
                [{"id": item["id"], "title": item["title"]} for item in original]
            )
            if len(expected) != 1 or expected[0]["id"].casefold() != game["namespace"]:
                raise ValueError("Conflicting historical offer")
            title = expected[0]["title"].casefold()
            created = datetime.fromisoformat(row["created_at"])
            if created >= end:
                raise ValueError("Timestamp outside snapshot")
            if created >= start and title == game["title"].casefold():
                if original[0].get("promotion_end") and datetime.fromisoformat(
                    original[0]["promotion_end"]
                ) != end:
                    raise ValueError("Current promotion expiry mismatch")
                target = new_id
                data["legacy_expected_games"] = original
                data["expected_games"] = current
            else:
                # 历史活动没有可核实的商品编号和起止时间，单独归档，禁止冒充现行商品。
                target = "archive:" + hashlib.sha256(
                    json.dumps([old_id, title]).encode()
                ).hexdigest()
            data["legacy_cycle_id"] = old_id
            data["cycle_id"] = target
            mapped[row["run_id"]] = (target, title)
            conn.execute("UPDATE task_runs SET retry_data=? WHERE run_id=?",
                         (json.dumps(data, sort_keys=True), row["run_id"]))
        counts = {}
        for table in ("claim_cycle_assignments", "claim_cycle_completions"):
            entries = conn.execute(f"SELECT * FROM {table} WHERE cycle_id=?", (old_id,)).fetchall()
            counts[table] = len(entries)
            for entry in entries:
                run = entry["run_id"]
                target, title = mapped[run]
                if table == "claim_cycle_completions":
                    expected = json.loads(entry["expected_games_json"])
                    if len(expected) != 1 or expected[0]["title"].casefold() != title:
                        raise ValueError("Completion mismatch")
                    evidence = conn.execute(
                        """SELECT game_title FROM task_game_results WHERE run_id=?
                           AND status IN ('claimed','owned')""", (run,)
                    ).fetchall()
                    if title not in {x[0].strip().casefold() for x in evidence}:
                        raise ValueError("Completion lacks direct evidence")
                    if target == new_id:
                        conn.execute("""UPDATE claim_cycle_completions SET expected_games_json=?
                                        WHERE cycle_id=? AND run_id=?""",
                                     (json.dumps(current, sort_keys=True), old_id, run))
                conn.execute(f"UPDATE {table} SET cycle_id=? WHERE cycle_id=? AND run_id=?",
                             (target, old_id, run))
        conn.execute("INSERT OR IGNORE INTO shared_promotion_namespaces VALUES (?)",
                     (game["namespace"],))
        conn.execute("UPDATE promotion_state SET cycle_id=?,games_json=?,updated_at=? WHERE singleton_id=1",
                     (new_id, json.dumps(current, sort_keys=True), utc_now()))
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Foreign key check failed")
        result = dict(changed=True, applied=apply, tasks=len(mapped),
                      groups=len(set(t[0] for t in mapped.values())), **counts)
        if not apply:
            conn.rollback()
        return result


def needs_order_review(conn: sqlite3.Connection, cycle_id: str) -> bool:
    # 旧订单只按 namespace 证明归属。已知复用时禁止据此自动认领。
    return bool(conn.execute(
        """SELECT 1 FROM promotion_state p, json_each(p.games_json) g
           JOIN shared_promotion_namespaces n ON n.namespace=json_extract(g.value,'$.namespace')
           WHERE p.cycle_id=? LIMIT 1""", (cycle_id,)
    ).fetchone())


def create_cycle_assignments(
    db_path: str,
    cycle_id: str,
    expected_games: list[dict[str, str]],
    *,
    start_at: int,
    batch_size: int,
    batch_interval_seconds: int,
    session_only: bool = False,
    limit: int | None = None,
) -> list[tuple[str, int]]:
    if batch_size < 1 or batch_interval_seconds < 0:
        raise ValueError("Invalid claim batch configuration")
    canonical = canonicalize_promotion_games(expected_games)
    if promotion_cycle_id(canonical) != cycle_id:
        raise ValueError("Promotion cycle id does not match expected games")
    retry_data = json.dumps(
        {
            "cycle_id": cycle_id,
            "expected_games": canonical,
            "session_only": session_only,
            "target_games": [game["title"] for game in canonical],
        },
        ensure_ascii=True,
        sort_keys=True,
    )
    created: list[tuple[str, int]] = []
    now = utc_now()
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT cycle_id FROM promotion_state WHERE singleton_id=1"
        ).fetchone()
        if not active or active["cycle_id"] != cycle_id:
            raise RuntimeError("Promotion cycle changed before scheduling")
        if needs_order_review(conn, cycle_id) and not session_only:
            return []
        if session_only:
            now_utc = datetime.now(timezone.utc)
            if not all(
                g.get("promotion_start")
                and datetime.fromisoformat(g["promotion_start"]) <= now_utc
                < datetime.fromisoformat(g["promotion_end"])
                for g in canonical
            ):
                return []
        rows = conn.execute(
            """
            SELECT a.email
            FROM accounts a
            LEFT JOIN claim_cycle_completions c
              ON c.email=a.email AND c.cycle_id=?
            LEFT JOIN claim_cycle_assignments s
              ON s.email=a.email AND s.cycle_id=?
            WHERE a.credential_ciphertext IS NOT NULL
              AND c.email IS NULL AND s.email IS NULL
            ORDER BY a.email
            """,
            (cycle_id, cycle_id),
        ).fetchall()
        if limit is not None:
            rows = rows[:max(0, limit)]
        for index, row in enumerate(rows):
            run_id = str(uuid.uuid4())
            scheduled_for = int(start_at + (index // batch_size) * batch_interval_seconds)
            conn.execute(
                """
                INSERT INTO task_runs(
                    run_id, email, mode, state, access_token_hash, retry_data,
                    created_at, updated_at
                ) VALUES (?, ?, 'claim', 'scheduled', ?, ?, ?, ?)
                """,
                (run_id, row["email"], hash_token(secrets.token_urlsafe(32)), retry_data, now, now),
            )
            conn.execute(
                """
                INSERT INTO claim_cycle_assignments(
                    email, cycle_id, run_id, scheduled_for, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (row["email"], cycle_id, run_id, scheduled_for, now),
            )
            created.append((run_id, scheduled_for))
    return created


# 账号侧问题：重试不会好转，只会继续消耗账号信誉，等人工处理后再提交。
MANUAL_ERRORS = frozenset({
    "captcha_manual_required", "captcha_failed", "captcha_unsolved", "captcha_invalid",
    "cloudflare_blocked", "session_invalid", "two_factor_required", "purchase_review_required",
    "account_locked", "eula_failed", "invalid_account", "invalid_credentials", "email_not_found",
})
NON_RETRIABLE_CYCLE_ERRORS = MANUAL_ERRORS | {
    # 该账号所在地区不提供本次游戏。
    "region_unavailable",
    # 同一确定性失败签名连续出现（页面流程变化等），重试只会重复失败，需人工排查后重排。
    "deterministic_failure",
    "duplicate_task",
}
# 基础设施与调度原因造成的失败，与账号无关，不计入尝试次数。
UNCOUNTED_CYCLE_ERRORS = {"proxy_unavailable", "cycle_obsolete", "task_context_unavailable"}
CYCLE_MAX_ATTEMPTS = 6


def cycle_retry_cooldown(attempts: int, base_seconds: int) -> int:
    """前 2 次用基础冷却，之后每 2 次翻倍：4h、4h、8h、8h、16h。"""
    return base_seconds * (2 ** (max(attempts - 1, 0) // 2))


def reported_error(error_type: str | None, hint: str | None) -> str | None:
    """兼容旧版地区错误的固定提示，只影响展示，不改历史终态或补跑策略。"""
    if (
        error_type == "deterministic_failure"
        and hint == "失败签名 product:region_unavailable，需排查页面流程后手动重排"
    ):
        return "region_unavailable"
    return error_type


def cycle_progress(db_path: str, *, details: bool = False) -> dict[str, Any] | None:
    """分母只取当前分配，所有分类互斥。旧周期孤立的完成记录不计入。"""
    with connect(db_path) as conn:
        conn.create_function("reported_error", 2, reported_error, deterministic=True)
        row = conn.execute(
            """
            SELECT p.cycle_id, p.games_json, COUNT(a.email) AS total, COUNT(c.email) AS done,
                   (SELECT COUNT(*) FROM accounts acc WHERE acc.credential_ciphertext IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM claim_cycle_assignments ca
                                    WHERE ca.email=acc.email AND ca.cycle_id=p.cycle_id)) AS missing,
                   COUNT(CASE WHEN c.email IS NULL
                              AND reported_error(tr.error_type, tr.hint)='region_unavailable'
                              AND tr.state IN ('failed','manual_required') THEN 1 END) AS unavailable,
                   COUNT(CASE WHEN c.email IS NULL AND tr.state='manual_required'
                              AND COALESCE(reported_error(tr.error_type, tr.hint), '')<>'region_unavailable'
                              THEN 1 END) AS manual,
                   COUNT(CASE WHEN c.email IS NULL
                              AND tr.state IN ('scheduled','queued','running','deferred')
                              THEN 1 END) AS pending,
                   CAST((julianday('now')-julianday(MIN(a.created_at)))*86400 AS INTEGER) AS age_seconds
            FROM promotion_state p
            LEFT JOIN claim_cycle_assignments a ON a.cycle_id=p.cycle_id
            LEFT JOIN task_runs tr ON tr.run_id=a.run_id
            LEFT JOIN claim_cycle_completions c ON c.cycle_id=a.cycle_id AND c.email=a.email
            WHERE p.singleton_id=1
            GROUP BY p.cycle_id
            """
        ).fetchone()
        review = bool(row and needs_order_review(conn, row["cycle_id"]))
    if row is None:
        return None
    result = {"done": row["done"], "total": row["total"] + row["missing"]}
    if details:
        for key in ("unavailable", "manual", "pending"):
            result[key] = row[key]
        result["failed"] = row["total"] - sum(
            row[key] for key in ("done", "unavailable", "manual", "pending")
        )
        result["age_seconds"] = max(0, row["age_seconds"] or 0)
        result["unattempted"] = row["missing"]
        result["review_only"] = review
        games = json.loads(row["games_json"])
        result["titles"] = [g["title"] for g in games]
        if games and all(g.get("promotion_end") for g in games):
            result["ends_at"] = min(g["promotion_end"] for g in games)
    return result


def retry_uncompleted_cycle_assignments(
    db_path: str,
    cycle_id: str,
    target_games: list[dict[str, Any]],
    start_at: int,
    batch_size: int = 5,
    batch_interval_seconds: int = 600,
    min_cooldown_seconds: int = 14400,
) -> list[tuple[str, int]]:
    """在周期未变化的前提下，为失败且已超过冷却期的账号重新排期补跑。"""
    created: list[tuple[str, int]] = []
    now = utc_now()
    now_ts = int(datetime.now(timezone.utc).timestamp())
    retry_data = json.dumps(
        {
            "cycle_id": cycle_id,
            "target_games": [game["title"] for game in target_games if game.get("title")],
            "expected_games": target_games,
        },
        ensure_ascii=True,
    )
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT cycle_id FROM promotion_state WHERE singleton_id=1"
        ).fetchone()
        if not active or active["cycle_id"] != cycle_id or needs_order_review(conn, cycle_id):
            return []

        rows = conn.execute(
            """
            SELECT a.email, s.run_id, tr.updated_at, tr.error_type,
                   (
                       SELECT COUNT(*) FROM task_runs past
                       WHERE past.email=a.email
                         AND CASE WHEN json_valid(past.retry_data)
                                  THEN json_extract(past.retry_data,'$.cycle_id') END=?
                         AND past.state IN ('failed', 'manual_required')
                         AND COALESCE(past.error_type, '') NOT IN ({uncounted})
                   ) AS attempts
            FROM accounts a
            JOIN claim_cycle_assignments s ON s.email=a.email AND s.cycle_id=?
            LEFT JOIN claim_cycle_completions c ON c.email=a.email AND c.cycle_id=?
            JOIN task_runs tr ON tr.run_id=s.run_id
            WHERE a.credential_ciphertext IS NOT NULL
              AND c.email IS NULL
              AND tr.state='failed'
              AND NOT EXISTS (
                  SELECT 1 FROM task_runs other WHERE other.email=a.email
                  AND other.state IN ('scheduled','queued','running','deferred')
              )
            ORDER BY tr.updated_at ASC, a.email ASC
            """.format(uncounted=",".join("?" for _ in UNCOUNTED_CYCLE_ERRORS)),
            (cycle_id, *sorted(UNCOUNTED_CYCLE_ERRORS), cycle_id, cycle_id),
        ).fetchall()

        eligible_rows = []
        for row in rows:
            if row["error_type"] in NON_RETRIABLE_CYCLE_ERRORS:
                continue
            attempts = int(row["attempts"])
            if attempts >= CYCLE_MAX_ATTEMPTS:
                continue
            cooldown = cycle_retry_cooldown(attempts, min_cooldown_seconds)
            try:
                dt = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00"))
                if now_ts - int(dt.timestamp()) >= cooldown:
                    eligible_rows.append(row)
            except (AttributeError, TypeError, ValueError, OverflowError):
                # 冷却时间无法判断时保留原记录，避免立即重复运行。
                continue

        for index, row in enumerate(eligible_rows):
            new_run_id = str(uuid.uuid4())
            scheduled_for = int(start_at + (index // batch_size) * batch_interval_seconds)
            conn.execute(
                """
                INSERT INTO task_runs(
                    run_id, email, mode, state, access_token_hash, retry_data,
                    created_at, updated_at
                ) VALUES (?, ?, 'claim', 'scheduled', ?, ?, ?, ?)
                """,
                (new_run_id, row["email"], hash_token(secrets.token_urlsafe(32)), retry_data, now, now),
            )
            conn.execute(
                """
                UPDATE claim_cycle_assignments
                SET run_id=?, scheduled_for=?
                WHERE email=? AND cycle_id=?
                """,
                (new_run_id, scheduled_for, row["email"], cycle_id),
            )
            created.append((new_run_id, scheduled_for))
    return created


def scheduled_cycle_runs(db_path: str, cycle_id: str) -> list[tuple[str, int]]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT a.run_id, a.scheduled_for
            FROM claim_cycle_assignments a
            JOIN task_runs tr ON tr.run_id=a.run_id
            WHERE a.cycle_id=? AND tr.state='scheduled'
            ORDER BY a.scheduled_for, a.email
            """,
            (cycle_id,),
        ).fetchall()
    return [(row["run_id"], int(row["scheduled_for"])) for row in rows]


def cancel_obsolete_scheduled_runs(db_path: str, active_cycle_id: str) -> list[str]:
    now = utc_now()
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT tr.run_id
            FROM task_runs tr
            JOIN claim_cycle_assignments a ON a.run_id=tr.run_id
            WHERE tr.state='scheduled' AND a.cycle_id<>?
            """,
            (active_cycle_id,),
        ).fetchall()
        run_ids = [row["run_id"] for row in rows]
        if run_ids:
            placeholders = ",".join("?" for _ in run_ids)
            conn.execute(
                f"""
                UPDATE task_runs
                SET state='failed', error_type='cycle_obsolete',
                    status_message='周免周期已变化，旧任务已取消',
                    finished_at=?, updated_at=?
                WHERE run_id IN ({placeholders})
                """,
                (now, now, *run_ids),
            )
    return run_ids


def cycle_run_dispatch_status(db_path: str, run_id: str) -> tuple[str, str]:
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT tr.email, tr.state, a.cycle_id,
                   (SELECT cycle_id FROM promotion_state WHERE singleton_id=1) AS active_cycle_id
            FROM task_runs tr
            JOIN claim_cycle_assignments a ON a.run_id=tr.run_id
            WHERE tr.run_id=?
            """,
            (run_id,),
        ).fetchone()
    if not row:
        raise KeyError("Scheduled cycle task does not exist")
    if row["state"] != "scheduled":
        raise RuntimeError("Scheduled cycle task is no longer dispatchable")
    if row["cycle_id"] != row["active_cycle_id"]:
        raise RuntimeError("Promotion cycle is obsolete")
    return row["email"], row["cycle_id"]


def reconcile_stale_running_tasks(
    db_path: str, error_type: str = "worker_interrupted", *, queued_ids: set[str] | None = None
) -> int:
    """
    自愈异常中断或服务重启时残留在 running 状态以及超时滞留的历史任务，将其置为 failed 状态。
    避免 system_stats 幽灵报错以及调度器无法重新接管该账号的问题。

    排队任务按 updated_at 判断是否滞留：重试沿用同一 run_id，created_at 不变，
    按 created_at 会把仍在 Redis 队列里正常排队的重试也判成中断（2026-11-13 线上 46 条）。
    """
    now = utc_now()
    with connect(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE task_runs
            SET state='failed',
                error_type=?,
                status_message='任务因服务重启或意外中断终止，已自动重置为失败状态',
                finished_at=?,
                updated_at=?
            WHERE state='running'
               OR (state IN ('queued', 'deferred')
                   AND (julianday('now') - julianday(COALESCE(updated_at, created_at))) * 24 > 2
                   AND run_id NOT IN (SELECT value FROM json_each(?)))
            """,
            (error_type, now, now, json.dumps(sorted(queued_ids or ()))),
        )
        count = cursor.rowcount
        if count:
            conn.execute(
                '''DELETE FROM pending_credentials WHERE run_id IN (
                     SELECT run_id FROM task_runs
                     WHERE state='failed' AND error_type=? AND finished_at=?
                   )''',
                (error_type, now),
            )
        return count


def task_run_is_terminal(db_path: str, run_id: str) -> bool:
    with connect(db_path) as conn:
        row = conn.execute("SELECT state FROM task_runs WHERE run_id=?", (run_id,)).fetchone()
    return bool(row) and row["state"] in TERMINAL_TASK_STATES


def task_cycle_is_active(db_path: str, retry_data: dict[str, object]) -> bool:
    cycle_id = str(retry_data.get("cycle_id", "")).strip()
    if not cycle_id:
        return True
    active = get_active_promotion_cycle(db_path)
    return bool(active and active[0] == cycle_id)


def mark_cycle_complete_if_ready(db_path: str, run_id: str) -> bool:
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        task = conn.execute(
            """SELECT t.email, t.retry_data, t.mode, a.cycle_id
               FROM task_runs t LEFT JOIN claim_cycle_assignments a
                 ON a.run_id=t.run_id AND a.email=t.email WHERE t.run_id=?""",
            (run_id,),
        ).fetchone()
        if not task:
            raise KeyError("Task does not exist")
        if task["mode"] != "claim" or not task["cycle_id"]:
            return False
        retry_data = json.loads(task["retry_data"] or "{}")
        cycle_id = task["cycle_id"]
        if retry_data.get("cycle_id") and retry_data["cycle_id"] != cycle_id:
            return False
        expected_raw = retry_data.get("expected_games", [])
        if not expected_raw:
            state_row = conn.execute(
                "SELECT games_json FROM promotion_state WHERE singleton_id=1 AND cycle_id=?",
                (cycle_id,),
            ).fetchone()
            if state_row and state_row["games_json"]:
                with suppress(Exception):
                    expected_raw = json.loads(state_row["games_json"])
        if not expected_raw:
            return False
        expected = canonicalize_promotion_games(expected_raw)
        if promotion_cycle_id(expected) != cycle_id:
            return False
        active = conn.execute(
            "SELECT cycle_id FROM promotion_state WHERE singleton_id=1"
        ).fetchone()
        if not active or active["cycle_id"] != cycle_id:
            return False
        # 同一账号在同一周期可能被拆成多次部分补跑：前一次成功领取了 A，
        # 后一次只剩 B。若只看当前 run_id，第二次会因为看不到历史 A 而永远
        # 判成 cycle_incomplete ── 线上表现为“游戏已领取成功但账号未完成”。
        # 这里按账号+周期聚合所有历史结果，任一历史 run 达到 claimed/owned 即视为满足。
        historic_statuses: dict[str, set[str]] = {}
        for result in conn.execute(
            """
            SELECT g.game_title, g.status
            FROM task_runs t
            JOIN task_game_results g ON g.run_id=t.run_id
            WHERE t.email=?
              AND t.mode='claim'
              AND (t.run_id=? OR CASE WHEN json_valid(t.retry_data)
                                     THEN json_extract(t.retry_data,'$.cycle_id') END=?)
            """,
            (task["email"], run_id, cycle_id),
        ):
            title_key = result["game_title"].strip().casefold()
            historic_statuses.setdefault(title_key, set()).add(result["status"])
        if any(
            not (historic_statuses.get(game["title"].casefold()) or set())
            & SUCCESSFUL_GAME_STATES
            for game in expected
        ):
            return False
        expected_json = json.dumps(expected, ensure_ascii=True, sort_keys=True)
        conn.execute(
            """
            INSERT INTO claim_cycle_completions(
                email, cycle_id, expected_games_json, run_id, completed_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(email, cycle_id) DO NOTHING
            """,
            (task["email"], cycle_id, expected_json, run_id, utc_now()),
        )
    return True


def redacted_email(email: str) -> str:
    """把邮箱换成不可逆的占位符，保留行本身用于统计。"""
    digest = hashlib.sha256(normalize_email(email).encode("utf-8")).hexdigest()[:12]
    return f"deleted-{digest}@removed.invalid"


def delete_account_record(db_path: str, email: str) -> str:
    email = normalize_email(email)
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT profile_id FROM accounts WHERE email=?", (email,)).fetchone()
        if not row:
            raise KeyError("Account does not exist")
        now = utc_now()
        conn.execute("DELETE FROM pending_credentials WHERE email=?", (email,))
        conn.execute(
            """UPDATE task_runs SET state='failed', error_type='account_removed',
                      finished_at=?, updated_at=?, status_message='托管已停止', hint=NULL
               WHERE email=? AND state IN ('queued','scheduled','running','deferred')""",
            (now, now, email),
        )
        conn.execute("DELETE FROM accounts WHERE email=?", (email,))
        # logs 与 task_runs 没有指向 accounts 的外键，删号后这两张表里会残留
        # 已删除用户的明文邮箱（线上实测 24 + 21 行）。这里做匿名化而不是删除：
        # 既清掉了个人信息，又保留了行本身 —— 累计领取数是首页公开展示的指标，
        # 直接删行会让它凭空减少。
        placeholder = redacted_email(email)
        conn.execute("UPDATE logs SET email=? WHERE email=?", (placeholder, email))
        conn.execute(
            "UPDATE task_runs SET email=?, access_token_hash='' WHERE email=?", (placeholder, email)
        )
    return row["profile_id"] or ""


def safe_profile_path(user_data_dir: str, profile_id: str) -> Path:
    try:
        uuid.UUID(profile_id)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid profile id") from exc
    base = Path(user_data_dir).resolve()
    candidate = base / profile_id
    if candidate.is_symlink():
        raise ValueError("Profile path must not be a symlink")
    target = candidate.resolve()
    if target.parent != base:
        raise ValueError("Profile path escapes user data directory")
    return candidate
