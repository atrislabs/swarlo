"""Pruning for a swarlo hub: old posts, home-dir files, and the daily schedule.

Move old board posts out of a live swarlo database into monthly archives.

archive_posts(db_path, archive_dir, hub, days=30)
    Every post in ``hub`` created more than ``days`` ago, except open claims
    and assignments nobody has finished, is copied together with all of its replies into
    ``archive_dir/<hub>-<YYYY-MM>.db``, where YYYY-MM is the post's own
    creation month. Archive tables are created from the live database's own
    CREATE statements, so the schema matches exactly. Once the copy is
    committed, the archive is re-counted; only if every selected post is
    there are the posts and their replies deleted from the live database.
    Finished tasks are noted in ``archived_done``, so work that depends on
    them can still start.

    Copies use INSERT OR IGNORE, so a run interrupted between copy and delete
    is safe to repeat. Returns ``{archive_path: posts_archived}``.

drop_idle_members(db_path, hub, days=30)
    Deletes every non-human member of ``hub`` whose ``last_seen`` is not NULL
    and older than ``days``, mirroring ``prune_members`` so human operators and
    never-seen members are never dropped. Returns the ids removed.

vacuum(db_path)
    Checkpoints the WAL into the database (TRUNCATE), rebuilds the file with
    VACUUM, and checkpoints again so the rebuilt pages do not linger in the
    WAL. Row contents are unchanged. Returns the number of pages freed.

Disk hygiene for a swarlo home directory (normally ``~/.swarlo``).

rotate_logs(home, max_mb=10)
    Every ``*.log`` directly in ``home`` that is bigger than ``max_mb`` is
    copied to ``<name>.log.1`` (keeping only its newest ``max_mb`` bytes, and
    replacing any older ``.1``) and then truncated in place. Truncating rather
    than renaming keeps the inode, so daemons that hold the log open in append
    mode keep writing to the live file.

keep_backups(home, keep=3)
    Deletes all but the ``keep`` newest ``atris.db.backup*`` files directly in
    ``home``, newest by mtime (backup suffixes mix epoch and date stamps, so
    names do not sort). ``atris.db`` itself never matches the pattern.
    ``-wal``/``-shm``/``-journal`` sidecars are not counted as backups: they
    are deleted with their backup, and also beside a kept backup when its
    ``-wal`` is empty (they hold no data then). A kept backup with a non-empty
    ``-wal`` keeps its sidecars.

rotate_logs and keep_backups return the paths they acted on.

backup(db_path)
    Copies the live database beside itself as ``atris.db.backup-<UTC stamp>``
    with sqlite's backup API (consistent while the hub writes). Returns the path.

prune_hub(home, hub="atris")
    One full prune of ``home/atris.db`` and ``home``: backup, archive_posts
    (into ``home/archive``), trim_scores, drop_idle_members, rotate_logs,
    keep_backups, vacuum, in that order, so every run leaves the 3 newest
    daily copies from before it changed anything. Returns a dict of counts, ready to
    hand to record_run or start_schedule.

Run log and daily schedule for the swarlo pruner.

record_run(home, trigger, ok, mb_before=None, **counts)
    Appends one JSON line to ``home/prune.jsonl``::

        {"at": ISO UTC, "trigger": ..., "ok": ..., **counts,
         "mb_before": x, "mb_after": y}

    ``mb_after`` is the size of ``home`` measured now; ``mb_before`` defaults
    to the same value when the caller did not measure it. Returns the record.

start_schedule(run_fn, home, interval_hours=24)
    Starts an asyncio task that calls ``run_fn()`` every ``interval_hours`` and
    records each call with trigger ``"schedule"``. ``run_fn`` may be sync or
    async and may return a dict of counts to include in the record. A run that
    raises is recorded with ``ok: false`` and the error, and the loop keeps
    going. The first wait picks up from the last scheduled run in
    ``prune.jsonl``, so restarting the hub does not prune again early.
    Returns the task; cancel it to stop.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .sqlite_backend import _LIVE_ASSIGN_SQL, SQLiteBackend, create_private, done_task_keys

logger = logging.getLogger("swarlo.gc")

_TABLES = ("posts", "replies")
_MONTH_RE = re.compile(r"\d{4}-\d{2}")


def _sanitize_archive_hub(hub: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(hub or "")).strip("_")
    return safe or "hub"


def _columns(conn: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA {schema}.table_info({table})")]


def _ensure_archive_schema(conn: sqlite3.Connection) -> None:
    """Create posts/replies (and their indexes) in ``arc`` from main's DDL.

    sqlite_master stores CREATE text with IF NOT EXISTS stripped, so a
    prefix rewrite is enough to retarget it at the attached archive.
    """
    rows = conn.execute(
        "SELECT type, tbl_name, sql FROM main.sqlite_master "
        "WHERE tbl_name IN (?, ?) AND sql IS NOT NULL "
        "ORDER BY type = 'index'",
        _TABLES,
    ).fetchall()
    for kind, table, sql in rows:
        if kind == "table":
            if not _columns(conn, "arc", table):
                conn.execute(re.sub(r"^CREATE TABLE ", "CREATE TABLE arc.", sql))
            # An archive written before a live migration lacks the new columns.
            have = set(_columns(conn, "arc", table))
            for row in conn.execute(f"PRAGMA main.table_info({table})"):
                if row[1] not in have:
                    conn.execute(f"ALTER TABLE arc.{table} ADD COLUMN {row[1]} {row[2]}")
        else:
            conn.execute(re.sub(r"^CREATE (UNIQUE )?INDEX ",
                                r"CREATE \1INDEX IF NOT EXISTS arc.", sql))


def _recall_done(conn: sqlite3.Connection, hub: str, archive_dir: Path) -> None:
    """Fill ``archived_done`` once from archives written before it existed."""
    if conn.execute("SELECT 1 FROM main.archived_done WHERE hub_id = ? LIMIT 1", (hub,)).fetchone():
        return
    events: list[tuple[str, str, str]] = []
    for path in archive_dir.glob(f"{_sanitize_archive_hub(hub)}-????-??.db"):
        arc = None
        try:
            arc = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            have = {r[1] for r in arc.execute("PRAGMA table_info(posts)")}
            assigned = "kind = 'assign' AND assignee_id IS NOT NULL" if "assignee_id" in have else "0"
            events += arc.execute(
                f"SELECT created_at, task_key, CASE WHEN {assigned} THEN 'assigned' ELSE status END "
                f"FROM posts WHERE hub_id = ? AND task_key IS NOT NULL AND (({assigned}) "
                "OR (kind != 'claim' AND status IN ('done', 'failed', 'blocked'))) ORDER BY created_at, rowid",
                (hub,),
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            # One damaged archive must not stop the prune.
            logger.warning("Could not read finished tasks from %s: %s", path, exc)
        finally:
            if arc is not None:
                arc.close()
    latest = {key: (at, state) for at, key, state in sorted(events, key=lambda e: e[0])}
    # One transaction: a half-filled table would look finished to the next run.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            "INSERT OR IGNORE INTO main.archived_done (hub_id, task_key, done_at) VALUES (?, ?, ?)",
            [(hub, key, at) for key, (at, state) in latest.items() if state == "done"],
        )


def _remember_done(conn: sqlite3.Connection, hub: str) -> None:
    """Record which tasks in temp.gc_ids are finished, before their posts go."""
    latest = dict(conn.execute(
        "SELECT task_key, MAX(created_at) FROM main.posts "
        "WHERE post_id IN (SELECT post_id FROM temp.gc_ids) AND task_key IS NOT NULL GROUP BY task_key"
    ).fetchall())
    keys = list(latest)
    for i in range(0, len(keys), 500):
        batch = keys[i:i + 500]
        done = done_task_keys(conn, hub, batch)
        for key in batch:
            if key in done:
                conn.execute(
                    "INSERT INTO main.archived_done (hub_id, task_key, done_at) VALUES (?, ?, ?) "
                    "ON CONFLICT (hub_id, task_key) DO UPDATE SET done_at = MAX(done_at, excluded.done_at)",
                    (hub, key, latest[key]),
                )
            else:
                conn.execute("DELETE FROM main.archived_done WHERE hub_id = ? AND task_key = ?", (hub, key))


def archive_posts(db_path, archive_dir, hub: str, days: int = 30) -> dict[Path, int]:
    archive_dir = Path(archive_dir)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    # The first prune after an upgrade can run before the server opens the database.
    upgrade = SQLiteBackend(str(db_path))
    try:
        upgrade.conn
    finally:
        upgrade.close()
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        _recall_done(conn, hub, archive_dir)
        rows = conn.execute(
            "SELECT post_id, substr(created_at, 1, 7) FROM posts a "
            "WHERE hub_id = ? AND created_at < ? "
            "AND NOT (kind = 'claim' AND status = 'open') "
            f"AND NOT (a.assignee_id IS NOT NULL AND {_LIVE_ASSIGN_SQL})",
            (hub, cutoff),
        ).fetchall()
        by_month: dict[str, list[str]] = {}
        for post_id, month in rows:
            by_month.setdefault(month, []).append(post_id)

        archived: dict[Path, int] = {}
        safe_hub = _sanitize_archive_hub(hub)
        for month, ids in sorted(by_month.items()):
            if not isinstance(month, str) or not _MONTH_RE.fullmatch(month):
                raise ValueError(f"Invalid archive month: {month!r}")
            archive_dir.mkdir(parents=True, exist_ok=True)
            path = archive_dir / f"{safe_hub}-{month}.db"
            # Guard against path traversal or symlink escape before ATTACH DATABASE.
            path.resolve().relative_to(archive_dir.resolve())
            create_private(path)
            conn.execute("ATTACH DATABASE ? AS arc", (str(path),))
            try:
                conn.execute("DROP TABLE IF EXISTS temp.gc_ids")
                conn.execute("CREATE TEMP TABLE gc_ids (post_id TEXT PRIMARY KEY)")
                conn.executemany("INSERT INTO temp.gc_ids VALUES (?)", [(i,) for i in ids])

                conn.execute("BEGIN")
                _ensure_archive_schema(conn)
                for table in _TABLES:
                    cols = ", ".join(_columns(conn, "main", table))
                    conn.execute(
                        f"INSERT OR IGNORE INTO arc.{table} ({cols}) "
                        f"SELECT {cols} FROM main.{table} "
                        f"WHERE post_id IN (SELECT post_id FROM temp.gc_ids)"
                    )
                conn.execute("COMMIT")

                (copied,) = conn.execute(
                    "SELECT COUNT(*) FROM arc.posts "
                    "WHERE post_id IN (SELECT post_id FROM temp.gc_ids)"
                ).fetchone()
                if copied != len(ids):
                    raise RuntimeError(
                        f"{path}: archived {copied} of {len(ids)} posts; live db left untouched"
                    )

                conn.execute("BEGIN IMMEDIATE")
                _remember_done(conn, hub)
                for table in ("replies", "posts"):
                    conn.execute(
                        f"DELETE FROM main.{table} "
                        f"WHERE post_id IN (SELECT post_id FROM temp.gc_ids)"
                    )
                conn.execute("COMMIT")
                archived[path] = copied
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.execute("DROP TABLE IF EXISTS temp.gc_ids")
                conn.execute("DETACH DATABASE arc")
        return archived
    finally:
        conn.close()


def trim_scores(db_path, hub: str, days: int = 7) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        with conn:
            cur = conn.execute(
                "DELETE FROM scores WHERE hub_id = ? AND computed_at < ?", (hub, cutoff)
            )
        return cur.rowcount
    finally:
        conn.close()


def drop_idle_members(db_path, hub: str, days: int = 30) -> list[str]:
    days = max(1, int(days))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    where = "hub_id = ? AND last_seen IS NOT NULL AND last_seen < ? AND member_type != 'human'"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        with conn:
            ids = [r[0] for r in conn.execute(f"SELECT member_id FROM members WHERE {where}", (hub, cutoff))]
            conn.execute(f"DELETE FROM members WHERE {where}", (hub, cutoff))
        return ids
    finally:
        conn.close()


def vacuum(db_path) -> int:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (before,) = conn.execute("PRAGMA page_count").fetchone()
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (after,) = conn.execute("PRAGMA page_count").fetchone()
        return before - after
    finally:
        conn.close()


_CHUNK = 1 << 20


def rotate_logs(home, max_mb: float = 10) -> list[Path]:
    home = Path(home)
    cap = int(max_mb * 1024 * 1024)
    rotated = []
    for log in sorted(home.glob("*.log")):
        if not log.is_file() or log.is_symlink() or log.stat().st_size <= cap:
            continue
        backup = log.with_name(log.name + ".1")
        tmp = log.with_name(log.name + ".1.tmp")
        with open(log, "r+b") as src:
            size = os.fstat(src.fileno()).st_size
            src.seek(max(0, size - cap))
            with open(tmp, "wb") as dst:
                while chunk := src.read(_CHUNK):
                    dst.write(chunk)
            src.truncate(0)
        os.replace(tmp, backup)
        rotated.append(log)
    return rotated


SIDECARS = ("-wal", "-shm", "-journal")


def keep_backups(home, keep: int = 3) -> list[Path]:
    home = Path(home)
    files = [p for p in home.glob("atris.db.backup*") if p.is_file() and not p.is_symlink()]
    backups = [p for p in files if not p.name.endswith(SIDECARS)]
    backups.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    removed = []
    for i, db in enumerate(backups):
        sidecars = [db.with_name(db.name + s) for s in SIDECARS]
        sidecars = [p for p in sidecars if p in files]
        if i >= max(0, keep):
            doomed = [db, *sidecars]
        else:
            wal = db.with_name(db.name + "-wal")
            if wal.exists() and wal.stat().st_size > 0:
                continue
            doomed = sidecars
        for p in doomed:
            p.unlink()
        removed += doomed
    return removed


def backup(db_path) -> Path:
    db_path = Path(db_path)
    dest = db_path.with_name(f"{db_path.name}.backup-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}")
    fd = os.open(str(dest), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except (AttributeError, OSError):
        os.chmod(dest, 0o600)
    finally:
        os.close(fd)
    src, dst = sqlite3.connect(str(db_path)), sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(dest, 0o600)
    return dest


def prune_hub(home, hub: str = "atris") -> dict:
    home = Path(home)
    db = home / "atris.db"
    backup(db)
    return {
        "posts_archived": sum(archive_posts(db, home / "archive", hub).values()),
        "scores_trimmed": trim_scores(db, hub),
        "members_dropped": len(drop_idle_members(db, hub)),
        "logs_rotated": len(rotate_logs(home)),
        "backups_removed": len(keep_backups(home)),
        "pages_freed": vacuum(db),
    }


LOG_NAME = "prune.jsonl"


def home_mb(home) -> float:
    total = 0
    for root, _dirs, files in os.walk(home):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return round(total / (1024 * 1024), 2)


def record_run(home, trigger: str, ok: bool, mb_before: float | None = None, **counts) -> dict:
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    mb_after = home_mb(home)
    record = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "trigger": trigger,
        "ok": bool(ok),
        **counts,
        "mb_before": mb_after if mb_before is None else mb_before,
        "mb_after": mb_after,
    }
    with open(home / LOG_NAME, "a") as f:
        f.write(json.dumps(record) + "\n")
    return record


def last_scheduled_at(home) -> datetime | None:
    last = None
    try:
        with open(Path(home) / LOG_NAME) as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if r.get("trigger") != "schedule":
                        continue
                    at = datetime.fromisoformat(r["at"])
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                if at.tzinfo is None:
                    at = at.replace(tzinfo=timezone.utc)
                if last is None or at > last:
                    last = at
    except FileNotFoundError:
        pass
    return last


async def _run_once(run_fn, home) -> dict:
    mb_before = home_mb(home)
    try:
        result = run_fn()
        if inspect.isawaitable(result):
            result = await result
    except asyncio.CancelledError:
        raise
    except Exception as e:
        return record_run(home, "schedule", False, mb_before=mb_before, error=f"{type(e).__name__}: {e}")
    counts = result if isinstance(result, dict) else {}
    counts = {k: v for k, v in counts.items() if k not in ("at", "trigger", "ok", "mb_before", "mb_after")}
    return record_run(home, "schedule", True, mb_before=mb_before, **counts)


async def _loop(run_fn, home, interval: float) -> None:
    last = last_scheduled_at(home)
    wait = 0.0
    if last is not None:
        since = (datetime.now(timezone.utc) - last).total_seconds()
        wait = min(interval, max(0.0, interval - since))
    while True:
        if wait:
            await asyncio.sleep(wait)
        await _run_once(run_fn, home)
        wait = interval


def start_schedule(run_fn, home, interval_hours: float = 24) -> asyncio.Task:
    return asyncio.ensure_future(_loop(run_fn, Path(home), interval_hours * 3600))
