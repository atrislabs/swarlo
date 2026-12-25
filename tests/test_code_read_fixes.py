"""Each test here reproduces a problem where a second worker saw the wrong thing."""

import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from swarlo import server
from swarlo.client import SwarloClient
from swarlo.gc import archive_posts
from swarlo.sqlite_backend import SQLiteBackend, done_task_keys
from swarlo.types import Member

HUB = "hub-1"
BOSS = Member("boss", "human", "Boss", HUB)
ANA = Member("ana", "agent", "Ana", HUB)
BEN = Member("ben", "agent", "Ben", HUB)


@pytest.fixture
def backend(tmp_path):
    b = SQLiteBackend(str(tmp_path / "hub.db"))
    for m in (BOSS, ANA, BEN):
        b.register_member(m, f"key-{m.member_id}")
    server.set_backend(b)
    yield b
    b.close()


@pytest.fixture
def web(backend):
    # One client, one server thread, as in a real server.
    with TestClient(server.app) as client:
        yield client


def _auth(member):
    return {"Authorization": f"Bearer key-{member.member_id}"}


def _age(b, key, **ago):
    """Move everything recorded about a task into the past."""
    delta = timedelta(**ago)
    with b.conn:
        for row in b.conn.execute(
            "SELECT post_id, kind, created_at FROM posts WHERE task_key = ?", (key,)
        ).fetchall():
            at = (datetime.fromisoformat(row["created_at"]) - delta).isoformat()
            b.conn.execute("UPDATE posts SET created_at = ? WHERE post_id = ?", (at, row["post_id"]))
            if row["kind"] == "claim":
                b.conn.execute(
                    "UPDATE posts SET metadata = json_set(metadata, '$.heartbeat_at', ?) WHERE post_id = ?",
                    (at, row["post_id"]))


async def _report(b, who, key, status):
    assert (await b.claim(HUB, who, "ops", key, "On it")).claimed
    await b.report(HUB, who, "ops", key, status, status)


async def _ready(b, who):
    return [p.task_key for p in await b.get_ready_tasks(HUB, who.member_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("who", [ANA, BEN])
async def test_dependencies_still_hold_after_the_reservation_goes_stale(backend, who):
    await backend.assign(HUB, BOSS, "ops", "launch", ANA.member_id, "Go", depends_on=["review"])
    _age(backend, "launch", minutes=31)

    refused = await backend.claim(HUB, who, "ops", "launch", "Starting")
    assert not refused.claimed
    assert "review" in refused.message

    await _report(backend, BEN, "review", "done")
    assert (await backend.claim(HUB, who, "ops", "launch", "Starting")).claimed


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["failed", "blocked", "assigned"])
async def test_reopened_dependency_is_not_done(backend, how):
    await _report(backend, ANA, "schema", "done")
    await backend.assign(HUB, BOSS, "ops", "api", BEN.member_id, "Build", depends_on=["schema"])
    assert await _ready(backend, BEN) == ["api"]

    if how == "assigned":
        await backend.assign(HUB, BOSS, "ops", "schema", ANA.member_id, "Redo it")
    else:
        await backend.report(HUB, ANA, "ops", "schema", how, "Not right after all")
    assert await _ready(backend, BEN) == []
    assert not (await backend.claim(HUB, BEN, "ops", "api", "Starting")).claimed

    await _report(backend, ANA, "schema", "done")
    assert await _ready(backend, BEN) == ["api"]


@pytest.mark.asyncio
async def test_prune_keeps_unfinished_assignments(backend, tmp_path):
    await backend.assign(HUB, BOSS, "ops", "waiting", ANA.member_id, "Old but open")
    _age(backend, "waiting", days=40)
    archive_posts(backend.db_path, tmp_path / "arc", HUB)
    assert await _ready(backend, ANA) == ["waiting"]


@pytest.mark.asyncio
@pytest.mark.parametrize("final,expected", [("done", ["api"]), ("failed", [])])
async def test_archived_result_still_decides_dependent_work(backend, tmp_path, final, expected):
    await _report(backend, ANA, "schema", "done")
    if final == "failed":
        await backend.report(HUB, ANA, "ops", "schema", "failed", "Broken")
    _age(backend, "schema", days=40)
    archive_posts(backend.db_path, tmp_path / "arc", HUB)
    assert not backend.conn.execute("SELECT 1 FROM posts WHERE task_key = 'schema'").fetchone()

    # Assigned after the prune, so nothing in the live posts mentions "schema".
    await backend.assign(HUB, BOSS, "ops", "api", BEN.member_id, "Build", depends_on=["schema"])
    assert await _ready(backend, BEN) == expected


@pytest.mark.asyncio
async def test_new_failure_outranks_an_archived_result(backend, tmp_path):
    await _report(backend, ANA, "schema", "done")
    _age(backend, "schema", days=80)
    archive_posts(backend.db_path, tmp_path / "arc", HUB)
    await _report(backend, ANA, "schema", "failed")
    await backend.assign(HUB, BOSS, "ops", "api", BEN.member_id, "Build", depends_on=["schema"])
    assert await _ready(backend, BEN) == []

    # The failure is archived in its turn and must not bring the old result back.
    _age(backend, "schema", days=40)
    archive_posts(backend.db_path, tmp_path / "arc", HUB)
    assert await _ready(backend, BEN) == []


@pytest.mark.parametrize("deps", [None, ["never"]])
def test_an_ordinary_post_cannot_change_a_tasks_dependencies(web, backend, deps):
    assign = {"task_key": "launch", "assignee_id": "ana", "content": "Go", "depends_on": ["review"]}
    assert web.post(f"/api/{HUB}/channels/ops/assign", headers=_auth(BOSS), json=assign).status_code == 201
    _age(backend, "launch", minutes=31)
    post = {"content": "hi", "kind": "assign", "task_key": "launch", "depends_on": deps}
    assert web.post(f"/api/{HUB}/channels/ops/posts", headers=_auth(BEN), json=post).status_code == 201

    refused = web.post(f"/api/{HUB}/channels/ops/claim", headers=_auth(BEN),
                       json={"task_key": "launch", "content": "Mine"})
    assert refused.status_code == 409
    assert "review" in refused.json()["detail"]["message"]
    assert "never" not in refused.json()["detail"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["done", "blocked"])
async def test_retried_failure_returns_to_its_worker(backend, first):
    await backend.assign(HUB, BOSS, "ops", "schema", ANA.member_id, "Build")
    await _report(backend, ANA, "schema", first)
    await backend.report(HUB, ANA, "ops", "schema", "failed", "Broken")
    assert await _ready(backend, ANA) == []
    assert await backend.retry_failed(HUB) == ["schema"]
    assert await _ready(backend, ANA) == ["schema"]


@pytest.mark.asyncio
async def test_refused_claim_names_the_holder_before_the_dependency(backend):
    await _report(backend, ANA, "schema", "done")
    await backend.assign(HUB, BOSS, "ops", "api", BEN.member_id, "Build", depends_on=["schema"])
    assert (await backend.claim(HUB, BEN, "ops", "api", "On it")).claimed
    await backend.report(HUB, ANA, "ops", "schema", "failed", "Broken")
    refused = await backend.claim(HUB, ANA, "ops", "api", "Mine")
    assert refused.existing_claim.member_id == BEN.member_id


@pytest.mark.asyncio
async def test_first_prune_after_an_upgrade_learns_from_old_archives(backend, tmp_path):
    for key in ("schema", "broken"):
        await _report(backend, ANA, key, "done")
    await backend.report(HUB, ANA, "ops", "broken", "failed", "Not right")
    for key in ("schema", "broken"):
        _age(backend, key, days=40)
    archive_posts(backend.db_path, tmp_path / "arc", HUB)
    backend.conn.execute("DROP TABLE archived_done")  # as an older version left it

    (tmp_path / "arc" / f"{HUB}-2020-01.db").symlink_to("missing.db")

    archive_posts(backend.db_path, tmp_path / "arc", HUB)
    assert done_task_keys(backend.conn, HUB, ["schema", "broken"]) == {"schema"}


def test_wait_for_finds_a_result_behind_many_file_locks(web, backend):
    for path, body in (("claim", {"content": "x"}), ("report", {"content": "x", "status": "done"})):
        web.post(f"/api/{HUB}/channels/general/{path}", headers=_auth(ANA), json={"task_key": "job", **body})
    for i in range(60):
        web.post(f"/api/{HUB}/channels/general/claim-file", headers=_auth(BEN), json={"file_path": f"f{i}"})
    client = SwarloClient("http://hub", hub=HUB)
    client._request = lambda method, path, body=None: web.request(method, path, headers=_auth(BEN)).json()
    assert client.wait_for("job", timeout=1, poll_interval=0.1)["status"] == "done"


def test_reads_do_not_wait_for_another_programs_write(web, backend):
    web.get(f"/api/{HUB}/channels", headers=_auth(ANA))  # open the server's own connection
    other = sqlite3.connect(backend.db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        assert web.get(f"/api/{HUB}/channels", headers=_auth(ANA)).status_code == 200
        assert time.monotonic() - started < 2
    finally:
        other.execute("ROLLBACK")
        other.close()
    # Ordinary writes still wait their turn, and the next request is noted.
    assert backend.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    web.get(f"/api/{HUB}/channels", headers=_auth(ANA))
    assert backend.conn.execute("SELECT last_seen FROM members WHERE member_id = 'ana'").fetchone()[0]


@pytest.mark.parametrize("hours", [-7, 0, 5.5])
def test_ping_reads_since_in_any_time_zone(web, hours):
    zone = timezone(timedelta(hours=hours))
    web.post(f"/api/{HUB}/channels/ops/posts", headers=_auth(BEN), json={"content": "hello @ana"})
    for minutes, expected in ((-5, 1), (5, 0)):
        since = (datetime.now(zone) + timedelta(minutes=minutes)).isoformat()
        for query in ({"params": {"since": since}}, {}):
            url = f"/api/{HUB}/ping/ana" + ("" if query else f"?since={since}")
            body = web.get(url, headers=_auth(ANA), **query).json()
            assert (body["new_posts"], body["new_mentions"]) == (expected, expected)


def test_ping_rejects_a_since_that_is_not_a_time(web):
    assert web.get(f"/api/{HUB}/ping/ana?since=yesterday", headers=_auth(ANA)).status_code == 400
