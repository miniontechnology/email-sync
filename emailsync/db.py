"""SQLite persistence: jobs, per-task progress, the migration ledger and event log.

Each thread gets its own connection; writes are serialized through a process-wide lock so that
many worker threads never fight over SQLite's single writer.
"""

import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    config_json TEXT NOT NULL,
    secrets_enc TEXT,
    message TEXT,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    next_run_at REAL,
    run_count INTEGER NOT NULL DEFAULT 0,
    last_full_check_at REAL,
    mail_cache_identity TEXT,
    twoway_baseline_at REAL,
    pending_deletions TEXT,
    approved_deletions TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    already INTEGER NOT NULL DEFAULT 0,
    copied INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    copied_back INTEGER NOT NULL DEFAULT 0,
    trashed INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    twoway_baseline_at REAL,
    message TEXT,
    started_at REAL,
    finished_at REAL,
    PRIMARY KEY (job_id, kind)
);
CREATE TABLE IF NOT EXISTS scopes (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    already INTEGER NOT NULL DEFAULT 0,
    copied INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY (job_id, kind, name)
);
CREATE TABLE IF NOT EXISTS ledger (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    source_key TEXT NOT NULL,
    match_key TEXT,
    targets TEXT,
    status TEXT NOT NULL,
    dest_ref TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    info TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (job_id, kind, source_key)
);
CREATE INDEX IF NOT EXISTS ledger_status ON ledger(job_id, kind, status);
CREATE TABLE IF NOT EXISTS mail_pairs (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    state TEXT NOT NULL,
    src_folders TEXT NOT NULL,
    src_flags TEXT NOT NULL,
    dst_folders TEXT NOT NULL,
    dst_flags TEXT NOT NULL,
    dst_mixed TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL,
    PRIMARY KEY (job_id, key)
);
CREATE TABLE IF NOT EXISTS dav_pairs (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    state TEXT NOT NULL,
    src_hash TEXT,
    dst_hash TEXT,
    dst_href TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (job_id, kind, key)
);
CREATE TABLE IF NOT EXISTS dav_deleted (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    side TEXT NOT NULL,
    collection TEXT NOT NULL,
    data BLOB NOT NULL,
    deleted_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id);
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    config_json TEXT NOT NULL,
    secrets_enc TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('event', 'digest', 'test')),
    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    channel TEXT NOT NULL CHECK(channel IN ('email', 'webhook')),
    event TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    last_error TEXT,
    created_at REAL NOT NULL,
    sent_at REAL
);
CREATE INDEX IF NOT EXISTS notifications_due ON notifications(status, next_attempt_at, id);
CREATE TABLE IF NOT EXISTS job_notify_state (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    last_status TEXT,
    success_notified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mail_cache_folders (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK(side IN ('source', 'dest')),
    folder TEXT NOT NULL,
    uidvalidity INTEGER,
    highestmodseq INTEGER,
    token TEXT,
    PRIMARY KEY (job_id, side, folder)
);
CREATE TABLE IF NOT EXISTS mail_cache_items (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK(side IN ('source', 'dest')),
    folder TEXT NOT NULL,
    item TEXT NOT NULL,
    match_key TEXT,
    data TEXT NOT NULL,
    PRIMARY KEY (job_id, side, folder, item),
    FOREIGN KEY (job_id, side, folder)
        REFERENCES mail_cache_folders(job_id, side, folder) ON DELETE CASCADE
);
"""

# Ledger statuses
UPLOADING = "uploading"  # write to destination started but not confirmed
DONE = "done"  # copied by us
SKIPPED = "skipped"  # already present in the destination
FAILED = "failed"
SETTLED = (DONE, SKIPPED)

MAX_EVENTS_PER_JOB = 2000


def _notification_row(row: sqlite3.Row) -> dict:
    notification = dict(row)
    try:
        notification["payload"] = json.loads(notification["payload"])
    except (TypeError, json.JSONDecodeError):
        notification["payload"] = {}
    return notification


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        with self._write_lock:
            # executescript manages its own transaction, so it must not run inside write().
            conn = self.conn()
            conn.executescript(SCHEMA)
            for table in ("tasks", "scopes"):
                columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                if "updated" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN updated INTEGER NOT NULL DEFAULT 0")
                if table == "tasks":
                    for column in ("copied_back", "trashed"):
                        if column not in columns:
                            conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
                    if "twoway_baseline_at" not in columns:
                        conn.execute("ALTER TABLE tasks ADD COLUMN twoway_baseline_at REAL")
            job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
            for column, declaration in (
                ("last_full_check_at", "REAL"),
                ("mail_cache_identity", "TEXT"),
                ("twoway_baseline_at", "REAL"),
                ("pending_deletions", "TEXT"),
                ("approved_deletions", "TEXT"),
            ):
                if column not in job_columns:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {declaration}")
            pair_columns = {row["name"] for row in conn.execute("PRAGMA table_info(mail_pairs)")}
            if "dst_mixed" not in pair_columns:
                conn.execute("ALTER TABLE mail_pairs ADD COLUMN dst_mixed TEXT NOT NULL DEFAULT '[]'")
            dav_pair_columns = {row["name"] for row in conn.execute("PRAGMA table_info(dav_pairs)")}
            if "dst_href" not in dav_pair_columns:
                conn.execute("ALTER TABLE dav_pairs ADD COLUMN dst_href TEXT")

    # -- connections -------------------------------------------------------------------------
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=60, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=60000")
            self._local.conn = conn
        return conn

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self.conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn().execute(sql, tuple(params)).fetchall()

    # -- jobs --------------------------------------------------------------------------------
    def create_job(self, name: str, config: dict, secrets_enc: str | None, status: str = "queued") -> int:
        now = time.time()
        with self.write() as conn:
            account_ids = {
                int(endpoint["account_id"])
                for pair in config.get("endpoints", {}).values()
                for endpoint in pair.values()
                if endpoint and endpoint.get("account_id")
            }
            if account_ids:
                existing = {
                    row["id"]
                    for row in conn.execute(
                        f"SELECT id FROM accounts WHERE id IN ({','.join('?' for _ in account_ids)})",
                        tuple(account_ids),
                    )
                }
                if existing != account_ids:
                    raise ValueError("A referenced saved account does not exist.")
            cur = conn.execute(
                "INSERT INTO jobs(name, status, config_json, secrets_enc, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?)",
                (name, status, json.dumps(config), secrets_enc, now, now),
            )
            return int(cur.lastrowid)

    def get_job(self, job_id: int) -> dict | None:
        rows = self.query("SELECT * FROM jobs WHERE id=?", (job_id,))
        return _job_row(rows[0]) if rows else None

    def list_jobs(self) -> list[dict]:
        return [_job_row(r) for r in self.query("SELECT * FROM jobs ORDER BY id DESC")]

    def update_job(self, job_id: int, **fields: Any) -> None:
        if "config" in fields:
            fields["config_json"] = json.dumps(fields.pop("config"))
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.write() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))

    def get_pending_deletions(self, job_id: int, kind: str | None = None) -> list[dict]:
        rows = self.query("SELECT pending_deletions FROM jobs WHERE id=?", (job_id,))
        pending = _decode_list(rows[0]["pending_deletions"]) if rows else []
        normalized = [_normalize_pending(item) for item in pending if isinstance(item, dict)]
        if kind is not None:
            normalized = [item for item in normalized if item["kind"] == kind]
        return normalized

    def set_pending_deletions(self, job_id: int, kind: str, entries: Iterable[dict]) -> None:
        with self.write() as conn:
            row = conn.execute("SELECT pending_deletions FROM jobs WHERE id=?", (job_id,)).fetchone()
            pending = _decode_list(row["pending_deletions"]) if row else []
            pending = [
                _normalize_pending(item)
                for item in pending
                if isinstance(item, dict) and _deletion_kind(item) != kind
            ]
            pending.extend(
                {**entry, "kind": kind} for entry in entries if isinstance(entry, dict) and entry.get("key")
            )
            conn.execute(
                "UPDATE jobs SET pending_deletions=? WHERE id=?",
                (json.dumps(pending) if pending else None, job_id),
            )

    def get_approved(self, job_id: int, kind: str) -> set[tuple[str, str]]:
        rows = self.query("SELECT approved_deletions FROM jobs WHERE id=?", (job_id,))
        approved = _decode_approved(rows[0]["approved_deletions"]) if rows else []
        return {(item["key"], item["side"]) for item in approved if item["kind"] == kind and item.get("side")}

    def approve_pending_deletions(self, job_id: int) -> list[dict]:
        with self.write() as conn:
            row = conn.execute(
                "SELECT pending_deletions, approved_deletions FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if not row:
                return []
            pending = [
                _normalize_pending(item)
                for item in _decode_list(row["pending_deletions"])
                if isinstance(item, dict) and item.get("key")
            ]
            approved = _decode_approved(row["approved_deletions"])
            known = {(item["kind"], item["key"], item.get("side")) for item in approved}
            for item in pending:
                approval = {"kind": item["kind"], "key": item["key"]}
                if item.get("side"):
                    approval["side"] = item["side"]
                approval_key = (approval["kind"], approval["key"], approval.get("side"))
                if approval_key not in known:
                    approved.append(approval)
                    known.add(approval_key)
            conn.execute(
                "UPDATE jobs SET approved_deletions=?, pending_deletions=NULL WHERE id=?",
                (json.dumps(approved) if approved else None, job_id),
            )
            return pending

    def clear_deletions(self, job_id: int, kind: str) -> None:
        with self.write() as conn:
            _clear_deletions_conn(conn, job_id, kind)

    def delete_job(self, job_id: int) -> None:
        with self.write() as conn:
            for table in (
                "ledger",
                "mail_pairs",
                "dav_pairs",
                "dav_deleted",
                "events",
                "scopes",
                "tasks",
                "job_notify_state",
                "notifications",
            ):
                conn.execute(f"DELETE FROM {table} WHERE job_id=?", (job_id,))
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    # -- notifications -----------------------------------------------------------------------
    def get_setting(self, key: str) -> str | None:
        row = self.conn().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_job_notify_state(self, job_id: int) -> dict:
        row = (
            self.conn()
            .execute("SELECT last_status, success_notified FROM job_notify_state WHERE job_id=?", (job_id,))
            .fetchone()
        )
        if not row:
            return {"last_status": None, "success_notified": False}
        return {"last_status": row["last_status"], "success_notified": bool(row["success_notified"])}

    def set_job_notify_state(self, job_id: int, last_status: str | None, success_notified: bool) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT INTO job_notify_state(job_id, last_status, success_notified) VALUES (?,?,?) "
                "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, "
                "success_notified=excluded.success_notified",
                (job_id, last_status, int(success_notified)),
            )

    def enqueue_notification(
        self,
        kind: str,
        job_id: int | None,
        channel: str,
        event: str,
        payload: dict,
        now: float | None = None,
    ) -> int:
        created_at = time.time() if now is None else now
        with self.write() as conn:
            cur = conn.execute(
                "INSERT INTO notifications(kind, job_id, channel, event, payload, status, attempts, "
                "next_attempt_at, created_at) VALUES (?,?,?,?,?,'pending',0,?,?)",
                (kind, job_id, channel, event, json.dumps(payload), created_at, created_at),
            )
            return int(cur.lastrowid)

    def enqueue_test_notification(
        self, channel: str, event: str, payload: dict, now: float | None = None
    ) -> int:
        created_at = time.time() if now is None else now
        with self.write() as conn:
            cur = conn.execute(
                "INSERT INTO notifications(kind, job_id, channel, event, payload, status, attempts, "
                "next_attempt_at, last_error, created_at) VALUES ('test',NULL,?,?,?,'failed',0,?,?,?)",
                (
                    channel,
                    event,
                    json.dumps(payload),
                    created_at,
                    "Test delivery did not complete",
                    created_at,
                ),
            )
            return int(cur.lastrowid)

    def record_job_notification(
        self,
        job_id: int,
        last_status: str,
        success_notified: bool,
        *,
        kind: str | None = None,
        channel_payloads: dict[str, dict] | None = None,
        event: str | None = None,
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        with self.write() as conn:
            for channel, payload in (channel_payloads or {}).items():
                conn.execute(
                    "INSERT INTO notifications(kind, job_id, channel, event, payload, status, attempts, "
                    "next_attempt_at, created_at) VALUES (?,?,?,?,?,'pending',0,?,?)",
                    (kind, job_id, channel, event, json.dumps(payload), now, now),
                )
            conn.execute(
                "INSERT INTO job_notify_state(job_id, last_status, success_notified) VALUES (?,?,?) "
                "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, "
                "success_notified=excluded.success_notified",
                (job_id, last_status, int(success_notified)),
            )

    def due_notifications(self, now: float | None = None, limit: int = 100) -> list[dict]:
        now = time.time() if now is None else now
        rows = self.query(
            "SELECT * FROM notifications WHERE status='pending' AND next_attempt_at<=? "
            "ORDER BY next_attempt_at, id LIMIT ?",
            (now, limit),
        )
        return [_notification_row(row) for row in rows]

    def mark_notification_sent(
        self,
        notification_id: int,
        sent_at: float | None = None,
        *,
        last_error: str | None = None,
    ) -> None:
        sent_at = time.time() if sent_at is None else sent_at
        with self.write() as conn:
            conn.execute(
                "UPDATE notifications SET status='sent', attempts=attempts+1, last_error=?, sent_at=? "
                "WHERE id=?",
                (last_error[:2000] if last_error else None, sent_at, notification_id),
            )

    def fail_notification(
        self,
        notification_id: int,
        error: str,
        backoff_seconds: tuple[int, ...],
        now: float | None = None,
        *,
        terminal: bool = False,
    ) -> dict | None:
        now = time.time() if now is None else now
        with self.write() as conn:
            row = conn.execute(
                "SELECT job_id, attempts FROM notifications WHERE id=?", (notification_id,)
            ).fetchone()
            if not row:
                return None
            attempts = row["attempts"] + 1
            done = terminal or attempts >= len(backoff_seconds) + 1
            next_attempt_at = now if done else now + backoff_seconds[attempts - 1]
            conn.execute(
                "UPDATE notifications SET status=?, attempts=?, next_attempt_at=?, last_error=? WHERE id=?",
                ("failed" if done else "pending", attempts, next_attempt_at, error[:2000], notification_id),
            )
            return {"job_id": row["job_id"], "attempts": attempts, "terminal": done}

    def finish_test_notification(
        self,
        notification_id: int,
        error: str | None = None,
        now: float | None = None,
        *,
        last_error: str | None = None,
    ) -> None:
        now = time.time() if now is None else now
        with self.write() as conn:
            conn.execute(
                "UPDATE notifications SET status=?, attempts=1, next_attempt_at=?, last_error=?, sent_at=? "
                "WHERE id=?",
                (
                    "failed" if error else "sent",
                    now,
                    error[:2000] if error else (last_error[:2000] if last_error else None),
                    None if error else now,
                    notification_id,
                ),
            )

    def list_notifications(self, limit: int = 20) -> list[dict]:
        rows = self.query(
            "SELECT n.*, j.name AS job_name FROM notifications n "
            "LEFT JOIN jobs j ON j.id=n.job_id ORDER BY n.created_at DESC, n.id DESC LIMIT ?",
            (limit,),
        )
        return [_notification_row(row) for row in rows]

    def purge_notifications(self, older_than: float) -> int:
        with self.write() as conn:
            cur = conn.execute(
                "DELETE FROM notifications WHERE status IN ('sent','failed') AND created_at<?",
                (older_than,),
            )
            return cur.rowcount

    # -- saved accounts ----------------------------------------------------------------------
    def create_account(self, name: str, config: dict, secrets_enc: str | None = None) -> int:
        now = time.time()
        with self.write() as conn:
            cur = conn.execute(
                "INSERT INTO accounts(name, config_json, secrets_enc, created_at, updated_at)"
                " VALUES (?,?,?,?,?)",
                (name, json.dumps(config), secrets_enc, now, now),
            )
            return int(cur.lastrowid)

    def get_account(self, account_id: int) -> dict | None:
        rows = self.query("SELECT * FROM accounts WHERE id=?", (account_id,))
        return _account_row(rows[0]) if rows else None

    def list_accounts(self) -> list[dict]:
        return [_account_row(row) for row in self.query("SELECT * FROM accounts ORDER BY name, id")]

    def update_account_config(self, account_id: int, name: str, config: dict) -> None:
        with self.write() as conn:
            conn.execute(
                "UPDATE accounts SET name=?, config_json=?, updated_at=? WHERE id=?",
                (name, json.dumps(config), time.time(), account_id),
            )

    def update_account(self, account_id: int, name: str, config: dict, secrets_enc: str | None) -> None:
        with self.write() as conn:
            conn.execute(
                "UPDATE accounts SET name=?, config_json=?, secrets_enc=?, updated_at=? WHERE id=?",
                (name, json.dumps(config), secrets_enc, time.time(), account_id),
            )

    def update_account_secrets(self, account_id: int, secrets_enc: str | None) -> None:
        with self.write() as conn:
            conn.execute(
                "UPDATE accounts SET secrets_enc=?, updated_at=? WHERE id=?",
                (secrets_enc, time.time(), account_id),
            )

    def account_job_names(self, account_id: int) -> list[str]:
        names = []
        for row in self.query("SELECT name, config_json FROM jobs"):
            config = json.loads(row["config_json"])
            endpoints = config.get("endpoints", {})
            if any(
                int(endpoint.get("account_id") or 0) == int(account_id)
                for pair in endpoints.values()
                for endpoint in pair.values()
                if endpoint
            ):
                names.append(row["name"])
        return names

    def delete_account(self, account_id: int) -> bool:
        with self.write() as conn:
            names = []
            for row in conn.execute("SELECT name, config_json FROM jobs"):
                config = json.loads(row["config_json"])
                if any(
                    int(endpoint.get("account_id") or 0) == int(account_id)
                    for pair in config.get("endpoints", {}).values()
                    for endpoint in pair.values()
                    if endpoint
                ):
                    names.append(row["name"])
            if names:
                raise ValueError("Account is used by jobs: " + ", ".join(names))
            cur = conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
            return cur.rowcount > 0

    # -- tasks & scopes (progress) -----------------------------------------------------------
    def reset_task(self, job_id: int, kind: str, status: str) -> None:
        now = time.time()
        with self.write() as conn:
            conn.execute(
                "INSERT INTO tasks(job_id, kind, status, started_at) VALUES (?,?,?,?)"
                " ON CONFLICT(job_id, kind) DO UPDATE SET status=excluded.status, total=0, already=0,"
                " copied=0, skipped=0, failed=0, updated=0, copied_back=0, trashed=0, bytes=0, message=NULL, started_at=excluded.started_at,"
                " finished_at=NULL",
                (job_id, kind, status, now),
            )
            conn.execute("DELETE FROM scopes WHERE job_id=? AND kind=?", (job_id, kind))

    def update_task(self, job_id: int, kind: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.write() as conn:
            conn.execute(
                f"UPDATE tasks SET {cols} WHERE job_id=? AND kind=?", (*fields.values(), job_id, kind)
            )

    def get_tasks(self, job_id: int) -> list[dict]:
        return [dict(r) for r in self.query("SELECT * FROM tasks WHERE job_id=? ORDER BY kind", (job_id,))]

    def save_scopes(self, job_id: int, kind: str, scopes: dict[str, dict]) -> None:
        with self.write() as conn:
            for name, s in scopes.items():
                conn.execute(
                    "INSERT INTO scopes(job_id, kind, name, total, already, copied, skipped, failed, updated, status)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id, kind, name) DO UPDATE SET"
                    " total=excluded.total, already=excluded.already, copied=excluded.copied,"
                    " skipped=excluded.skipped, failed=excluded.failed, updated=excluded.updated,"
                    " status=excluded.status",
                    (
                        job_id,
                        kind,
                        name,
                        s.get("total", 0),
                        s.get("already", 0),
                        s.get("copied", 0),
                        s.get("skipped", 0),
                        s.get("failed", 0),
                        s.get("updated", 0),
                        s.get("status", "pending"),
                    ),
                )

    def get_scopes(self, job_id: int) -> list[dict]:
        return [
            dict(r) for r in self.query("SELECT * FROM scopes WHERE job_id=? ORDER BY kind, name", (job_id,))
        ]

    # -- ledger ------------------------------------------------------------------------------
    def ledger_get_many(self, job_id: int, kind: str, keys: Iterable[str]) -> dict[str, dict]:
        keys = list(keys)
        out: dict[str, dict] = {}
        for i in range(0, len(keys), 500):
            chunk = keys[i : i + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.query(
                f"SELECT * FROM ledger WHERE job_id=? AND kind=? AND source_key IN ({marks})",
                (job_id, kind, *chunk),
            )
            for r in rows:
                d = dict(r)
                d["targets"] = json.loads(d["targets"]) if d["targets"] else []
                out[d["source_key"]] = d
        return out

    def ledger_mark(
        self,
        job_id: int,
        kind: str,
        source_key: str,
        status: str,
        *,
        match_key: str | None = None,
        targets: list[str] | None = None,
        dest_ref: str | None = None,
        error: str | None = None,
        info: str | None = None,
        count_attempt: bool = False,
        clear_ownership: bool = False,
    ) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT INTO ledger(job_id, kind, source_key, match_key, targets, status, dest_ref, attempts,"
                " error, info, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(job_id, kind, source_key) DO UPDATE SET"
                " match_key=CASE WHEN ? THEN NULL ELSE COALESCE(excluded.match_key, match_key) END,"
                " targets=COALESCE(excluded.targets, targets), status=excluded.status,"
                " dest_ref=CASE WHEN ? THEN NULL ELSE COALESCE(excluded.dest_ref, dest_ref) END,"
                " attempts=attempts+excluded.attempts,"
                " error=excluded.error, info=COALESCE(excluded.info, info), updated_at=excluded.updated_at",
                (
                    job_id,
                    kind,
                    source_key,
                    match_key,
                    json.dumps(targets) if targets is not None else None,
                    status,
                    dest_ref,
                    1 if count_attempt else 0,
                    error,
                    info,
                    time.time(),
                    clear_ownership,
                    clear_ownership,
                ),
            )

    def ledger_delete(self, job_id: int, kind: str, keys: Iterable[str]) -> None:
        with self.write() as conn:
            conn.executemany(
                "DELETE FROM ledger WHERE job_id=? AND kind=? AND source_key=?",
                ((job_id, kind, key) for key in keys),
            )

    def ledger_counts(self, job_id: int, kind: str | None = None) -> dict[str, int]:
        if kind:
            rows = self.query(
                "SELECT status, COUNT(*) c FROM ledger WHERE job_id=? AND kind=? GROUP BY status",
                (job_id, kind),
            )
        else:
            rows = self.query(
                "SELECT status, COUNT(*) c FROM ledger WHERE job_id=? GROUP BY status", (job_id,)
            )
        return {r["status"]: r["c"] for r in rows}

    def ledger_items(
        self, job_id: int, kind: str, status: str | None = None, limit: int | None = 1000
    ) -> list[dict]:
        sql = "SELECT * FROM ledger WHERE job_id=? AND kind=?"
        params: list[Any] = [job_id, kind]
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        if limit is None:
            sql = sql.removesuffix(" LIMIT ?")
        else:
            params.append(limit)
        out = []
        for r in self.query(sql, params):
            d = dict(r)
            d["targets"] = json.loads(d["targets"]) if d["targets"] else []
            out.append(d)
        return out

    def ledger_failed(self, job_id: int, limit: int = 200) -> list[dict]:
        rows = self.query(
            "SELECT * FROM ledger WHERE job_id=? AND status=? ORDER BY updated_at DESC LIMIT ?",
            (job_id, FAILED, limit),
        )
        return [dict(r) for r in rows]

    def ledger_reset(self, job_id: int, kind: str | None = None) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM mail_cache_items WHERE job_id=?", (job_id,))
            conn.execute("DELETE FROM mail_cache_folders WHERE job_id=?", (job_id,))
            if kind is None:
                conn.execute("DELETE FROM ledger WHERE job_id=?", (job_id,))
                conn.execute("DELETE FROM mail_pairs WHERE job_id=?", (job_id,))
                conn.execute("DELETE FROM dav_pairs WHERE job_id=?", (job_id,))
                conn.execute(
                    "UPDATE jobs SET twoway_baseline_at=NULL, pending_deletions=NULL, "
                    "approved_deletions=NULL WHERE id=?",
                    (job_id,),
                )
                conn.execute("UPDATE tasks SET twoway_baseline_at=NULL WHERE job_id=?", (job_id,))
            else:
                conn.execute("DELETE FROM ledger WHERE job_id=? AND kind=?", (job_id, kind))
            if kind == "mail":
                conn.execute("DELETE FROM mail_pairs WHERE job_id=?", (job_id,))
                conn.execute("UPDATE jobs SET twoway_baseline_at=NULL WHERE id=?", (job_id,))
                _clear_deletions_conn(conn, job_id, "mail")
            elif kind in ("contacts", "calendars"):
                conn.execute("DELETE FROM dav_pairs WHERE job_id=? AND kind=?", (job_id, kind))
                conn.execute(
                    "UPDATE tasks SET twoway_baseline_at=NULL WHERE job_id=? AND kind=?",
                    (job_id, kind),
                )
                _clear_deletions_conn(conn, job_id, kind)

    def get_mail_cache_folder(self, job_id: int, side: str, folder: str) -> dict | None:
        rows = self.query(
            "SELECT * FROM mail_cache_folders WHERE job_id=? AND side=? AND folder=?",
            (job_id, side, folder),
        )
        return dict(rows[0]) if rows else None

    def get_mail_cache_items(self, job_id: int, side: str, folder: str) -> dict[str, dict]:
        rows = self.query(
            "SELECT item, match_key, data FROM mail_cache_items WHERE job_id=? AND side=? AND folder=?",
            (job_id, side, folder),
        )
        items = {}
        for row in rows:
            try:
                data = json.loads(row["data"])
            except (TypeError, json.JSONDecodeError):
                data = {}
            items[str(row["item"])] = {"match_key": row["match_key"], "data": data}
        return items

    def commit_mail_cache(
        self,
        job_id: int,
        side: str,
        folder: str,
        *,
        uidvalidity: int | None = None,
        highestmodseq: int | None = None,
        token: str | None = None,
        items: Iterable[tuple[str, str | None, dict]] = (),
        deleted: Iterable[str] = (),
        replace: bool = False,
    ) -> None:
        rows = [
            (job_id, side, folder, str(item), match_key, json.dumps(data)) for item, match_key, data in items
        ]
        deleted = [(job_id, side, folder, str(item)) for item in deleted]
        with self.write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO mail_cache_folders(job_id, side, folder) VALUES (?,?,?)",
                (job_id, side, folder),
            )
            if replace:
                conn.execute(
                    "DELETE FROM mail_cache_items WHERE job_id=? AND side=? AND folder=?",
                    (job_id, side, folder),
                )
            elif deleted:
                conn.executemany(
                    "DELETE FROM mail_cache_items WHERE job_id=? AND side=? AND folder=? AND item=?",
                    deleted,
                )
            if rows:
                conn.executemany(
                    "INSERT INTO mail_cache_items(job_id, side, folder, item, match_key, data) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(job_id, side, folder, item) DO UPDATE SET "
                    "match_key=excluded.match_key, data=excluded.data",
                    rows,
                )
            conn.execute(
                "INSERT INTO mail_cache_folders(job_id, side, folder, uidvalidity, highestmodseq, token) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(job_id, side, folder) DO UPDATE SET "
                "uidvalidity=excluded.uidvalidity, highestmodseq=excluded.highestmodseq, token=excluded.token",
                (job_id, side, folder, uidvalidity, highestmodseq, token),
            )

    def clear_mail_cache(self, job_id: int, side: str | None = None) -> None:
        with self.write() as conn:
            if side is None:
                conn.execute("DELETE FROM mail_cache_items WHERE job_id=?", (job_id,))
                conn.execute("DELETE FROM mail_cache_folders WHERE job_id=?", (job_id,))
            else:
                conn.execute("DELETE FROM mail_cache_items WHERE job_id=? AND side=?", (job_id, side))
                conn.execute("DELETE FROM mail_cache_folders WHERE job_id=? AND side=?", (job_id, side))

    def pairs_get_all(self, job_id: int) -> dict[str, dict]:
        rows = self.query("SELECT * FROM mail_pairs WHERE job_id=?", (job_id,))
        out = {}
        for row in rows:
            item = dict(row)
            for field in ("src_folders", "src_flags", "dst_folders", "dst_flags", "dst_mixed"):
                try:
                    item[field] = json.loads(item[field])
                except (TypeError, ValueError):
                    item[field] = []
            out[item["key"]] = item
        return out

    def pairs_put_many(self, job_id: int, rows: Iterable[dict]) -> None:
        now = time.time()
        with self.write() as conn:
            for row in rows:
                conn.execute(
                    "INSERT INTO mail_pairs(job_id,key,state,src_folders,src_flags,dst_folders,dst_flags,dst_mixed,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id,key) DO UPDATE SET"
                    " state=excluded.state, src_folders=excluded.src_folders, src_flags=excluded.src_flags,"
                    " dst_folders=excluded.dst_folders, dst_flags=excluded.dst_flags,"
                    " dst_mixed=excluded.dst_mixed, updated_at=excluded.updated_at",
                    (
                        job_id,
                        row["key"],
                        row["state"],
                        json.dumps(sorted(set(row.get("src_folders") or ()))),
                        json.dumps(sorted(set(row.get("src_flags") or ()))),
                        json.dumps(sorted(set(row.get("dst_folders") or ()))),
                        json.dumps(sorted(set(row.get("dst_flags") or ()))),
                        json.dumps(sorted(set(row.get("dst_mixed") or ()))),
                        now,
                    ),
                )

    def pairs_delete(self, job_id: int, keys: Iterable[str]) -> None:
        with self.write() as conn:
            conn.executemany(
                "DELETE FROM mail_pairs WHERE job_id=? AND key=?", ((job_id, key) for key in keys)
            )

    def pairs_reset(self, job_id: int) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM mail_pairs WHERE job_id=?", (job_id,))
            conn.execute("UPDATE jobs SET twoway_baseline_at=NULL WHERE id=?", (job_id,))
            _clear_deletions_conn(conn, job_id, "mail")

    def dav_pairs_get_all(self, job_id: int, kind: str) -> dict[str, dict]:
        rows = self.query("SELECT * FROM dav_pairs WHERE job_id=? AND kind=?", (job_id, kind))
        return {row["key"]: dict(row) for row in rows}

    def dav_pairs_put_many(self, job_id: int, kind: str, rows: Iterable[dict]) -> None:
        now = time.time()
        with self.write() as conn:
            for row in rows:
                conn.execute(
                    "INSERT INTO dav_pairs(job_id,kind,key,state,src_hash,dst_hash,dst_href,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(job_id,kind,key) DO UPDATE SET"
                    " state=excluded.state, src_hash=excluded.src_hash, dst_hash=excluded.dst_hash,"
                    " dst_href=excluded.dst_href,"
                    " updated_at=excluded.updated_at",
                    (
                        job_id,
                        kind,
                        row["key"],
                        row["state"],
                        row.get("src_hash"),
                        row.get("dst_hash"),
                        row.get("dst_href"),
                        now,
                    ),
                )

    def dav_pairs_delete(self, job_id: int, kind: str, keys: Iterable[str]) -> None:
        with self.write() as conn:
            conn.executemany(
                "DELETE FROM dav_pairs WHERE job_id=? AND kind=? AND key=?",
                ((job_id, kind, key) for key in keys),
            )

    def dav_pairs_reset(self, job_id: int, kind: str) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM dav_pairs WHERE job_id=? AND kind=?", (job_id, kind))
            conn.execute(
                "UPDATE tasks SET twoway_baseline_at=NULL WHERE job_id=? AND kind=?",
                (job_id, kind),
            )
            _clear_deletions_conn(conn, job_id, kind)

    def dav_deleted_add(self, job_id: int, kind: str, key: str, side: str, collection: str, data) -> int:
        if isinstance(data, str):
            data = data.encode("utf-8")
        with self.write() as conn:
            cur = conn.execute(
                "INSERT INTO dav_deleted(job_id,kind,key,side,collection,data,deleted_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (job_id, kind, key, side, collection, sqlite3.Binary(data), time.time()),
            )
            return int(cur.lastrowid)

    def dav_deleted_list(self, job_id: int, kind: str) -> list[dict]:
        return [
            dict(row)
            for row in self.query(
                "SELECT * FROM dav_deleted WHERE job_id=? AND kind=? ORDER BY id", (job_id, kind)
            )
        ]

    def dav_deleted_remove(self, deleted_id: int) -> None:
        with self.write() as conn:
            conn.execute("DELETE FROM dav_deleted WHERE id=?", (deleted_id,))

    def dav_deleted_count(self, job_id: int) -> dict[str, int]:
        return {
            row["kind"]: row["count"]
            for row in self.query(
                "SELECT kind, COUNT(*) AS count FROM dav_deleted WHERE job_id=? GROUP BY kind",
                (job_id,),
            )
        }

    def get_task_baseline(self, job_id: int, kind: str) -> float | None:
        rows = self.query("SELECT twoway_baseline_at FROM tasks WHERE job_id=? AND kind=?", (job_id, kind))
        return rows[0]["twoway_baseline_at"] if rows else None

    def set_task_baseline(self, job_id: int, kind: str, ts: float | None) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT INTO tasks(job_id,kind,status,twoway_baseline_at) VALUES(?,?,'pending',?)"
                " ON CONFLICT(job_id,kind) DO UPDATE SET twoway_baseline_at=excluded.twoway_baseline_at",
                (job_id, kind, ts),
            )

    # -- events ------------------------------------------------------------------------------
    def add_event(self, job_id: int, level: str, message: str) -> None:
        with self.write() as conn:
            cur = conn.execute(
                "INSERT INTO events(job_id, ts, level, message) VALUES (?,?,?,?)",
                (job_id, time.time(), level, message[:4000]),
            )
            if cur.lastrowid % 200 == 0:
                conn.execute(
                    "DELETE FROM events WHERE job_id=? AND id <= ?",
                    (job_id, cur.lastrowid - MAX_EVENTS_PER_JOB),
                )

    def get_events(self, job_id: int, limit: int = 200) -> list[dict]:
        rows = self.query("SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT ?", (job_id, limit))
        return [dict(r) for r in rows]


def _job_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["config"] = json.loads(d.pop("config_json"))
    for field in ("pending_deletions", "approved_deletions"):
        try:
            d[field] = json.loads(d[field]) if d.get(field) else []
        except (TypeError, ValueError):
            d[field] = []
    return d


def _decode_list(value) -> list:
    try:
        result = json.loads(value) if value else []
    except (TypeError, ValueError):
        return []
    return result if isinstance(result, list) else []


def _deletion_kind(item) -> str:
    if isinstance(item, dict) and item.get("kind"):
        return str(item["kind"])
    return "mail"


def _normalize_pending(item: dict) -> dict:
    return {**item, "kind": _deletion_kind(item)}


def _decode_approved(value) -> list[dict]:
    result = []
    for item in _decode_list(value):
        if isinstance(item, str) and item:
            result.append({"kind": "mail", "key": item})
        elif isinstance(item, dict) and item.get("key"):
            approved = {"kind": _deletion_kind(item), "key": item["key"]}
            if item.get("side"):
                approved["side"] = str(item["side"])
            result.append(approved)
    return result


def _clear_deletions_conn(conn, job_id: int, kind: str) -> None:
    row = conn.execute(
        "SELECT pending_deletions, approved_deletions FROM jobs WHERE id=?", (job_id,)
    ).fetchone()
    if not row:
        return
    pending = [
        _normalize_pending(item)
        for item in _decode_list(row["pending_deletions"])
        if isinstance(item, dict) and _deletion_kind(item) != kind
    ]
    approved = [item for item in _decode_approved(row["approved_deletions"]) if item["kind"] != kind]
    conn.execute(
        "UPDATE jobs SET pending_deletions=?, approved_deletions=? WHERE id=?",
        (
            json.dumps(pending) if pending else None,
            json.dumps(approved) if approved else None,
            job_id,
        ),
    )


def _account_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["config"] = json.loads(d.pop("config_json"))
    return d
