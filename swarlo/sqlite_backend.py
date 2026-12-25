"""SQLite-backed Swarlo implementation. Zero external dependencies beyond stdlib + aiosqlite."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import threading
import unicodedata
import uuid
import weakref
from collections.abc import Awaitable, Callable, Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from .backend import DeliveryAuthorizationExpired, DeliveryConflict, SwarloBackend
from .types import Member, Post, Reply, ClaimResult

DEFAULT_CHANNELS = ["general", "experiments", "outreach", "ops", "policies", "escalations"]
SQLITE_BUSY_TIMEOUT_MS = 5000
EXPIRE_CLAIM_BATCH_LIMIT = 500
MAX_WINDOW_MINUTES = 525600
API_KEY_HASH_PREFIX = "sha256:"
_HASHED_API_KEY_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# Only authoritative claims (with non-null status) or assignments (with non-null assignee_id)
# define dependency graph edges — freeform /posts messages cannot poison other tasks.
_AUTHORITATIVE_DEP_SQL = "((kind = 'claim' AND status IS NOT NULL) OR (kind = 'assign' AND assignee_id IS NOT NULL))"


# An assignment (aliased a) is live until a newer assignment of the same task
# replaces it or a later report closes it. The latest report decides, and a retried
# failure closes nothing.
# The unary + keeps SQLite on the (hub_id, task_key) index; without it the planner
# can pick a kind or date index and scan the whole hub per assignment.
_LIVE_ASSIGN_SQL = """(
    a.kind = 'assign'
    AND NOT EXISTS (
        SELECT 1 FROM posts n WHERE n.hub_id = a.hub_id AND n.task_key = a.task_key
          AND +n.kind = 'assign' AND +n.assignee_id IS NOT NULL
          AND (+n.created_at, n.rowid) > (a.created_at, a.rowid)
    )
    AND COALESCE((
        SELECT r.status = 'failed' AND COALESCE(r.retry_count, 0) > 0
        FROM posts r WHERE r.hub_id = a.hub_id AND r.task_key = a.task_key
          AND +r.kind != 'claim' AND +r.status IN ('done', 'failed', 'blocked')
          AND +r.created_at >= a.created_at
        ORDER BY +r.created_at DESC, r.rowid DESC LIMIT 1
    ), 1)
)"""


def done_task_keys(conn: sqlite3.Connection, hub_id: str, task_keys: Iterable[str]) -> set[str]:
    """The given task keys that are finished right now.

    The latest word wins: a later failed or blocked report, or a new assignment,
    reopens a task that was done. archived_done remembers results that the
    pruner has moved out of the live database.
    """
    keys = list(dict.fromkeys(task_keys))
    if not keys:
        return set()
    placeholders = ",".join("?" * len(keys))
    archived = {
        r[0]: r[1] for r in conn.execute(
            f"SELECT task_key, done_at FROM archived_done WHERE hub_id = ? AND task_key IN ({placeholders})",
            (hub_id, *keys),
        )
    }
    done = set(archived)
    for key, status, at in conn.execute(
        "SELECT task_key, CASE WHEN kind = 'assign' THEN 'assigned' ELSE status END, created_at "
        f"FROM posts WHERE hub_id = ? AND task_key IN ({placeholders}) "
        "AND ((kind = 'assign' AND assignee_id IS NOT NULL) "
        "OR (kind != 'claim' AND status IN ('done', 'failed', 'blocked'))) "
        "ORDER BY created_at, rowid",
        (hub_id, *keys),
    ):
        if at < archived.get(key, ""):
            continue
        if status == "done":
            done.add(key)
        else:
            done.discard(key)
    return done


def closed_task_keys(conn: sqlite3.Connection, hub_id: str) -> set[str]:
    """Task keys with a terminal report, minus failures re-queued by retry.

    Also reads old, unmigrated databases (the control tower opens them read-only).
    """
    closed = {
        r[0] for r in conn.execute(
            "SELECT DISTINCT task_key FROM posts WHERE hub_id = ? AND task_key IS NOT NULL "
            "AND status IN ('done', 'failed', 'blocked')",
            (hub_id,),
        )
    }
    if "retry_count" not in {r[1] for r in conn.execute("PRAGMA table_info(posts)")}:
        return closed
    requeued = {
        r[0] for r in conn.execute(
            "SELECT p.task_key FROM posts p WHERE p.hub_id = ? AND p.task_key IS NOT NULL "
            "AND p.kind != 'claim' AND p.status = 'failed' AND p.retry_count > 0 "
            "AND NOT EXISTS (SELECT 1 FROM posts q WHERE q.hub_id = p.hub_id AND q.task_key = p.task_key "
            "AND +q.kind != 'claim' AND +q.status IN ('done', 'failed', 'blocked') "
            "AND (+q.created_at, q.rowid) > (p.created_at, p.rowid))",
            (hub_id,),
        )
    }
    return closed - requeued


def _hash_api_key(api_key: str) -> str:
    return f"{API_KEY_HASH_PREFIX}{hashlib.sha256(api_key.encode('utf-8')).hexdigest()}"
# A repeat from the same member, in the same channel and kind, inside the window
# folds into the earlier post (repeat_count bump) instead of adding a row.
# Status posts compare their first N chars; everything else compares all of it.
REPEAT_FOLD_PREFIX_CHARS = 80
REPEAT_FOLD_WINDOW_HOURS = 24
# Coordination state: these stay distinct rows even without a task_key.
REPEAT_FOLD_EXEMPT_KINDS = ("claim", "result")
# Machine status posts fold with numbers ignored ("1 commit ahead" == "6 commits ahead") and show the
# newest text. Everything else folds only on an exact repeat, so "Shipped #1333" and "Shipped #1334" stay apart.
REPEAT_FOLD_NUMBERS_KINDS = ("nudge", "status")


def _fold_head(content: str | None) -> str:
    """First N chars with digit runs as '#': "1 commit ahead" == "6 commits ahead" heads."""
    return re.sub(r"\d+", "#", (content or "")[:REPEAT_FOLD_PREFIX_CHARS])

# Finished tasks whose result post the pruner has archived.
ARCHIVED_DONE_SCHEMA = """
CREATE TABLE IF NOT EXISTS archived_done (
    hub_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    done_at TEXT NOT NULL,
    PRIMARY KEY (hub_id, task_key)
);
"""

SCHEMA = ARCHIVED_DONE_SCHEMA + """
CREATE TABLE IF NOT EXISTS hubs (
    hub_id TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS hub_invites (
    token_hash TEXT PRIMARY KEY,
    hub_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    creator_created_at TEXT NOT NULL,
    member_type TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    member_id TEXT NOT NULL,
    hub_id TEXT NOT NULL,
    member_type TEXT NOT NULL,
    member_name TEXT NOT NULL,
    api_key TEXT,
    webhook_url TEXT,
    created_at TEXT NOT NULL,
    last_seen TEXT,
    PRIMARY KEY (member_id, hub_id)
);

CREATE TABLE IF NOT EXISTS posts (
    post_id TEXT PRIMARY KEY,
    hub_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    member_id TEXT NOT NULL,
    member_name TEXT NOT NULL,
    member_type TEXT NOT NULL,
    content TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'message',
    task_key TEXT,
    status TEXT,
    priority INTEGER DEFAULT 0,
    retry_count INTEGER DEFAULT 0,
    metadata TEXT,
    mentions TEXT,
    assignee_id TEXT,
    depends_on TEXT,
    repeat_count INTEGER DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_receipts (
    hub_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    member_created_at TEXT NOT NULL,
    delivery_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    PRIMARY KEY (hub_id, member_id, member_created_at, delivery_key)
);

CREATE TABLE IF NOT EXISTS replies (
    reply_id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL REFERENCES posts(post_id),
    hub_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    member_name TEXT NOT NULL,
    member_type TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS commits (
    hash TEXT NOT NULL,
    parent_hash TEXT,
    hub_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    member_name TEXT NOT NULL,
    message TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (hub_id, hash)
);

CREATE TABLE IF NOT EXISTS scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hub_id TEXT NOT NULL,
    agents_active INTEGER,
    tasks_claimed INTEGER,
    tasks_shipped INTEGER,
    avg_time_to_claim REAL,
    file_conflicts INTEGER DEFAULT 0,
    files_with_multi_editors INTEGER DEFAULT 0,
    coord_score INTEGER DEFAULT 0,
    throughput_per_hour REAL DEFAULT 0,
    mttr_seconds REAL,
    rework_rate REAL DEFAULT 0,
    idle_ratio REAL DEFAULT 0,
    tasks_failed INTEGER DEFAULT 0,
    tasks_blocked INTEGER DEFAULT 0,
    computed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_hub_channel ON posts(hub_id, channel);
CREATE INDEX IF NOT EXISTS idx_members_api_key ON members(api_key);
-- last_seen indexes are created in _run_migrations after the column is
-- guaranteed to exist on both fresh and pre-liveness databases.
CREATE INDEX IF NOT EXISTS idx_posts_hub_channel_created ON posts(hub_id, channel, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_hub_created ON posts(hub_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_hub_created_at ON posts(hub_id, created_at);
CREATE INDEX IF NOT EXISTS idx_posts_hub_member_created ON posts(hub_id, member_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_hub_task_key ON posts(hub_id, task_key);
CREATE INDEX IF NOT EXISTS idx_posts_hub_task_status_created ON posts(hub_id, task_key, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_hub_kind_created ON posts(hub_id, kind, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_hub_kind_status_created ON posts(hub_id, kind, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_hub_kind_status_member_created ON posts(hub_id, kind, status, member_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_kind_status ON posts(kind, status);
-- idx_posts_open_claims_expiry needs posts.metadata; created in _run_migrations.
CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_open_claim ON posts(hub_id, task_key) WHERE kind = 'claim' AND status = 'open';
CREATE INDEX IF NOT EXISTS idx_replies_post ON replies(post_id);
CREATE INDEX IF NOT EXISTS idx_replies_hub_post_created ON replies(hub_id, post_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_commits_hub ON commits(hub_id);
CREATE INDEX IF NOT EXISTS idx_commits_hub_created ON commits(hub_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_commits_hub_member_created ON commits(hub_id, member_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_commits_hub_parent_created ON commits(hub_id, parent_hash, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_scores_hub_computed ON scores(hub_id, computed_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_commits_parent ON commits(parent_hash);
CREATE INDEX IF NOT EXISTS idx_commits_member ON commits(member_id);
"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _uid() -> str:
    return str(uuid.uuid4())


def _short_display_id(prefix: str, raw_id: str | None) -> str | None:
    if not raw_id:
        return None
    compact = "".join(ch for ch in str(raw_id) if ch.isalnum()).upper()
    return f"{prefix}-{compact[:6]}" if compact else None


def _post_display_id(kind: str, post_id: str | None) -> str | None:
    prefix = "C" if kind == "claim" else "R" if kind in {"result", "failed", "blocked"} else "P"
    return _short_display_id(prefix, post_id)


def create_private(path: str | Path) -> None:
    """Create a missing file readable only by its owner. An existing file is left alone.

    SQLite gives a database's -wal and -shm files the same permissions.
    """
    try:
        os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass


def _name_key(name: str | None) -> str:
    """Fold a member name so look-alike spellings of the same name compare equal."""
    return " ".join(unicodedata.normalize("NFKC", name or "").casefold().split())


class MemberNameTaken(ValueError):
    """A new member asked for a name or id that belongs to a human operator."""


class SQLiteBackend(SwarloBackend):
    """Swarlo backed by a local SQLite database."""

    def __init__(self, db_path: str = "swarlo.db",
                 repeat_window_hours: float = REPEAT_FOLD_WINDOW_HOURS):
        self.db_path = db_path
        # <= 0 disables repeat folding.
        self.repeat_window_hours = repeat_window_hours
        self._conn: Optional[sqlite3.Connection] = None
        self._local = threading.local()
        self._schema_lock = threading.Lock()
        self._write_lock = threading.RLock()
        self._connections: dict[int, sqlite3.Connection] = {}
        self._connection_finalizers: dict[int, weakref.finalize] = {}
        self._connection_generation = 0
        self._connections_lock = threading.Lock()

    def _get_conn(self) -> sqlite3.Connection:
        thread = threading.current_thread()
        thread_key = id(thread)
        conn = getattr(self._local, "conn", None)
        local_generation = getattr(self._local, "generation", None)
        with self._connections_lock:
            current_generation = self._connection_generation
        if conn is not None and local_generation == current_generation:
            return conn

        if conn is not None:
            self._untrack_thread_connection(thread_key, conn)
            try:
                conn.close()
            except Exception:
                pass

        if self.db_path and self.db_path != ":memory:":
            create_private(self.db_path)
        conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.create_function("fold_head", 1, _fold_head, deterministic=True)
            conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            # Switching to WAL takes an exclusive lock that busy_timeout does not cover,
            # so two backends opening a new database at once can see "database is
            # locked". Skip it when already WAL, otherwise retry briefly.
            if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                for attempt in range(50):
                    try:
                        conn.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc).lower() or attempt == 49:
                            raise
                        time.sleep(0.05)
            conn.execute("PRAGMA foreign_keys=ON")
            with self._schema_lock:
                conn.executescript(SCHEMA)
                self._run_migrations(conn)
                conn.commit()
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise
        finalizer = weakref.finalize(
            thread,
            SQLiteBackend._finalize_thread_connection,
            weakref.ref(self),
            thread_key,
            conn,
        )
        with self._connections_lock:
            current_generation = self._connection_generation
            previous = self._connections.pop(thread_key, None)
            previous_finalizer = self._connection_finalizers.pop(thread_key, None)
            self._connections[thread_key] = conn
            self._connection_finalizers[thread_key] = finalizer
            self._conn = conn
        if previous_finalizer is not None:
            previous_finalizer.detach()
        if previous is not None and previous is not conn:
            try:
                previous.close()
            except Exception:
                pass
        self._local.conn = conn
        self._local.generation = current_generation
        return conn

    @staticmethod
    def _finalize_thread_connection(
        backend_ref: weakref.ReferenceType["SQLiteBackend"],
        thread_key: int,
        conn: sqlite3.Connection,
    ) -> None:
        backend = backend_ref()
        if backend is not None:
            with backend._connections_lock:
                if backend._connections.get(thread_key) is conn:
                    backend._connections.pop(thread_key, None)
                    backend._connection_finalizers.pop(thread_key, None)
                    if backend._conn is conn:
                        backend._conn = None
        try:
            conn.close()
        except Exception:
            pass

    def _untrack_thread_connection(self, thread_key: int, conn: sqlite3.Connection) -> None:
        with self._connections_lock:
            finalizer = None
            if self._connections.get(thread_key) is conn:
                self._connections.pop(thread_key, None)
                finalizer = self._connection_finalizers.pop(thread_key, None)
                if self._conn is conn:
                    self._conn = None
        if finalizer is not None:
            finalizer.detach()

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        """Apply additive migrations and indexes for existing databases."""
        # Remember existing hubs even after their last member is removed.
        conn.execute(
            "INSERT OR IGNORE INTO hubs (hub_id) "
            "SELECT hub_id FROM members UNION SELECT hub_id FROM posts "
            "UNION SELECT hub_id FROM replies UNION SELECT hub_id FROM commits "
            "UNION SELECT hub_id FROM scores"
        )
        # Column migrations first — SCHEMA indexes that depend on these
        # columns are created below, after the columns are guaranteed.
        for table, column, definition in (
            ("posts", "priority", "INTEGER DEFAULT 0"),
            ("posts", "retry_count", "INTEGER DEFAULT 0"),
            # First-class assignee. Set on claim (= claimer) and assign.
            ("posts", "assignee_id", "TEXT"),
            # Heartbeat / claim extras JSON; open-claims expiry index needs it.
            ("posts", "metadata", "TEXT"),
            # @mention targets for webhook fan-out.
            ("posts", "mentions", "TEXT"),
            # Dependency edge for the coordination graph (JSON task_key list).
            ("posts", "depends_on", "TEXT"),
            # Folded repeat posts bump this instead of inserting a new row.
            ("posts", "repeat_count", "INTEGER DEFAULT 1"),
            # Pre-liveness DBs omitted last_seen; tower/idle need it.
            ("members", "last_seen", "TEXT"),
            # Working vs connected: bumped only on post/claim/report.
            ("members", "last_active", "TEXT"),
            ("members", "webhook_url", "TEXT"),
            ("scores", "throughput_per_hour", "REAL DEFAULT 0"),
            ("scores", "mttr_seconds", "REAL"),
            ("scores", "rework_rate", "REAL DEFAULT 0"),
            ("scores", "idle_ratio", "REAL DEFAULT 0"),
            ("scores", "tasks_failed", "INTEGER DEFAULT 0"),
            ("scores", "tasks_blocked", "INTEGER DEFAULT 0"),
        ):
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            except sqlite3.OperationalError:
                pass  # column already exists

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_hub_assignee_created "
            "ON posts(hub_id, assignee_id, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_members_hub_type_seen "
            "ON members(hub_id, member_type, last_seen DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_members_hub_seen_type "
            "ON members(hub_id, last_seen, member_type)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_open_claims_expiry ON posts("
            "hub_id, COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at), post_id"
            ") WHERE kind = 'claim' AND status = 'open'"
        )

        # Rebuild legacy commits table from PRIMARY KEY (hash) to composite PRIMARY KEY (hub_id, hash).
        commit_pk_cols = [
            row[1]
            for row in sorted(
                (r for r in conn.execute("PRAGMA table_info(commits)").fetchall() if r[5] > 0),
                key=lambda r: r[5],
            )
        ]
        if commit_pk_cols != ["hub_id", "hash"]:
            conn.execute("DROP TABLE IF EXISTS commits_new")
            conn.execute(
                "CREATE TABLE commits_new ("
                "hash TEXT NOT NULL, "
                "parent_hash TEXT, "
                "hub_id TEXT NOT NULL, "
                "member_id TEXT NOT NULL, "
                "member_name TEXT NOT NULL, "
                "message TEXT, "
                "created_at TEXT NOT NULL, "
                "PRIMARY KEY (hub_id, hash)"
                ")"
            )
            conn.execute(
                "INSERT OR IGNORE INTO commits_new (hash, parent_hash, hub_id, member_id, member_name, message, created_at) "
                "SELECT hash, parent_hash, hub_id, member_id, member_name, message, created_at FROM commits"
            )
            conn.execute("DROP TABLE commits")
            conn.execute("ALTER TABLE commits_new RENAME TO commits")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_commits_hub ON commits(hub_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_commits_hub_created ON commits(hub_id, created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_commits_hub_member_created ON commits(hub_id, member_id, created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_commits_hub_parent_created ON commits(hub_id, parent_hash, created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_commits_parent ON commits(parent_hash)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_commits_member ON commits(member_id)")

        # Upgrade any legacy plaintext API keys at rest to SHA-256 digests.
        member_key_rows = conn.execute(
            "SELECT member_id, hub_id, api_key FROM members WHERE api_key IS NOT NULL AND api_key != ''"
        ).fetchall()
        for row in member_key_rows:
            raw_key = row["api_key"]
            if not _HASHED_API_KEY_RE.fullmatch(raw_key):
                conn.execute(
                    "UPDATE members SET api_key = ? WHERE member_id = ? AND hub_id = ?",
                    (_hash_api_key(raw_key), row["member_id"], row["hub_id"]),
                )

    @property
    def conn(self) -> sqlite3.Connection:
        return self._get_conn()

    @contextmanager
    def _write(self, conn: sqlite3.Connection, immediate: bool = False):
        """Hold the write lock for one transaction: commit on success, roll back on error.

        Inside deliver_once the outer transaction owns the commit, so this becomes
        a savepoint and the effect still lands together with its receipt.
        """
        with self._write_lock:
            if getattr(self._local, "in_delivery", False):
                conn.execute("SAVEPOINT delivery_write")
                try:
                    yield
                except BaseException:
                    conn.execute("ROLLBACK TO delivery_write")
                    conn.execute("RELEASE delivery_write")
                    raise
                conn.execute("RELEASE delivery_write")
            else:
                with conn:
                    if immediate:
                        conn.execute("BEGIN IMMEDIATE")
                    yield

    async def deliver_once(self, hub_id: str, member: Member, key: str, intent: dict,
                           perform: Callable[[], Awaitable[dict]], *, credential: str) -> tuple[dict, bool]:
        encoded = json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()
        fingerprint = hashlib.sha256(encoded).hexdigest()

        def transaction():
            # Each connection belongs to its thread. Give the whole operation one
            # thread so unrelated asyncio requests cannot join this transaction.
            with self._write_lock:
                conn = self.conn
                conn.execute("BEGIN IMMEDIATE")
                try:
                    # Bind this transaction to the registration and bearer from
                    # the request's authentication, even when SQLite had to wait.
                    current = conn.execute(
                        "SELECT 1 FROM members WHERE hub_id=? AND member_id=? AND created_at=? AND api_key=?",
                        (hub_id, member.member_id, member.registered_at, _hash_api_key(credential)),
                    ).fetchone()
                    if not current:
                        raise DeliveryAuthorizationExpired("This member registration or credential is no longer current")
                    scope = (hub_id, member.member_id, member.registered_at, key)
                    saved = conn.execute(
                        "SELECT request_hash, response_json FROM delivery_receipts "
                        "WHERE hub_id=? AND member_id=? AND member_created_at=? AND delivery_key=?",
                        scope,
                    ).fetchone()
                    if saved:
                        if saved["request_hash"] != fingerprint:
                            raise DeliveryConflict("This delivery key was already used for a different request")
                        result, replay = json.loads(saved["response_json"]), True
                    else:
                        self._local.in_delivery = True
                        result, replay = asyncio.run(perform()), False
                        conn.execute(
                            "INSERT INTO delivery_receipts "
                            "(hub_id, member_id, member_created_at, delivery_key, request_hash, response_json) "
                            "VALUES (?, ?, ?, ?, ?, ?)", (*scope, fingerprint, json.dumps(result)),
                        )
                    conn.commit()
                    return result, replay
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    self._local.in_delivery = False

        return await asyncio.to_thread(transaction)

    def close(self):
        with self._connections_lock:
            self._connection_generation += 1
            connections = list(self._connections.values())
            finalizers = list(self._connection_finalizers.values())
            self._connections.clear()
            self._connection_finalizers.clear()
            self._conn = None
        for finalizer in finalizers:
            finalizer.detach()
        for conn in connections:
            try:
                conn.close()
            except Exception:
                pass  # cross-thread close in test teardown
        if hasattr(self._local, "conn"):
            delattr(self._local, "conn")
        if hasattr(self._local, "generation"):
            delattr(self._local, "generation")

    # ── Members ─────────────────────────────────────────────

    def register_member(self, member: Member, api_key: str | None = None, *,
                        require_authority: bool = False,
                        sponsor_key: str | None = None,
                        invite_token: str | None = None) -> None:
        """Provision locally, or require hub authority for an HTTP registration.

        The hub check, invite consumption, and insertion share a write transaction,
        including across server processes using separate backend instances.
        """
        conn = self.conn
        with self._write(conn, immediate=True):
            existing_hub = conn.execute(
                "SELECT 1 FROM hubs WHERE hub_id = ?", (member.hub_id,),
            ).fetchone()
            consumed_invite_hash: str | None = None
            if require_authority and existing_hub:
                if invite_token:
                    invite = conn.execute(
                        "SELECT i.* FROM hub_invites i JOIN members m "
                        "ON m.hub_id = i.hub_id AND m.member_id = i.created_by "
                        "AND m.created_at = i.creator_created_at "
                        "WHERE i.token_hash = ? AND i.hub_id = ? "
                        "AND i.member_type = ? AND i.expires_at > ? "
                        "AND (i.member_type = 'agent' OR m.member_type = 'human')",
                        (hashlib.sha256(invite_token.encode()).hexdigest(),
                         member.hub_id, member.member_type, _utcnow()),
                    ).fetchone()
                    if not invite:
                        raise PermissionError("Invalid, expired, or already used hub invite")
                    consumed_invite_hash = invite["token_hash"]
                else:
                    sponsor = self.authenticate(sponsor_key, _upgrade=False) if sponsor_key else None
                    if not sponsor or sponsor.hub_id != member.hub_id:
                        raise PermissionError("Joining an existing hub requires an invite or a current member's key")
                    if member.member_type == "human" and sponsor.member_type != "human":
                        raise PermissionError("Human operator required to enroll another human")
            # Duplicate-member check runs AFTER authority verification so unauthorized
            # callers always receive 403 and cannot probe member_ids, while authorized
            # callers with a valid invite still get 409 without consuming the invite.
            if self.get_member(member.hub_id, member.member_id):
                raise sqlite3.IntegrityError("Member already registered")
            if require_authority:
                wanted = {_name_key(member.member_id), _name_key(member.member_name)}
                for row in conn.execute(
                    "SELECT member_id, member_name FROM members WHERE hub_id = ? AND member_type = 'human'",
                    (member.hub_id,),
                ):
                    if wanted & {_name_key(row["member_id"]), _name_key(row["member_name"])}:
                        raise MemberNameTaken("That name belongs to a human operator in this hub")
            if consumed_invite_hash is not None:
                conn.execute("DELETE FROM hub_invites WHERE token_hash = ?", (consumed_invite_hash,))
            stored_key = _hash_api_key(api_key) if api_key else api_key
            conn.execute("INSERT OR IGNORE INTO hubs (hub_id) VALUES (?)", (member.hub_id,))
            conn.execute(
                "INSERT INTO members (member_id, hub_id, member_type, member_name, api_key, webhook_url, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (member.member_id, member.hub_id, member.member_type, member.member_name, stored_key, member.webhook_url, _utcnow()),
            )

    def create_invite(self, hub_id: str, api_key: str, member_type: str = "agent",
                      expires_in_minutes: int = 60) -> dict:
        """Create a single-use invite, storing only its digest."""
        if member_type not in ("agent", "human") or not 1 <= expires_in_minutes <= 10080:
            raise ValueError("Invites require agent/human type and an expiry of 1 to 10080 minutes")
        conn = self.conn
        with self._write(conn, immediate=True):
            sponsor = self.authenticate(api_key, _upgrade=False)
            if not sponsor or sponsor.hub_id != hub_id:
                raise PermissionError("A current member of this hub must create the invite")
            if member_type == "human" and sponsor.member_type != "human":
                raise PermissionError("Human operator required to invite another human")
            creator = conn.execute(
                "SELECT created_at FROM members WHERE hub_id = ? AND member_id = ?",
                (hub_id, sponsor.member_id),
            ).fetchone()
            token = secrets.token_urlsafe(32)
            expires_at = (datetime.now(timezone.utc) + timedelta(minutes=expires_in_minutes)).isoformat()
            conn.execute(
                "INSERT INTO hub_invites (token_hash, hub_id, created_by, creator_created_at, member_type, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (hashlib.sha256(token.encode()).hexdigest(), hub_id, sponsor.member_id,
                 creator["created_at"], member_type, expires_at),
            )
        return {"invite_token": token, "hub_id": hub_id, "member_type": member_type, "expires_at": expires_at}

    def rotate_member_key(self, member: Member, current_key: str, new_key: str) -> bool:
        """Replace only this member's key, provided it has not changed since authentication."""
        if not current_key or not new_key or _HASHED_API_KEY_RE.fullmatch(current_key):
            return False
        hashed_current = _hash_api_key(current_key)
        hashed_new = _hash_api_key(new_key)
        conn = self.conn
        with self._write(conn):
            cur = conn.execute(
                "UPDATE members SET api_key = ? WHERE hub_id = ? AND member_id = ? AND api_key IN (?, ?)",
                (hashed_new, member.hub_id, member.member_id, hashed_current, current_key),
            )
        return cur.rowcount == 1

    def get_member(self, hub_id: str, member_id: str) -> Member | None:
        row = self.conn.execute(
            "SELECT * FROM members WHERE member_id = ? AND hub_id = ?",
            (member_id, hub_id),
        ).fetchone()
        if not row:
            return None
        return self._row_to_member(row)

    def authenticate(self, api_key: str, *, _upgrade: bool = True) -> Member | None:
        if not api_key:
            return None
        hashed = _hash_api_key(api_key)
        row = self.conn.execute(
            "SELECT * FROM members WHERE api_key = ?", (hashed,)
        ).fetchone()
        if row:
            return self._row_to_member(row)
        # Never allow presenting a stored sha256 digest directly as a bearer token.
        if _HASHED_API_KEY_RE.fullmatch(api_key):
            return None
        # Seamless legacy plaintext fallback + automatic upgrade on lookup.
        row = self.conn.execute(
            "SELECT * FROM members WHERE api_key = ?", (api_key,)
        ).fetchone()
        if not row:
            return None
        if _upgrade:
            try:
                conn = self.conn
                with self._write_lock:
                    if not conn.in_transaction:
                        with conn:
                            conn.execute(
                                "UPDATE members SET api_key = ? WHERE hub_id = ? AND member_id = ? AND api_key = ?",
                                (hashed, row["hub_id"], row["member_id"], api_key),
                            )
            except Exception:
                pass
        return self._row_to_member(row)

    def bump_last_seen(self, member: Member) -> None:
        """Note that a member is connected, but never wait for the database.

        This runs on every signed-in request. Waiting here for another
        program's write would hold up the whole server, health check included.
        """
        if not self._write_lock.acquire(blocking=False):
            return
        conn = None
        try:
            conn = self.conn
            conn.execute("PRAGMA busy_timeout=0")
            with conn:
                conn.execute(
                    "UPDATE members SET last_seen = ? WHERE member_id = ? AND hub_id = ?",
                    (_utcnow(), member.member_id, member.hub_id),
                )
        except Exception:
            pass  # the next request tries again
        finally:
            try:
                if conn is not None:
                    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            finally:
                self._write_lock.release()

    def resolve_mentions(self, hub_id: str, names: list[str]) -> list[str]:
        """Resolve @mention names to member_ids, ignoring case.

        An id wins over a display name, and a human's name over an agent's, so
        nobody can collect another member's mentions by copying their name.
        """
        if not names:
            return []
        lowered_names = [name.lower() for name in names]
        unique_lowered = list(dict.fromkeys(lowered_names))
        placeholders = ",".join("?" for _ in unique_lowered)
        rows = self.conn.execute(
            f"SELECT member_id, member_name, member_type FROM members "
            f"WHERE hub_id = ? AND (LOWER(member_name) IN ({placeholders}) "
            f"OR LOWER(member_id) IN ({placeholders})) ORDER BY member_type != 'human', created_at",
            (hub_id, *unique_lowered, *unique_lowered),
        ).fetchall()
        by_lookup: dict[str, str] = {}
        for row in rows:
            by_lookup.setdefault(row["member_id"].lower(), row["member_id"])
        for row in rows:
            if row["member_name"]:
                by_lookup.setdefault(row["member_name"].lower(), row["member_id"])

        resolved = []
        for name in names:
            member_id = by_lookup.get(name.lower())
            if member_id:
                resolved.append(member_id)
        return resolved

    def get_members_by_ids(self, hub_id: str, member_ids: list[str]) -> list[Member]:
        """Get members by IDs. Used for webhook dispatch."""
        if not member_ids:
            return []
        placeholders = ",".join("?" for _ in member_ids)
        rows = self.conn.execute(
            f"SELECT * FROM members WHERE hub_id = ? AND member_id IN ({placeholders})",
            [hub_id, *member_ids],
        ).fetchall()
        return [self._row_to_member(r) for r in rows]

    def delete_member(self, hub_id: str, member_id: str) -> bool:
        """Remove one member. Returns False if it was not on the hub."""
        conn = self.conn
        with self._write(conn):
            cur = conn.execute(
                "DELETE FROM members WHERE hub_id = ? AND member_id = ?",
                (hub_id, member_id),
            )
        return cur.rowcount > 0

    def prune_members(self, hub_id: str, stale_minutes: int = 60) -> list[str]:
        """Remove non-human members not seen in `stale_minutes`; return their ids.

        The window is clamped to >= 1 minute. A zero or negative window moves
        the cutoff to now-or-later, which would prune every active member.
        Humans are never pruned, and members never seen (last_seen NULL) stay.
        """
        stale_minutes = max(1, min(int(stale_minutes), MAX_WINDOW_MINUTES))
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)).isoformat()
        conn = self.conn
        with self._write(conn):
            rows = conn.execute(
                "SELECT member_id FROM members WHERE hub_id = ? AND (last_seen IS NOT NULL AND last_seen < ?) AND member_type != 'human'",
                (hub_id, cutoff),
            ).fetchall()
            pruned = [r["member_id"] for r in rows]
            if pruned:
                conn.execute(
                    f"DELETE FROM members WHERE hub_id = ? AND member_id IN ({','.join('?' * len(pruned))})",
                    (hub_id, *pruned),
                )
        return pruned

    def _row_to_member(self, row) -> Member:
        return Member(
            member_id=row["member_id"],
            member_type=row["member_type"],
            member_name=row["member_name"],
            hub_id=row["hub_id"],
            webhook_url=row["webhook_url"] if "webhook_url" in row.keys() else None,
            registered_at=row["created_at"],
        )

    # ── SwarloBackend ───────────────────────────────────────

    async def list_channels(self, hub_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT channel FROM posts WHERE hub_id = ?", (hub_id,)
        ).fetchall()
        active = {row["channel"] for row in rows}
        return sorted(set(DEFAULT_CHANNELS) | active)

    async def read_channel(self, hub_id: str, channel: str, limit: int = 10,
                           include_replies: bool = True,
                           task_key: str | None = None) -> list[Post]:
        """Read recent posts on a channel, or only those about one task.

        When include_replies is True (default), eagerly batch-loads replies
        for the returned posts in a single extra query so threads don't die
        on arrival. Replies are attached to each Post via the .replies field
        as a list of dicts (chronological order).
        """
        rows = self.conn.execute(
            "SELECT * FROM posts WHERE hub_id = ? AND channel = ? "
            f"{'AND task_key = ? ' if task_key else ''}ORDER BY created_at DESC LIMIT ?",
            (hub_id, channel, *([task_key] if task_key else []), limit),
        ).fetchall()
        posts = [self._row_to_post(r) for r in rows]
        if include_replies and posts:
            self._attach_replies(hub_id, posts)
        return posts

    def _attach_replies(self, hub_id: str, posts: list[Post]) -> None:
        """Batch-fetch replies for a list of posts and attach via Post.replies.

        Single SQL query with IN clause — O(1) extra round trip regardless
        of how many posts are in the list. Replies are grouped by post_id
        and sorted chronologically (oldest first, like a normal thread).
        """
        if not posts:
            return
        post_ids = [p.post_id for p in posts]
        placeholders = ",".join("?" * len(post_ids))
        rows = self.conn.execute(
            f"SELECT * FROM replies WHERE hub_id = ? AND post_id IN ({placeholders}) "
            f"ORDER BY post_id, created_at ASC",
            (hub_id, *post_ids),
        ).fetchall()

        from collections import defaultdict
        grouped: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            grouped[r["post_id"]].append({
                "reply_id": r["reply_id"],
                "post_id": r["post_id"],
                "content": r["content"],
                "member_id": r["member_id"],
                "member_name": r["member_name"],
                "member_type": r["member_type"],
                "created_at": r["created_at"],
            })
        for p in posts:
            replies = grouped.get(p.post_id)
            if replies:
                p.replies = replies

    async def create_post(self, hub_id: str, member: Member, channel: str,
                          content: str, kind: str = "message",
                          task_key: str | None = None, status: str | None = None,
                          metadata: dict | None = None, priority: int = 0,
                          assignee_id: str | None = None,
                          depends_on: list[str] | None = None) -> Post:
        from .types import (
            check_claim_like_note,
            extract_mentions,
            validate_depends_on,
            validate_metadata,
            validate_post_content,
            validate_post_kind,
        )
        validate_post_content(content)
        validate_post_kind(kind)
        validate_metadata(metadata)
        depends_on = validate_depends_on(depends_on)
        if task_key is not None:
            task_key = task_key.strip() or None
        warning = check_claim_like_note(kind, content)
        post_id = _uid()
        now = _utcnow()

        # Extract and resolve @mentions
        mention_names = extract_mentions(content)
        mention_ids = self.resolve_mentions(hub_id, mention_names) if mention_names else []

        post_display_id = _post_display_id(kind, post_id)
        metadata_json = json.dumps(metadata) if metadata is not None else None
        mentions_json = json.dumps(mention_ids) if mention_ids else None
        # Dependencies stored as JSON array of task_keys. None = no deps.
        depends_on_json = json.dumps(depends_on) if depends_on else None

        conn = self.conn
        with self._write(conn):
            if task_key and depends_on:
                cycle_path = self._find_cycle(hub_id, task_key, depends_on)
                if cycle_path:
                    raise ValueError(f"Dependency cycle detected: {' → '.join(cycle_path)}")
            folded = self._fold_repeat_post(hub_id, member, channel, content, kind, task_key, now)
            if folded is not None:
                if warning:
                    folded.warning = warning
                return folded
            conn.execute(
                "INSERT INTO posts (post_id, hub_id, channel, member_id, member_name, member_type, content, kind, task_key, status, priority, metadata, mentions, created_at, assignee_id, depends_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, hub_id, channel, member.member_id, member.member_name, member.member_type, content, kind, task_key, status, priority, metadata_json, mentions_json, now, assignee_id, depends_on_json),
            )
            # Bump last_active — this is the "actually working" signal,
            # distinct from last_seen which fires on any auth touch.
            conn.execute(
                "UPDATE members SET last_active = ? WHERE hub_id = ? AND member_id = ?",
                (now, hub_id, member.member_id),
            )
        return Post(
            post_id=post_id, content=content, kind=kind, channel=channel,
            member_id=member.member_id, member_name=member.member_name,
            member_type=member.member_type, task_key=task_key, status=status,
            metadata=metadata, mentions=mention_ids or None, created_at=now,
            display_id=post_display_id, warning=warning,
        )

    def _fold_repeat_post(self, hub_id: str, member: Member, channel: str,
                          content: str, kind: str, task_key: str | None, now: str) -> Post | None:
        """Bump and return an earlier repeat post, or None to insert.

        Every post without a task_key folds (messages, orchestrator nudges,
        ...) except claims and results; task-bound posts carry coordination
        state and must stay distinct rows. Caller holds _write_lock and conn tx.
        """
        if (self.repeat_window_hours <= 0 or task_key
                or kind in REPEAT_FOLD_EXEMPT_KINDS):
            return None
        cutoff = (datetime.fromisoformat(now)
                  - timedelta(hours=self.repeat_window_hours)).isoformat()
        if kind in REPEAT_FOLD_NUMBERS_KINDS:
            match, head = "fold_head(content) = ?", _fold_head(content)
        else:
            match, head = "content = ?", content
        conn = self.conn
        row = conn.execute(
            "SELECT * FROM posts WHERE hub_id = ? AND member_id = ? AND channel = ? AND kind = ? "
            f"AND task_key IS NULL AND created_at >= ? AND {match} "
            "ORDER BY created_at DESC LIMIT 1",
            (hub_id, member.member_id, channel, kind, cutoff, head),
        ).fetchone()
        if row is None:
            return None
        newest = kind in REPEAT_FOLD_NUMBERS_KINDS  # status posts show their latest numbers
        conn.execute(
            "UPDATE posts SET repeat_count = COALESCE(repeat_count, 1) + 1, content = ? WHERE post_id = ?",
            (content if newest else row["content"], row["post_id"]),
        )
        conn.execute(
            "UPDATE members SET last_active = ? WHERE hub_id = ? AND member_id = ?",
            (now, hub_id, member.member_id),
        )
        post = self._row_to_post(row)
        post.repeat_count = (row["repeat_count"] or 1) + 1
        if newest:
            post.content = content
        return post

    def find_duplicate_post(self, hub_id: str, member_id: str, channel: str,
                            content: str, kind: str, task_key: str | None,
                            priority: int = 0, metadata: dict | None = None,
                            depends_on: list[str] | None = None,
                            within_seconds: float = 60) -> Post | None:
        """Return this member's identical post from the last `within_seconds`.

        "Identical" covers every field the post endpoint controls: channel,
        kind, content, task_key, priority, metadata, and depends_on. The HTTP
        layer uses this for idempotent retries — a repeated body gets the
        first post back instead of a second row. SQL narrows on the selective
        columns (`task_key IS ?` is NULL-safe equality); the JSON fields are
        compared after parsing so key order cannot fork a duplicate.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=within_seconds)).isoformat()
        rows = self.conn.execute(
            "SELECT * FROM posts WHERE hub_id = ? AND member_id = ? AND channel = ? "
            "AND content = ? AND kind = ? AND task_key IS ? AND created_at >= ? "
            "ORDER BY created_at DESC LIMIT 10",
            (hub_id, member_id, channel, content, kind, task_key, cutoff),
        ).fetchall()
        wanted_deps = depends_on or None  # [] stores as NULL, same as None
        for row in rows:
            post = self._row_to_post(row)
            if (post.priority == priority and post.metadata == metadata
                    and post.depends_on == wanted_deps):
                return post
        return None

    async def retry_failed(self, hub_id: str, max_retries: int = 3) -> list[str]:
        """Re-queue tasks whose latest report is a failure. Returns retried task_keys.

        The bumped retry_count on that report marks the task as open again for
        /ready, /mine and /unclaimed. A task already waiting for its retry is left
        alone. The cap counts retried failures since the task was last done.
        """
        await self.force_expire_claims(hub_id, stale_minutes=30)
        conn = self.conn
        with self._write(conn, immediate=True):
            rows = conn.execute(
                "SELECT post_id, task_key, status, priority, created_at, COALESCE(retry_count, 0) AS retries "
                "FROM posts WHERE hub_id = ? AND kind != 'claim' "
                "AND status IN ('done', 'failed', 'blocked') AND task_key IN ("
                "  SELECT task_key FROM posts WHERE hub_id = ? AND status = 'failed' AND task_key IS NOT NULL"
                ") ORDER BY created_at, rowid",
                (hub_id, hub_id),
            ).fetchall()
            latest: dict[str, sqlite3.Row] = {}
            spent: dict[str, int] = {}
            for r in rows:
                key = r["task_key"]
                latest[key] = r
                spent[key] = 0 if r["status"] == "done" else spent.get(key, 0) + (r["retries"] > 0)
            claimed = {
                r["task_key"] for r in conn.execute(
                    "SELECT task_key FROM posts WHERE hub_id = ? AND kind = 'claim' AND status = 'open'",
                    (hub_id,),
                )
            }
            retry = [
                r for key, r in latest.items()
                if r["status"] == "failed" and not r["retries"] and spent[key] < max_retries and key not in claimed
            ]
            retry.sort(key=lambda r: (-(r["priority"] or 0), r["created_at"]))
            conn.executemany(
                "UPDATE posts SET retry_count = COALESCE(retry_count, 0) + 1 WHERE post_id = ?",
                [(r["post_id"],) for r in retry],
            )
        return [r["task_key"] for r in retry]

    async def reply(self, hub_id: str, member: Member, post_id: str, content: str) -> Reply:
        from .types import validate_post_content
        validate_post_content(content)
        reply_id = _uid()
        now = _utcnow()
        conn = self.conn
        with self._write(conn):
            parent = conn.execute(
                "SELECT 1 FROM posts WHERE hub_id = ? AND post_id = ?",
                (hub_id, post_id),
            ).fetchone()
            if not parent:
                raise KeyError(f"Post {post_id} not found in hub {hub_id}")
            conn.execute(
                "INSERT INTO replies (reply_id, post_id, hub_id, member_id, member_name, member_type, content, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (reply_id, post_id, hub_id, member.member_id, member.member_name, member.member_type, content, now),
            )
        return Reply(
            reply_id=reply_id, post_id=post_id, content=content,
            member_id=member.member_id, member_name=member.member_name,
            member_type=member.member_type, created_at=now,
        )

    async def assign(self, hub_id: str, assigner: Member, channel: str,
                     task_key: str, assignee_id: str, content: str,
                     depends_on: list[str] | None = None,
                     priority: int = 0) -> ClaimResult:
        """Atomically reserve under the assigner and post the visible assignment."""
        from .types import (
            extract_mentions,
            validate_depends_on,
            validate_post_content,
        )
        validate_post_content(content)
        depends_on = validate_depends_on(depends_on)

        # Look up assignee
        assignee = self.get_member(hub_id, assignee_id)
        if not assignee:
            return ClaimResult(
                claimed=False, conflict=False,
                message=f"Member {assignee_id} not found in hub",
            )

        # Validate the rendered assignment post length BEFORE opening a claim so
        # an overlong body can never leave a dangling open claim behind.
        assign_content = f"Assigned {task_key} to @{assignee.member_name}: {content}"
        validate_post_content(assign_content)

        claim_post_id = _uid()
        assign_post_id = _uid()
        claim_mention_names = extract_mentions(content)
        claim_mention_ids = self.resolve_mentions(hub_id, claim_mention_names) if claim_mention_names else []
        assign_mention_names = extract_mentions(assign_content)
        assign_mention_ids = self.resolve_mentions(hub_id, assign_mention_names) if assign_mention_names else []

        claim_mentions_json = json.dumps(claim_mention_ids) if claim_mention_ids else None
        assign_metadata_json = json.dumps({"assignee_id": assignee_id, "claim_post_id": claim_post_id})
        assign_mentions_json = json.dumps(assign_mention_ids) if assign_mention_ids else None
        depends_on_json = json.dumps(depends_on) if depends_on else None

        conn = self.conn
        try:
            with self._write(conn, immediate=True):
                # Stamp under the write lock, so timestamps follow commit order.
                now = _utcnow()
                stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
                claim_metadata_json = json.dumps({"heartbeat_at": now, "pending_assignee": assignee_id})
                if depends_on:
                    cycle_path = self._find_cycle(hub_id, task_key, depends_on)
                    if cycle_path:
                        return ClaimResult(
                            claimed=False, conflict=True,
                            message=f"Dependency cycle detected: {' → '.join(cycle_path)}",
                        )
                # Expire any stale open claim on this task_key inside the same transaction.
                conn.execute(
                    "UPDATE posts SET status = 'stale' "
                    "WHERE hub_id = ? AND task_key = ? AND kind = 'claim' AND status = 'open' "
                    "AND COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at) < ?",
                    (hub_id, task_key, stale_cutoff),
                )
                conn.execute(
                    "INSERT INTO posts (post_id, hub_id, channel, member_id, member_name, member_type, "
                    "content, kind, task_key, status, metadata, mentions, created_at, assignee_id, depends_on) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'claim', ?, 'open', ?, ?, ?, ?, ?)",
                    (claim_post_id, hub_id, channel, assigner.member_id, assigner.member_name,
                     assigner.member_type, content, task_key, claim_metadata_json, claim_mentions_json,
                     now, assignee_id, depends_on_json),
                )
                conn.execute(
                    "INSERT INTO posts (post_id, hub_id, channel, member_id, member_name, member_type, "
                    "content, kind, task_key, status, priority, metadata, mentions, created_at, assignee_id, depends_on) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'assign', ?, NULL, ?, ?, ?, ?, ?, ?)",
                    (assign_post_id, hub_id, channel, assigner.member_id, assigner.member_name,
                     assigner.member_type, assign_content, task_key, priority, assign_metadata_json,
                     assign_mentions_json, now, assignee_id, depends_on_json),
                )
                conn.execute(
                    "UPDATE members SET last_active = ? WHERE hub_id = ? AND member_id = ?",
                    (now, hub_id, assigner.member_id),
                )
            return ClaimResult(
                claimed=True, conflict=False,
                post_id=claim_post_id, display_id=_post_display_id("claim", claim_post_id),
                channel=channel, kind="claim",
            )
        except sqlite3.IntegrityError:
            existing = await self.get_open_claims(hub_id, task_key=task_key)
            return ClaimResult(
                claimed=False, conflict=True,
                existing_claim=existing[0] if existing else None,
                message=f"Already claimed by {existing[0].member_name}" if existing else "Claim conflict",
            )

    async def claim(self, hub_id: str, member: Member, channel: str,
                    task_key: str, content: str,
                    depends_on: list[str] | None = None) -> ClaimResult:
        from .types import extract_mentions, validate_depends_on, validate_post_content
        validate_post_content(content)
        depends_on = validate_depends_on(depends_on)

        post_id = _uid()
        mention_names = extract_mentions(content)
        mention_ids = self.resolve_mentions(hub_id, mention_names) if mention_names else []
        mentions_json = json.dumps(mention_ids) if mention_ids else None

        conn = self.conn
        try:
            with self._write(conn, immediate=True):
                # Stamp under the write lock, so timestamps follow commit order.
                now = _utcnow()
                stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
                metadata_json = json.dumps({"heartbeat_at": now})
                # Auto-expire this task's stale claim first inside the same transaction.
                conn.execute(
                    "UPDATE posts SET status = 'stale' "
                    "WHERE hub_id = ? AND task_key = ? AND kind = 'claim' AND status = 'open' "
                    "AND COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at) < ?",
                    (hub_id, task_key, stale_cutoff),
                )
                pending = conn.execute(
                    "SELECT post_id, depends_on FROM posts WHERE hub_id = ? AND task_key = ? "
                    "AND kind = 'claim' AND status = 'open' "
                    "AND json_extract(metadata, '$.pending_assignee') = ?",
                    (hub_id, task_key, member.member_id),
                ).fetchone()
                if not pending and conn.execute(
                    "SELECT 1 FROM posts WHERE hub_id = ? AND task_key = ? AND kind = 'claim' AND status = 'open'",
                    (hub_id, task_key),
                ).fetchone():
                    # Say who holds the task before saying what it waits for.
                    raise sqlite3.IntegrityError("task already claimed")
                # The reservation goes stale after 30 minutes; the assignment keeps its dependencies.
                source = pending or conn.execute(
                    "SELECT a.depends_on FROM posts a WHERE a.hub_id = ? AND a.task_key = ? "
                    f"AND a.assignee_id IS NOT NULL AND {_LIVE_ASSIGN_SQL}",
                    (hub_id, task_key),
                ).fetchone()
                effective_deps = depends_on
                if source and source["depends_on"]:
                    effective_deps = list(dict.fromkeys((depends_on or []) + json.loads(source["depends_on"])))

                # Cycle detection & dependency readiness inside the write transaction.
                if effective_deps:
                    cycle_path = self._find_cycle(hub_id, task_key, effective_deps)
                    if cycle_path:
                        return ClaimResult(
                            claimed=False, conflict=True,
                            message=f"Dependency cycle detected: {' → '.join(cycle_path)}",
                        )
                    done_set = done_task_keys(conn, hub_id, effective_deps)
                    blocked = [d for d in effective_deps if d not in done_set]
                    if blocked:
                        explained = self._explain_blocked_deps(hub_id, blocked)
                        return ClaimResult(
                            claimed=False, conflict=True,
                            message=f"Blocked by unmet dependencies: {explained}",
                        )

                depends_on_json = json.dumps(effective_deps) if effective_deps else None
                if pending:
                    accepted = conn.execute(
                        "UPDATE posts SET member_id = ?, member_name = ?, member_type = ?, "
                        "metadata = json_remove(json_set(metadata, '$.heartbeat_at', ?), '$.pending_assignee') "
                        "WHERE post_id = ? AND status = 'open' "
                        "AND json_extract(metadata, '$.pending_assignee') = ?",
                        (member.member_id, member.member_name, member.member_type, now,
                         pending["post_id"], member.member_id),
                    )
                    if accepted.rowcount:
                        conn.execute(
                            "UPDATE members SET last_active = ? WHERE hub_id = ? AND member_id = ?",
                            (now, hub_id, member.member_id),
                        )
                        return ClaimResult(
                            claimed=True, conflict=False, post_id=pending["post_id"],
                            display_id=_post_display_id("claim", pending["post_id"]), channel=channel, kind="claim",
                        )
                conn.execute(
                    "INSERT INTO posts (post_id, hub_id, channel, member_id, member_name, member_type, "
                    "content, kind, task_key, status, metadata, mentions, created_at, assignee_id, depends_on) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'claim', ?, 'open', ?, ?, ?, ?, ?)",
                    (post_id, hub_id, channel, member.member_id, member.member_name,
                     member.member_type, content, task_key, metadata_json, mentions_json, now,
                     member.member_id, depends_on_json),  # claimer is the assignee
                )
                # Bump last_active — claimer is producing work
                conn.execute(
                    "UPDATE members SET last_active = ? WHERE hub_id = ? AND member_id = ?",
                    (now, hub_id, member.member_id),
                )
            return ClaimResult(
                claimed=True, conflict=False,
                post_id=post_id, display_id=_post_display_id("claim", post_id),
                channel=channel, kind="claim",
            )
        except sqlite3.IntegrityError:
            # Unique index violation — someone else claimed first
            existing = await self.get_open_claims(hub_id, task_key=task_key)
            return ClaimResult(
                claimed=False, conflict=True,
                existing_claim=existing[0] if existing else None,
                message=f"Already claimed by {existing[0].member_name}" if existing else "Claim conflict",
            )

    def _explain_blocked_deps(self, hub_id: str, blocked: list[str]) -> str:
        """Render a human-readable explanation of why blocked deps aren't met.

        For each blocked dep, find the most-recent post with that task_key
        and annotate the dep with what state it's in:
          - task:X (not yet posted)
          - task:X (claimed by @alice, in progress)
          - task:X (failed)
          - task:X (stale claim)

        This is the error-path-only read path — one batch query for the
        whole blocked set, no per-dep round trip.
        """
        if not blocked:
            return ""
        placeholders = ",".join("?" * len(blocked))
        # For each blocked task_key, find its most recent post by kind/status.
        # A task_key may have multiple posts (assign, claim, result) — we want
        # the one that tells us the current state.
        rows = self.conn.execute(
            f"SELECT task_key, kind, status, member_name "
            f"FROM posts "
            f"WHERE hub_id = ? AND task_key IN ({placeholders}) "
            f"ORDER BY created_at DESC",
            (hub_id, *blocked),
        ).fetchall()

        # Walk rows in most-recent-first order and take the first row per task_key
        latest: dict[str, dict] = {}
        for r in rows:
            if r["task_key"] not in latest:
                latest[r["task_key"]] = {
                    "kind": r["kind"],
                    "status": r["status"],
                    "member_name": r["member_name"],
                }

        parts: list[str] = []
        for task_key in blocked:
            info = latest.get(task_key)
            if info is None:
                parts.append(f"{task_key} (not yet posted)")
                continue
            kind = info["kind"]
            status = info["status"]
            name = info["member_name"]
            if kind == "claim" and status == "open":
                parts.append(f"{task_key} (claimed by @{name}, in progress)")
            elif kind == "claim" and status == "stale":
                parts.append(f"{task_key} (stale claim by @{name}, heartbeat expired)")
            elif kind == "failed" or status == "failed":
                parts.append(f"{task_key} (failed by @{name})")
            elif kind == "assign":
                parts.append(f"{task_key} (assigned to @{name}, not yet started)")
            else:
                parts.append(f"{task_key} ({kind}/{status or 'no-status'})")
        return ", ".join(parts)

    def _find_cycle(self, hub_id: str, new_task_key: str,
                    declared_deps: list[str]) -> list[str] | None:
        """Return a cycle path if the new claim would create one, else None.

        Walks the depends_on graph forward from each declared dep (BFS).
        When we find a dep that points back to new_task_key, we've closed
        the cycle and can return the path:

            [new_task_key, declared_dep, ..., closing_node, new_task_key]

        BFS batches each frontier level into one query, so the cost is
        O(levels) queries bounded by the graph's D (3-5 in practice).
        """
        if not declared_deps:
            return None

        # Degenerate self-loop: new_task_key is in its own declared deps
        if new_task_key in declared_deps:
            return [new_task_key, new_task_key]

        # parent[t] = the node that discovered t during BFS; None = root (declared dep)
        parent: dict[str, str | None] = {d: None for d in declared_deps}
        frontier: set[str] = set(declared_deps)
        visited: set[str] = set()

        while frontier:
            placeholders = ",".join("?" * len(frontier))
            rows = self.conn.execute(
                f"SELECT task_key, depends_on FROM posts "
                f"WHERE hub_id = ? AND task_key IN ({placeholders}) "
                f"AND depends_on IS NOT NULL AND {_AUTHORITATIVE_DEP_SQL}",
                (hub_id, *frontier),
            ).fetchall()

            visited |= frontier
            next_frontier: set[str] = set()
            for r in rows:
                src = r["task_key"]
                try:
                    deps = json.loads(r["depends_on"])
                except Exception:
                    deps = []
                for d in deps:
                    if d == new_task_key:
                        # Cycle: src transitively depends on new_task_key,
                        # and now src also depends directly on new_task_key.
                        # Path: new_task_key → declared_dep → ... → src → new_task_key
                        return self._reconstruct_cycle_path(new_task_key, parent, src)
                    if d not in visited and d not in next_frontier:
                        parent[d] = src
                        next_frontier.add(d)
            frontier = next_frontier

        return None

    @staticmethod
    def _reconstruct_cycle_path(new_task_key: str,
                                parent: dict[str, str | None],
                                closing_node: str) -> list[str]:
        """Build the cycle path from a parent-map walk.

        closing_node is the node whose depends_on points back to
        new_task_key — i.e. the last node in the cycle before the loop
        closes. We walk backward from there through parent pointers
        until we hit a root (None), then reverse to get forward order.
        """
        chain: list[str] = [closing_node]
        cur: str | None = parent.get(closing_node)
        guard = 0
        while cur is not None and guard < 64:
            chain.append(cur)
            cur = parent.get(cur)
            guard += 1
        chain.reverse()
        # chain is now: declared_dep → ... → closing_node
        # The full cycle is: new → chain → new
        return [new_task_key, *chain, new_task_key]

    async def report(self, hub_id: str, member: Member, channel: str,
                     task_key: str, status: str, content: str,
                     parent_id: str | None = None,
                     affected_files: list[str] | None = None,
                     metadata: dict | None = None) -> Post:
        from .types import (
            extract_mentions,
            validate_metadata,
            validate_post_content,
            validate_post_kind,
        )
        validate_post_content(content)
        if status not in ("done", "failed", "blocked"):
            raise ValueError(f"Invalid report status {status!r}")
        kind = "result" if status == "done" else "failed" if status == "failed" else status
        validate_post_kind(kind)

        # Merge affected_files into metadata for downstream consumption
        report_meta = dict(metadata or {})
        if affected_files:
            # Sanitize: keep only string entries, cap to 100 files
            clean = [str(f) for f in affected_files if f][:100]
            if clean:
                report_meta["affected_files"] = clean
        final_meta = report_meta or None
        validate_metadata(final_meta)

        post_id = _uid()
        mention_names = extract_mentions(content)
        mention_ids = self.resolve_mentions(hub_id, mention_names) if mention_names else []
        metadata_json = json.dumps(final_meta) if final_meta is not None else None
        mentions_json = json.dumps(mention_ids) if mention_ids else None

        conn = self.conn
        with self._write(conn, immediate=True):
            # Stamp under the write lock, so timestamps follow commit order.
            now = _utcnow()
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
            # Auto-expire any stale open claim on this task_key atomically.
            conn.execute(
                "UPDATE posts SET status = 'stale' "
                "WHERE hub_id = ? AND task_key = ? AND kind = 'claim' AND status = 'open' "
                "AND COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at) < ?",
                (hub_id, task_key, cutoff),
            )

            # Accept a pending assignment reservation for this member atomically.
            pending = conn.execute(
                "SELECT post_id, depends_on FROM posts WHERE hub_id = ? AND task_key = ? "
                "AND kind = 'claim' AND status = 'open' "
                "AND json_extract(metadata, '$.pending_assignee') = ?",
                (hub_id, task_key, member.member_id),
            ).fetchone()
            if pending:
                pending_deps = [d for d in json.loads(pending["depends_on"] or "[]") if isinstance(d, str)]
                if pending_deps:
                    cycle_path = self._find_cycle(hub_id, task_key, pending_deps)
                    if cycle_path:
                        raise PermissionError(f"Dependency cycle detected: {' → '.join(cycle_path)}")
                    done_set = done_task_keys(conn, hub_id, pending_deps)
                    blocked = [d for d in pending_deps if d not in done_set]
                    if blocked:
                        explained = self._explain_blocked_deps(hub_id, blocked)
                        raise PermissionError(f"Blocked by unmet dependencies: {explained}")
                conn.execute(
                    "UPDATE posts SET member_id = ?, member_name = ?, member_type = ?, "
                    "metadata = json_remove(json_set(metadata, '$.heartbeat_at', ?), '$.pending_assignee') "
                    "WHERE post_id = ? AND status = 'open' "
                    "AND json_extract(metadata, '$.pending_assignee') = ?",
                    (member.member_id, member.member_name, member.member_type, now,
                     pending["post_id"], member.member_id),
                )

            # Verify no other member holds an active open claim on this task_key.
            open_row = conn.execute(
                "SELECT member_id, member_name FROM posts "
                "WHERE hub_id = ? AND task_key = ? AND kind = 'claim' AND status = 'open' "
                "AND COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at) >= ? "
                "ORDER BY created_at DESC LIMIT 1",
                (hub_id, task_key, cutoff),
            ).fetchone()
            if open_row and open_row["member_id"] != member.member_id:
                raise PermissionError(
                    f"Task {task_key} is claimed by {open_row['member_name']}"
                )

            claim = conn.execute(
                "SELECT member_id, status, created_at, "
                "COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at) AS last_touch "
                "FROM posts WHERE hub_id = ? AND task_key = ? AND kind = 'claim' "
                "AND status IN ('open', 'done', 'failed', 'blocked', 'stale') "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (hub_id, task_key),
            ).fetchone()
            if not claim or claim["member_id"] != member.member_id:
                raise PermissionError(f"Claim task {task_key} before reporting it")
            if claim["status"] != "open" and claim["last_touch"] < cutoff:
                recent_result = conn.execute(
                    "SELECT 1 FROM posts WHERE hub_id = ? AND task_key = ? AND member_id = ? "
                    "AND status IN ('done', 'failed', 'blocked') AND created_at >= ? LIMIT 1",
                    (hub_id, task_key, member.member_id, max(cutoff, claim["created_at"])),
                ).fetchone()
                if not recent_result:
                    raise PermissionError(f"Reclaim task {task_key} before reporting it")

            conn.execute(
                "INSERT INTO posts (post_id, hub_id, channel, member_id, member_name, member_type, "
                "content, kind, task_key, status, priority, metadata, mentions, created_at, assignee_id, depends_on) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, NULL, NULL)",
                (post_id, hub_id, channel, member.member_id, member.member_name, member.member_type,
                 content, kind, task_key, status, metadata_json, mentions_json, now),
            )
            conn.execute(
                "UPDATE posts SET status = ? WHERE hub_id = ? AND task_key = ? AND kind = 'claim' AND status = 'open' AND member_id = ?",
                (status, hub_id, task_key, member.member_id),
            )
            conn.execute(
                "UPDATE members SET last_active = ? WHERE hub_id = ? AND member_id = ?",
                (now, hub_id, member.member_id),
            )

            if parent_id:
                parent = conn.execute(
                    "SELECT 1 FROM posts WHERE hub_id = ? AND post_id = ?",
                    (hub_id, parent_id),
                ).fetchone()
                if not parent:
                    raise KeyError(f"Post {parent_id} not found in hub {hub_id}")
                conn.execute(
                    "INSERT INTO replies (reply_id, post_id, hub_id, member_id, member_name, member_type, content, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (_uid(), parent_id, hub_id, member.member_id, member.member_name, member.member_type, content, now),
                )

        return Post(
            post_id=post_id, content=content, kind=kind, channel=channel,
            member_id=member.member_id, member_name=member.member_name,
            member_type=member.member_type, task_key=task_key, status=status,
            metadata=final_meta, mentions=mention_ids or None, created_at=now,
            display_id=_post_display_id(kind, post_id),
        )

    async def touch_claim(self, hub_id: str, member_id: str, task_key: str) -> bool:
        """Refresh a claim's heartbeat to prevent stale expiry."""
        now = _utcnow()
        conn = self.conn
        with self._write(conn):
            cur = conn.execute(
                "UPDATE posts SET metadata = json_set(COALESCE(metadata, '{}'), '$.heartbeat_at', ?) "
                "WHERE hub_id = ? AND task_key = ? AND kind = 'claim' AND status = 'open' AND member_id = ?",
                (now, hub_id, task_key, member_id),
            )
        return cur.rowcount > 0

    async def force_expire_claims(
        self,
        hub_id: str,
        stale_minutes: int = 30,
        *,
        channel: str | None = None,
        task_key: str | None = None,
        limit: int = EXPIRE_CLAIM_BATCH_LIMIT,
    ) -> list[str]:
        """Expire all claims older than stale_minutes with no heartbeat. Returns expired task_keys."""
        stale_minutes = max(1, min(int(stale_minutes), MAX_WINDOW_MINUTES))
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)).isoformat()
        batch_limit = max(1, min(int(limit), EXPIRE_CLAIM_BATCH_LIMIT))
        query = (
            "SELECT post_id, task_key FROM posts "
            "WHERE hub_id = ? AND kind = 'claim' AND status = 'open' "
            "AND COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at) < ?"
        )
        params: list = [hub_id, cutoff]
        if channel:
            query += " AND channel = ?"
            params.append(channel)
        if task_key:
            query += " AND task_key = ?"
            params.append(task_key)
        query += (
            " ORDER BY COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at) ASC, "
            "created_at ASC LIMIT ?"
        )
        params.append(batch_limit)
        conn = self.conn
        with self._write(conn):
            rows = conn.execute(query, params).fetchall()
            expired_keys = [r["task_key"] for r in rows]
            if rows:
                post_ids = [r["post_id"] for r in rows]
                placeholders = ",".join("?" for _ in post_ids)
                conn.execute(
                    f"UPDATE posts SET status = 'stale' WHERE post_id IN ({placeholders})",
                    post_ids,
                )
        return expired_keys

    async def get_ready_tasks(self, hub_id: str, member_id: str) -> list[Post]:
        """Return tasks assigned to a member where every direct dep is done.

        Two-query implementation: one query fetches this member's candidate
        assignments, then one query checks only the dependency keys those
        candidates mention. Readiness is then a pure Python set membership
        check per candidate — no per-candidate round trip, no recursive
        self-reference, no full-hub done-task scan.

        A task is "ready" iff:
          - It's assigned to this member (assignee_id = member_id)
          - It's kind='assign'
          - No newer assignment or report has closed it (see _LIVE_ASSIGN_SQL)
          - Every task_key in its depends_on array is directly done

        Transitive readiness across a dep chain resolves naturally via
        the workflow: an agent calls claim_next, ships, reports done,
        calls claim_next again. The recursive SQL version was attempted
        (see atris/research/papers/ouro-looped-lm.md, Ouro tick 6) but
        SQLite forbids recursive CTE self-reference inside subqueries,
        making the json_each-based formulation impossible without an
        auxiliary fixpoint. The two-query approach is the same order of
        complexity (O(candidates + deps)) without the round-trip explosion
        the previous N+1 implementation had.
        """
        # Query 1: my candidate assignments
        rows = self.conn.execute(
            "SELECT * FROM posts a WHERE a.hub_id = ? AND a.assignee_id = ? "
            f"AND a.task_key IS NOT NULL AND {_LIVE_ASSIGN_SQL}",
            (hub_id, member_id),
        ).fetchall()

        deps_to_check: set[str] = set()
        parsed_deps_by_post: dict[str, list[str]] = {}
        for row in rows:
            depends_on_raw = row["depends_on"]
            if not depends_on_raw:
                parsed_deps_by_post[row["post_id"]] = []
                continue
            try:
                deps = [d for d in json.loads(depends_on_raw) if isinstance(d, str)]
            except Exception:
                deps = []
            parsed_deps_by_post[row["post_id"]] = deps
            deps_to_check.update(deps)

        done_set: set[str] = set()
        if deps_to_check:
            done_set = done_task_keys(self.conn, hub_id, deps_to_check)

        ready: list[Post] = []
        for row in rows:
            deps = parsed_deps_by_post.get(row["post_id"], [])
            if not deps:
                ready.append(self._row_to_post(row))
                continue
            # Set-membership check — O(deps) per candidate, no extra queries
            if all(d in done_set for d in deps):
                ready.append(self._row_to_post(row))
        # Higher priority first, then oldest first (FIFO within same priority)
        ready.sort(key=lambda p: (-p.priority, p.created_at))
        return ready

    def bundle_upstream_handoffs(self, hub_id: str, task_key: str,
                                 depends_on: list[str] | None) -> list[dict]:
        """Direct-deps only (1 hop). For each done predecessor of task_key,
        return {from, by, by_id, at, handoff} drawn from the most recent
        result post for that dep. Posts without a handoff still yield a
        record with handoff={} so consumers can see who shipped what.

        Bounded by `len(depends_on)` — no fan-out. Returns [] if depends_on
        is empty/None.
        """
        if not depends_on:
            return []
        unique_deps = list(dict.fromkeys(depends_on))
        placeholders = ",".join("?" * len(unique_deps))
        latest_by_dep: dict[str, dict] = {}
        rows = self.conn.execute(
            f"SELECT task_key, member_id, member_name, created_at, metadata "
            f"FROM posts WHERE hub_id = ? AND task_key IN ({placeholders}) "
            f"AND status = 'done' ORDER BY task_key, created_at DESC",
            (hub_id, *unique_deps),
        ).fetchall()
        for row in rows:
            latest_by_dep.setdefault(row["task_key"], row)

        bundled: list[dict] = []
        for dep_key in unique_deps:
            row = latest_by_dep.get(dep_key)
            if not row:
                continue
            meta_raw = row["metadata"]
            handoff = {}
            if meta_raw:
                try:
                    meta = json.loads(meta_raw)
                    if isinstance(meta, dict) and isinstance(meta.get("handoff"), dict):
                        handoff = meta["handoff"]
                except Exception:
                    pass
            bundled.append({
                "from": row["task_key"],
                "by": row["member_name"],
                "by_id": row["member_id"],
                "at": row["created_at"],
                "handoff": handoff,
            })
        return bundled

    def _lookup_deps_for_task(self, hub_id: str, task_key: str) -> list[str]:
        """Find depends_on for a task_key from authoritative claim/assign posts."""
        row = self.conn.execute(
            f"SELECT depends_on FROM posts WHERE hub_id = ? AND task_key = ? "
            f"AND depends_on IS NOT NULL AND {_AUTHORITATIVE_DEP_SQL} "
            f"ORDER BY created_at DESC LIMIT 1",
            (hub_id, task_key),
        ).fetchone()
        if not row or not row["depends_on"]:
            return []
        try:
            parsed = json.loads(row["depends_on"])
            return [d for d in parsed if isinstance(d, str)]
        except Exception:
            return []

    def _lookup_deps_for_tasks(self, hub_id: str, task_keys: list[str]) -> dict[str, list[str]]:
        """Batch form of _lookup_deps_for_task for BFS trail expansion."""
        if not task_keys:
            return {}
        placeholders = ",".join("?" * len(task_keys))
        rows = self.conn.execute(
            f"SELECT task_key, depends_on FROM posts "
            f"WHERE hub_id = ? AND task_key IN ({placeholders}) "
            f"AND depends_on IS NOT NULL AND {_AUTHORITATIVE_DEP_SQL} "
            f"ORDER BY task_key, created_at DESC",
            (hub_id, *task_keys),
        ).fetchall()
        deps_by_key: dict[str, list[str]] = {}
        for row in rows:
            task_key = row["task_key"]
            if task_key in deps_by_key:
                continue
            try:
                parsed = json.loads(row["depends_on"])
                deps_by_key[task_key] = [d for d in parsed if isinstance(d, str)]
            except Exception:
                deps_by_key[task_key] = []
        return deps_by_key

    def _latest_done_rows_for_tasks(self, hub_id: str, task_keys: list[str]) -> dict[str, dict]:
        """Return newest done result row per task_key in one query."""
        if not task_keys:
            return {}
        placeholders = ",".join("?" * len(task_keys))
        rows = self.conn.execute(
            f"SELECT task_key, member_id, member_name, created_at, metadata "
            f"FROM posts WHERE hub_id = ? AND task_key IN ({placeholders}) "
            f"AND status = 'done' ORDER BY task_key, created_at DESC",
            (hub_id, *task_keys),
        ).fetchall()
        latest: dict[str, dict] = {}
        for row in rows:
            latest.setdefault(row["task_key"], row)
        return latest

    def walk_handoff_trail(self, hub_id: str, task_key: str,
                           depth: int = 3, max_nodes: int = 100) -> list[dict]:
        """Walk depends_on backward from task_key up to `depth` hops.

        BFS across distinct task_keys. Each visited (done) task_key yields
        one trail node: {from, by, by_id, at, hop, handoff}. Hop=1 means
        direct dep, hop=2 means grand-dep, etc. The seed task itself is
        NOT included.

        Bounded by `max_nodes` to keep payloads predictable. A 5-deep
        fan-of-3 DAG hits 3^5 = 243 — cap defends against that.
        """
        if depth < 1:
            return []
        visited: set[str] = set()
        trail: list[dict] = []
        # Seed frontier with the seed task's direct deps
        frontier: list[str] = self._lookup_deps_for_task(hub_id, task_key)
        hop = 1

        while frontier and hop <= depth and len(trail) < max_nodes:
            level_keys = []
            for current_key in frontier:
                if current_key not in visited:
                    visited.add(current_key)
                    level_keys.append(current_key)
            done_rows = self._latest_done_rows_for_tasks(hub_id, level_keys)
            deps_by_key = self._lookup_deps_for_tasks(hub_id, level_keys) if hop < depth else {}
            next_frontier: list[str] = []
            for current_key in level_keys:
                done_row = done_rows.get(current_key)
                if not done_row:
                    continue
                handoff = {}
                meta_raw = done_row["metadata"]
                if meta_raw:
                    try:
                        meta = json.loads(meta_raw)
                        if isinstance(meta, dict) and isinstance(meta.get("handoff"), dict):
                            handoff = meta["handoff"]
                    except Exception:
                        pass
                trail.append({
                    "from": done_row["task_key"],
                    "by": done_row["member_name"],
                    "by_id": done_row["member_id"],
                    "at": done_row["created_at"],
                    "hop": hop,
                    "handoff": handoff,
                })
                if len(trail) >= max_nodes:
                    break
                for d in deps_by_key.get(current_key, []):
                    if d not in visited:
                        next_frontier.append(d)
            frontier = next_frontier
            hop += 1
        return trail

    async def get_my_open_tasks(self, hub_id: str, member_id: str) -> list[Post]:
        """Return open work assigned to a member.

        Includes:
        - Their own open claims (assignee_id = member_id, kind = claim, status = open)
        - Live assignments addressed to them (see _LIVE_ASSIGN_SQL)

        Replaces the "grep channels for your name" antipattern. This is the
        single source of truth for "what's mine?".
        """
        rows = self.conn.execute(
            "SELECT * FROM posts a WHERE a.hub_id = ? AND a.assignee_id = ? "
            f"AND ((a.kind = 'claim' AND a.status = 'open') OR {_LIVE_ASSIGN_SQL}) "
            "ORDER BY a.created_at DESC",
            (hub_id, member_id),
        ).fetchall()
        return [self._row_to_post(r) for r in rows]

    async def get_open_claims(self, hub_id: str, channel: str | None = None,
                              task_key: str | None = None) -> list[Post]:
        # Auto-expire stale claims (30 min without heartbeat)
        stale_minutes = 30
        await self.force_expire_claims(
            hub_id,
            stale_minutes=stale_minutes,
            channel=channel,
            task_key=task_key,
        )
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)).isoformat()

        query = (
            "SELECT * FROM posts WHERE hub_id = ? AND kind = 'claim' AND status = 'open' "
            "AND COALESCE(json_extract(metadata, '$.heartbeat_at'), created_at) >= ?"
        )
        params: list = [hub_id, cutoff]
        if channel:
            query += " AND channel = ?"
            params.append(channel)
        if task_key:
            query += " AND task_key = ?"
            params.append(task_key)
        query += " ORDER BY created_at DESC"

        rows = self.conn.execute(query, params).fetchall()
        return [self._row_to_post(r) for r in rows]

    async def get_replies(self, hub_id: str, post_id: str) -> list[Reply]:
        rows = self.conn.execute(
            "SELECT * FROM replies WHERE hub_id = ? AND post_id = ? ORDER BY created_at ASC",
            (hub_id, post_id),
        ).fetchall()
        return [
            Reply(
                reply_id=r["reply_id"], post_id=r["post_id"], content=r["content"],
                member_id=r["member_id"], member_name=r["member_name"],
                member_type=r["member_type"], created_at=r["created_at"],
            )
            for r in rows
        ]

    async def summarize_for_member(self, hub_id: str, member_id: str, limit: int = 10) -> str:
        board_rows = self.conn.execute(
            "SELECT * FROM posts WHERE hub_id = ? "
            "AND NOT (kind = 'claim' AND status = 'open') "
            "ORDER BY created_at DESC LIMIT ?",
            (hub_id, limit),
        ).fetchall()
        claim_rows = self.conn.execute(
            "SELECT * FROM posts WHERE hub_id = ? AND kind = 'claim' AND status = 'open' "
            "ORDER BY created_at DESC LIMIT ?",
            (hub_id, limit),
        ).fetchall()

        lines = []
        for r in board_rows:
            kind = r["kind"]
            name = r["member_name"]
            ch = r["channel"]
            content = r["content"][:150].replace("\n", " ")

            kind_tag = kind.upper() if kind in ("claim", "result", "failed", "escalation") else ""
            lines.append(f"  #{ch} {name}: {kind_tag + ' ' if kind_tag else ''}{content}")

        open_claims = [
            f"  - {r['member_name']}: {r['content'][:150].replace(chr(10), ' ')}"
            for r in claim_rows
        ]

        if not lines and not open_claims:
            return ""

        parts = ["\nFLEET BOARD (Swarlo):"]
        parts.extend(lines)
        if open_claims:
            parts.append("\nOPEN CLAIMS (do not duplicate):")
            parts.extend(open_claims)

        return "\n".join(parts)

    # ── DAG ─────────────────────────────────────────────────

    def index_commit(self, hub_id: str, hash: str, parent_hash: str,
                     member_id: str, member_name: str, message: str) -> None:
        """Index a commit in the metadata store."""
        conn = self.conn
        with self._write(conn):
            conn.execute(
                "INSERT OR IGNORE INTO commits (hash, parent_hash, hub_id, member_id, member_name, message, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (hash, parent_hash or None, hub_id, member_id, member_name, message, _utcnow()),
            )

    def get_commit(self, hub_id: str, hash: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM commits WHERE hash = ? AND hub_id = ?", (hash, hub_id)
        ).fetchone()
        if not row:
            return None
        return dict(row)

    def list_commits(self, hub_id: str, member_id: str | None = None, limit: int = 50) -> list[dict]:
        if member_id:
            rows = self.conn.execute(
                "SELECT * FROM commits WHERE hub_id = ? AND member_id = ? ORDER BY created_at DESC LIMIT ?",
                (hub_id, member_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM commits WHERE hub_id = ? ORDER BY created_at DESC LIMIT ?",
                (hub_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_children(self, hub_id: str, hash: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM commits WHERE hub_id = ? AND parent_hash = ? ORDER BY created_at DESC",
            (hub_id, hash),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_leaves(self, hub_id: str) -> list[dict]:
        rows = self.conn.execute("""
            SELECT c.* FROM commits c
            LEFT JOIN commits child ON child.parent_hash = c.hash AND child.hub_id = c.hub_id
            WHERE c.hub_id = ? AND child.hash IS NULL
            ORDER BY c.created_at DESC
        """, (hub_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_lineage(self, hub_id: str, hash: str) -> list[dict]:
        lineage = []
        current = hash
        visited: set[str] = set()
        while current and current not in visited:
            visited.add(current)
            row = self.conn.execute(
                "SELECT * FROM commits WHERE hash = ? AND hub_id = ?", (current, hub_id)
            ).fetchone()
            if not row:
                break
            lineage.append(dict(row))
            current = row["parent_hash"]
        return lineage

    # ── Helpers ─────────────────────────────────────────────

    def _row_to_post(self, row: sqlite3.Row) -> Post:
        keys = row.keys()
        metadata_raw = row["metadata"] if "metadata" in keys else None
        mentions_raw = row["mentions"] if "mentions" in keys else None
        depends_on_raw = row["depends_on"] if "depends_on" in keys else None
        depends_on: list[str] | None = None
        if depends_on_raw:
            try:
                parsed = json.loads(depends_on_raw)
                if isinstance(parsed, list):
                    depends_on = [d for d in parsed if isinstance(d, str)] or None
            except Exception:
                depends_on = None
        return Post(
            post_id=row["post_id"],
            content=row["content"],
            kind=row["kind"],
            channel=row["channel"],
            member_id=row["member_id"],
            member_name=row["member_name"],
            member_type=row["member_type"],
            task_key=row["task_key"],
            status=row["status"],
            priority=row["priority"] if "priority" in keys else 0,
            metadata=json.loads(metadata_raw) if metadata_raw else None,
            mentions=json.loads(mentions_raw) if mentions_raw else None,
            depends_on=depends_on,
            created_at=row["created_at"],
            display_id=_post_display_id(row["kind"], row["post_id"]),
            repeat_count=(row["repeat_count"] or 1) if "repeat_count" in keys else 1,
        )
