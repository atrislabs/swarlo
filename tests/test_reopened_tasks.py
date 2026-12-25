"""A task that failed or was blocked must reach the next worker when it is reopened."""

import asyncio
import threading
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from swarlo.__main__ import _build_tower_state
from swarlo.server import app, set_backend
from swarlo.sqlite_backend import _LIVE_ASSIGN_SQL, SQLiteBackend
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
    yield b
    b.close()


async def _assign(b, who, key="t-1"):
    assert (await b.assign(HUB, BOSS, "ops", key, who.member_id, "Do it")).claimed


async def _finish(b, who, status, key="t-1"):
    assert (await b.claim(HUB, who, "ops", key, "On it")).claimed
    await b.report(HUB, who, "ops", key, status, f"{status} report")


async def _ready(b, who):
    return [p.task_key for p in await b.get_ready_tasks(HUB, who.member_id)]


async def _mine(b, who):
    return [p.kind for p in await b.get_my_open_tasks(HUB, who.member_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "blocked", "done"])
async def test_reassigned_task_reaches_the_new_worker_only(backend, status):
    await _assign(backend, ANA)
    await _finish(backend, ANA, status)
    assert await _ready(backend, ANA) == []

    await _assign(backend, BEN)
    assert await _ready(backend, BEN) == ["t-1"]
    assert "assign" in await _mine(backend, BEN)
    assert await _ready(backend, ANA) == []
    assert await _mine(backend, ANA) == []

    await _finish(backend, BEN, "done")
    assert await _ready(backend, BEN) == []
    assert await _mine(backend, BEN) == []


@pytest.mark.asyncio
async def test_reassigning_an_expired_assignment_takes_it_off_the_first_worker(backend):
    await _assign(backend, ANA)
    backend.conn.execute(
        "UPDATE posts SET metadata = json_set(metadata, '$.heartbeat_at', '2020-01-01T00:00:00+00:00') "
        "WHERE kind = 'claim'"
    )
    backend.conn.commit()
    await _assign(backend, BEN)
    assert await _ready(backend, ANA) == []
    assert await _ready(backend, BEN) == ["t-1"]


@pytest.mark.asyncio
async def test_retry_puts_a_failed_assignment_back_in_the_queue(backend):
    await _assign(backend, ANA)
    await _finish(backend, ANA, "failed")
    assert await backend.retry_failed(HUB) == ["t-1"]
    assert await _ready(backend, ANA) == ["t-1"]
    await _finish(backend, ANA, "failed")
    assert await _ready(backend, ANA) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["done", "blocked"])
async def test_retry_skips_a_task_that_moved_on_after_failing(backend, last):
    await _finish(backend, ANA, "failed")
    await _finish(backend, BEN, last)
    assert await backend.retry_failed(HUB) == []


@pytest.mark.asyncio
async def test_retry_cap_counts_every_attempt_and_lists_a_task_once(backend):
    await _finish(backend, ANA, "failed")
    for _ in range(3):
        assert await backend.retry_failed(HUB, max_retries=3) == ["t-1"]
        await _finish(backend, ANA, "failed")
    assert await backend.retry_failed(HUB, max_retries=3) == []


@pytest.mark.asyncio
async def test_retry_puts_an_open_task_back_on_the_unclaimed_lists(backend, tmp_path):
    await backend.create_post(HUB, BOSS, "ops", "Fix the import", task_key="t-1")
    set_backend(backend)
    client = TestClient(app)
    auth = {"Authorization": "Bearer key-ben"}

    def listed():
        api = client.get(f"/api/{HUB}/unclaimed", headers=auth).json()["tasks"]
        tower = _build_tower_state(str(tmp_path / "hub.db"), hub=HUB)["unclaimed"]
        return [t["task_key"] for t in api], [t["task_key"] for t in tower]

    await _finish(backend, ANA, "failed")
    assert listed() == ([], [])
    assert client.post(f"/api/{HUB}/claims/retry", headers=auth, json={}).json()["retried"] == ["t-1"]
    assert listed() == (["t-1"], ["t-1"])
    await _finish(backend, BEN, "done")
    assert listed() == ([], [])


def test_live_assignment_lookup_uses_the_task_key_index(backend):
    """On a 20,000 task hub the wrong index took /ready from 74 ms to 59 s."""
    plan = [r["detail"] for r in backend.conn.execute(
        f"EXPLAIN QUERY PLAN SELECT * FROM posts a WHERE a.hub_id = ? AND {_LIVE_ASSIGN_SQL}", (HUB,)
    )]
    for alias in ("n", "r"):
        [step] = [d for d in plan if d.startswith(f"SEARCH {alias} ")]
        assert "(hub_id=? AND task_key=?" in step


@pytest.mark.parametrize("status", ["failed", "blocked", "done"])
@pytest.mark.parametrize("two_servers", [False, True])
def test_reassignment_that_waited_for_the_report_reaches_the_new_worker(backend, tmp_path, status, two_servers):
    """The assignment arrives first but has to wait until the old worker's report is saved."""
    asyncio.run(backend.claim(HUB, ANA, "ops", "t-1", "On it"))
    other = SQLiteBackend(str(tmp_path / "hub.db")) if two_servers else backend
    assert other.get_member(HUB, "ben")  # connect before the lock is held
    real_write, waiting, saved = other._write, threading.Event(), threading.Event()
    boss_thread = None

    @contextmanager
    def write_after_report(*args, **kwargs):
        if threading.current_thread() is boss_thread:
            waiting.set()
            assert saved.wait(5)
        with real_write(*args, **kwargs):
            yield

    other._write = write_after_report
    results = []
    boss_thread = threading.Thread(
        target=lambda: results.append(asyncio.run(other.assign(HUB, BOSS, "ops", "t-1", "ben", "Do it")))
    )
    boss_thread.start()
    try:
        assert waiting.wait(5)
        asyncio.run(backend.report(HUB, ANA, "ops", "t-1", status, "report"))
    finally:
        saved.set()
        boss_thread.join(5)
        if two_servers:
            other.close()
    assert results[0].claimed
    assert asyncio.run(_ready(backend, BEN)) == ["t-1"]


@pytest.mark.asyncio
async def test_retrying_a_task_nobody_picked_up_does_not_spend_the_cap(backend):
    await _finish(backend, ANA, "failed")
    assert [await backend.retry_failed(HUB, max_retries=2) for _ in range(4)] == [["t-1"], [], [], []]
    await _finish(backend, ANA, "failed")
    assert await backend.retry_failed(HUB, max_retries=2) == ["t-1"]
    await _finish(backend, ANA, "failed")
    assert await backend.retry_failed(HUB, max_retries=2) == []
