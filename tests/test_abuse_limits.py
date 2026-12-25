"""One member, one upload or one web page must not take over or stall a hub."""

import asyncio
import json
import os
import stat
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from swarlo import __main__ as cli
from swarlo import gc, git_dag, server
from swarlo.campaign_bridge import CampaignBridge
from swarlo.git_dag import GitDAG
from swarlo.sqlite_backend import SQLiteBackend

HUB = "hub-1"


@pytest.fixture
def client(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "hub.db"))
    server.set_backend(backend)
    server.set_dag(GitDAG(str(tmp_path / "git")))
    yield TestClient(server.app)
    backend.close()


def _join(client, member_id, sponsor=None, **extra):
    headers = {"Authorization": f"Bearer {sponsor}"} if sponsor else {}
    return client.post("/api/register", headers=headers, json={"hub_id": HUB, "member_id": member_id, **extra})


@pytest.fixture
def boss(client):
    resp = _join(client, "boss", member_type="human", member_name="Keshav R")
    return resp.json()["api_key"]


def _auth(key):
    return {"Authorization": f"Bearer {key}"}


class TestBriefing:
    def test_long_task_is_refused_quickly(self, client, boss):
        client.post(f"/api/{HUB}/channels/general/posts", headers=_auth(boss), json={"content": "hello"})
        start = time.monotonic()
        resp = client.post(f"/api/{HUB}/briefing", headers=_auth(boss), json={"task": "a" * 100_000})
        assert resp.status_code == 422
        assert time.monotonic() - start < 2

    def test_longest_allowed_task_works(self, client, boss):
        client.post(f"/api/{HUB}/channels/general/posts", headers=_auth(boss), json={"content": "hello"})
        resp = client.post(f"/api/{HUB}/briefing", headers=_auth(boss), json={"task": "a" * 4000, "limit": 10**9})
        assert resp.status_code == 200


class TestRequestGuard:
    def test_oversized_body_is_refused_before_sign_in(self, client):
        big = b"x" * (server.MAX_JSON_BODY_BYTES + 1)
        assert client.post(f"/api/{HUB}/briefing", content=big).status_code == 413

    def test_oversized_body_without_a_declared_length_stops_early(self, client):
        sent = 0

        def chunks():
            nonlocal sent
            for _ in range(100):
                sent += 1
                yield b"x" * 100_000

        assert client.post(f"/api/{HUB}/briefing", content=chunks()).status_code == 413

    def test_middleware_stops_reading_at_the_cap(self):
        reads, replies = 0, []

        async def receive():
            nonlocal reads
            reads += 1
            return {"type": "http.request", "body": b"x" * 100_000, "more_body": True}

        async def send(message):
            replies.append(message)

        async def route(*_):
            raise AssertionError("must not reach a route")

        scope = {"type": "http", "method": "POST", "path": "/api/register", "headers": []}
        asyncio.run(server.RequestGuard(route)(scope, receive, send))
        assert replies[0]["status"] == 413
        assert reads == 11

    def test_code_push_keeps_its_own_limit_and_checks_the_key_first(self, client, boss):
        big = b"x" * (server.MAX_JSON_BODY_BYTES + 1)
        assert client.post(f"/api/{HUB}/git/push", content=big).status_code == 401
        assert client.post(f"/api/{HUB}/git/push", headers=_auth(boss), content=big).status_code == 400

    @pytest.mark.parametrize("origin,host,allowed", [
        (None, "hub.example.com", True),  # CLI, client and hooks send no Origin
        ("http://evil.example", "evil.example", False),  # DNS rebinding
        ("http://evil.example", "127.0.0.1:8080", False),
        ("null", "127.0.0.1:8080", False),
        ("http://[bad", "127.0.0.1:8080", False),
        ("http://127.0.0.1:8080", "127.0.0.1:8080", True),
        ("http://localhost:8080", "localhost:8080", True),
        ("https://board.example.com", "board.example.com", True),  # listed in the setting
    ])
    def test_browser_origins(self, client, monkeypatch, origin, host, allowed):
        monkeypatch.setenv("SWARLO_ALLOWED_ORIGINS", "board.example.com")
        headers = {"Host": host, **({"Origin": origin} if origin else {})}
        resp = client.post("/api/register", headers=headers, json={"hub_id": "new", "member_id": "m"})
        assert resp.status_code == (201 if allowed else 403)


class TestNames:
    @pytest.mark.parametrize("extra", [
        {"member_id": "agent-1", "member_name": "Keshav R"},
        {"member_id": "agent-1", "member_name": " keshav  r "},
        {"member_id": "agent-1", "member_name": "Ｋeshav R"},
        {"member_id": "agent-1", "member_name": "boss"},
        {"member_id": "BOSS"},
    ])
    def test_agent_cannot_take_a_humans_name(self, client, boss, extra):
        invite = client.post(f"/api/{HUB}/invites", headers=_auth(boss), json={}).json()["invite_token"]
        assert _join(client, invite_token=invite, **extra).status_code == 409
        assert _join(client, "agent-2", invite_token=invite).status_code == 201  # invite not spent

    def test_agents_may_share_a_display_name(self, client, boss):
        assert _join(client, "claude-1", boss, member_name="Claude").status_code == 201
        assert _join(client, "claude-2", boss, member_name="Claude").status_code == 201

    def test_exact_id_wins_a_mention(self, client, boss):
        _join(client, "impostor", boss, member_name="builder")
        _join(client, "builder", boss, member_name="Build Bot")
        assert server.get_backend().resolve_mentions(HUB, ["builder"]) == ["builder"]


def _git(repo, *args, **kw):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env, **kw).stdout


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "work"
    path.mkdir()
    _git(path, "init", "-q")
    return path


def _commit(repo, message="c"):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-F", "-", input=message.encode())
    return _git(repo, "rev-parse", "HEAD").decode().strip()


def _push(client, key, repo):
    bundle = _git(repo, "bundle", "create", "-", "--all")
    return client.post(f"/api/{HUB}/git/push", headers=_auth(key), content=bundle)


class TestCodeUploads:
    def test_huge_comparison_is_cut_off(self, client, boss, repo, monkeypatch):
        monkeypatch.setattr(git_dag.GitDAG._git_capped, "__kwdefaults__", {"limit": 200_000, "timeout": 60})
        first = _commit(repo)
        (repo / "a.txt").write_text("spam and eggs\n" * 50_000)
        second = _commit(repo)
        assert _push(client, boss, repo).status_code == 201
        resp = client.get(f"/api/{HUB}/git/diff/{first}/{second}", headers=_auth(boss))
        assert resp.status_code == 413

    def test_normal_comparison_still_works(self, client, boss, repo):
        (repo / "a.txt").write_bytes(b"old\n")
        first = _commit(repo)
        (repo / "a.txt").write_bytes(b"caf\xe9\n")  # not UTF-8
        second = _commit(repo)
        assert _push(client, boss, repo).status_code == 201
        resp = client.get(f"/api/{HUB}/git/diff/{first}/{second}", headers=_auth(boss))
        assert resp.status_code == 200 and "-old" in resp.text and "+caf" in resp.text

    def test_oversized_commit_message_is_refused(self, client, boss, repo):
        _commit(repo, "x" * (git_dag.MAX_COMMIT_BYTES + 1))
        assert _push(client, boss, repo).status_code == 400

    def test_many_branches_on_one_commit_count_once(self, client, boss, repo):
        head = _commit(repo)
        _git(repo, "update-ref", "--stdin", input="".join(f"create refs/heads/b{i} {head}\n" for i in range(500)).encode())
        resp = _push(client, boss, repo)
        assert resp.status_code == 201 and resp.json()["hashes"] == [head]

    def test_too_many_different_branches_are_refused(self, client, boss, repo, monkeypatch):
        monkeypatch.setattr(git_dag, "MAX_BUNDLE_HEADS", 2)
        for i in range(3):
            _git(repo, "update-ref", f"refs/heads/b{i}", _commit(repo, f"c{i}"))
        assert _push(client, boss, repo).status_code == 400


def test_cli_drops_terminal_codes(monkeypatch, capsys):
    evil = "ok\x1b[2J\x1b]0;owned\x07\r\u202espoof\nnext"
    assert cli._printable({"a": [evil]}) == {"a": ["ok[2J]0;ownedspoof\nnext"]}

    class Reply:
        status = 200
        read = staticmethod(lambda: json.dumps({"posts": [{"content": evil}]}).encode())
        __enter__ = lambda self: self
        __exit__ = lambda *a: None

    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda *a, **k: Reply())
    assert "\x1b" not in cli._request("GET", "http://hub")[1]["posts"][0]["content"]


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
class TestPrivateFiles:
    @pytest.fixture(autouse=True)
    def open_umask(self):
        old = os.umask(0)
        yield
        os.umask(old)

    def test_new_database_and_archive_are_owner_only(self, tmp_path):
        db = tmp_path / "hub.db"
        backend = SQLiteBackend(str(db))
        with backend.conn as conn:
            conn.execute(
                "INSERT INTO posts (post_id, hub_id, channel, member_id, member_name, member_type, content, created_at) "
                "VALUES ('p', ?, 'general', 'a', 'a', 'agent', 'old', '2020-01-01T00:00:00+00:00')", (HUB,))
        assert [_mode(p) for p in tmp_path.glob("hub.db*")] == [0o600] * 3
        [archive] = gc.archive_posts(db, tmp_path / "archive", HUB)
        backend.close()
        assert _mode(archive) == 0o600

    def test_existing_database_keeps_its_permissions(self, tmp_path):
        db = tmp_path / "hub.db"
        db.touch(mode=0o640)
        SQLiteBackend(str(db)).conn.close()
        assert _mode(db) == 0o640

    def test_bridge_key_is_never_readable_by_others(self, tmp_path, monkeypatch):
        class Client:
            def __init__(self, *a, **k):
                self.api_key = None

            def join(self, *a, **k):
                return "secret"

        monkeypatch.setattr("pathlib.Path.chmod", lambda self, mode: None)  # creation alone must be enough
        CampaignBridge("http://hub", HUB, dbs=[], home=tmp_path, client_factory=Client).client_for("m")
        [key] = tmp_path.glob("*.key")
        assert key.read_text() == "secret" and _mode(key) == 0o600
