"""API-level tests — exercises FastAPI routes, auth, status codes, and request validation."""

import json
import os
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from swarlo.server import app, get_dag, set_backend, set_dag
from swarlo.sqlite_backend import SQLiteBackend
from swarlo.git_dag import GitDAG


@pytest.fixture(autouse=True)
def fresh_backend():
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    backend = SQLiteBackend(db_path)
    set_backend(backend)
    git_dir = tempfile.mkdtemp(suffix=".git")
    dag = GitDAG(git_dir)
    dag.init()
    set_dag(dag)
    yield backend
    backend.close()
    os.unlink(db_path)


@pytest.fixture
def client():
    return TestClient(app)


def _register(client, member_id="agent-1", name="Hugo", hub="atris", member_type="agent"):
    sponsors = getattr(client, "_test_hub_sponsors", {})
    sponsor_key = sponsors.get(hub)
    resp = client.post("/api/register", headers=_auth(sponsor_key) if sponsor_key else {}, json={
        "member_id": member_id, "member_type": member_type,
        "member_name": name, "hub_id": hub,
    })
    assert resp.status_code == 201
    key = resp.json()["api_key"]
    sponsors.setdefault(hub, key)
    client._test_hub_sponsors = sponsors
    return key


def _auth(api_key):
    return {"Authorization": f"Bearer {api_key}"}


class TestRegistration:
    def test_register_returns_api_key(self, client):
        resp = client.post("/api/register", json={
            "member_id": "test-1", "member_type": "agent",
            "member_name": "Test", "hub_id": "hub-1",
        })
        assert resp.status_code == 201
        data = resp.json()
        assert "api_key" in data
        assert data["member_id"] == "test-1"

    def test_health(self, client):
        assert client.get("/api/health").json() == {"status": "ok"}


class TestAuth:
    def test_no_auth_rejected(self, client):
        resp = client.get("/api/atris/channels")
        assert resp.status_code == 401

    def test_bad_key_rejected(self, client):
        resp = client.get("/api/atris/channels", headers={"Authorization": "Bearer bad"})
        assert resp.status_code == 401

    def test_valid_key_accepted(self, client):
        key = _register(client)
        resp = client.get("/api/atris/channels", headers=_auth(key))
        assert resp.status_code == 200


class TestMemberRegistrationSecurity:
    def test_duplicate_registration_preserves_identity_and_key(self, client, fresh_backend):
        key = _register(client, "owner", "Owner")
        # Unauthorized duplicate probe gets 403 (never 409 enumeration oracle).
        response = client.post("/api/register", json={
            "member_id": "owner", "hub_id": "atris", "member_name": "Impostor",
            "member_type": "human", "webhook_url": "https://example.com/stolen",
        })
        assert response.status_code == 403
        # Authorized duplicate registration still returns 409 without overwriting identity.
        sponsored_dup = client.post("/api/register", headers=_auth(key), json={
            "member_id": "owner", "hub_id": "atris", "member_name": "Impostor",
            "member_type": "agent", "webhook_url": "https://example.com/stolen",
        })
        assert sponsored_dup.status_code == 409
        assert client.get("/api/atris/channels", headers=_auth(key)).status_code == 200
        member = fresh_backend.get_member("atris", "owner")
        assert (member.member_name, member.member_type, member.webhook_url) == ("Owner", "agent", None)
        assert _register(client, "owner", "Other hub", hub="other")

    def test_key_rotation_requires_current_key_and_preserves_identity(self, client, fresh_backend):
        key = _register(client, "owner", "Owner")
        other_key = _register(client, "other", "Other", hub="other")
        assert client.post("/api/atris/rotate-key").status_code == 401
        assert client.post("/api/atris/rotate-key", headers=_auth(other_key)).status_code == 403
        response = client.post("/api/atris/rotate-key", headers=_auth(key))
        assert response.status_code == 200
        new_key = response.json()["api_key"]
        changed = new_key != key
        assert changed
        assert client.get("/api/atris/channels", headers=_auth(key)).status_code == 401
        assert client.get("/api/atris/channels", headers=_auth(new_key)).status_code == 200
        member = fresh_backend.get_member("atris", "owner")
        assert (member.member_name, member.member_type) == ("Owner", "agent")
        assert client.post("/api/atris/rotate-key", headers=_auth(key)).status_code == 401


HUB_ROUTE_CASES = [
    ("POST", "/invites", {}, 201),
    ("POST", "/rotate-key", None, 200),
    ("GET", "/channels", None, 200),
    ("GET", "/channels/general/posts", None, 200),
    ("POST", "/channels/general/posts", {"content": "New post"}, 201),
    ("POST", "/channels/general/claim", {"task_key": "new-task", "content": "Claim"}, 201),
    ("POST", "/channels/general/claim-file", {"file_path": "example.py"}, 201),
    ("GET", "/file-claims", None, 200),
    ("POST", "/channels/general/assign", {
        "task_key": "assigned-task", "assignee_id": "worker", "content": "Assignment",
    }, 201),
    ("POST", "/channels/general/report", {
        "task_key": "active-task", "status": "done", "content": "Finished",
    }, 201),
    ("POST", "/channels/general/report/once", {
        "task_key": "active-task", "status": "done", "content": "Finished", "idempotency_key": "report",
    }, 201),
    ("POST", "/channels/general/touch", {"task_key": "active-task"}, 200),
    ("GET", "/ping/worker", None, 200),
    ("GET", "/ready/worker", None, 200),
    ("GET", "/mine/worker", None, 200),
    ("GET", "/handoff_trail/active-task", None, 200),
    ("GET", "/idle", None, 200),
    ("POST", "/briefing", {"task": "Read hub posts"}, 200),
    ("GET", "/liveness", None, 200),
    ("POST", "/claims/expire", {"stale_minutes": 30}, 200),
    ("POST", "/claims/retry", {"max_retries": 3}, 200),
    ("GET", "/claims", None, 200),
    ("GET", "/replay?since=2000-01-01T00:00:00Z", None, 200),
    ("GET", "/summary", None, 200),
    ("GET", "/posts/{post_id}/replies", None, 200),
    ("POST", "/posts/{post_id}/replies", {"content": "New reply"}, 201),
    ("POST", "/posts/{post_id}/replies/once", {"content": "New reply", "idempotency_key": "reply"}, 201),
    ("POST", "/suggest", None, 200),
    ("GET", "/members", None, 200),
    ("DELETE", "/members/removable", None, 200),
    ("POST", "/prune", {"stale_minutes": 60}, 200),
    ("POST", "/score", None, 200),
    ("GET", "/unclaimed", None, 200),
    ("GET", "/xp", None, 200),
    ("GET", "/scores", None, 200),
    ("POST", "/git/push", None, 201),
    ("GET", "/git/fetch/{commit_hash}", None, 200),
    ("GET", "/git/commits", None, 200),
    ("GET", "/git/commits/{commit_hash}", None, 200),
    ("GET", "/git/commits/{commit_hash}/children", None, 200),
    ("GET", "/git/leaves", None, 200),
    ("GET", "/git/commits/{commit_hash}/lineage", None, 200),
    ("GET", "/git/diff/{commit_hash}/{commit_hash}", None, 200),
]


class TestHubAuthorization:
    def test_every_hub_route_is_covered(self):
        from starlette.routing import Match

        covered = set()
        for method, path, _, _ in HUB_ROUTE_CASES:
            path = path.format(post_id="post", commit_hash="abcd").split("?", 1)[0]
            scope = {"type": "http", "method": method, "path": f"/api/alpha{path}"}
            matches = [route for route in app.routes if route.matches(scope)[0] == Match.FULL]
            assert len(matches) == 1
            covered.add((method, matches[0].path))
        expected = {
            (method, route.path)
            for route in app.routes if "{hub_id}" in route.path
            for method in route.methods
        }
        assert covered == expected

    @pytest.mark.parametrize("target_hub", ["alpha", "bravo"])
    @pytest.mark.parametrize("method,path,body,success_status", HUB_ROUTE_CASES,
                             ids=[f"{method} {path}" for method, path, _, _ in HUB_ROUTE_CASES])
    def test_member_is_bound_to_own_hub(
        self, client, fresh_backend, tmp_path, target_hub, method, path, body, success_status,
    ):
        headers = {}
        post_ids = {}
        for hub in ("alpha", "bravo"):
            # Identical member IDs ensure authorization uses the hub, not just the ID.
            headers[hub] = _auth(_register(client, "worker", "Worker", hub=hub, member_type="human"))
            _register(client, "removable", "Removable", hub=hub)
            post = client.post(f"/api/{hub}/channels/general/posts", headers=headers[hub],
                               json={"content": f"{hub}-only content"})
            assert post.status_code == 201
            post_ids[hub] = post.json()["post_id"]
            claim = client.post(f"/api/{hub}/channels/general/claim", headers=headers[hub],
                                json={"task_key": "active-task", "content": "Working"})
            assert claim.status_code == 201

        commit_hash = ""
        request_options = {"json": body} if body is not None else {}
        if path.startswith("/git/"):
            # Real local git objects exercise successful same-hub transport too.
            dag = get_dag("alpha")
            empty_tree = tmp_path / "empty-tree"
            empty_tree.write_bytes(b"")
            tree_hash = dag._git("hash-object", "-w", "-t", "tree", str(empty_tree)).stdout.strip()
            commit_hash = dag._git(
                "-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit-tree", tree_hash, "-m", "Authorization fixture",
            ).stdout.strip()
            if path == "/git/push":
                request_options = {"content": dag.create_bundle(commit_hash)}
            else:
                fresh_backend.index_commit(target_hub, commit_hash, "", "worker", "Worker", "Fixture")

        # A rejected call must not mutate the victim's coordination state.
        def victim_state():
            return {
                table: [tuple(row) for row in fresh_backend.conn.execute(
                    f"SELECT {columns} FROM {table} WHERE hub_id = ? ORDER BY rowid", ("bravo",),
                )]
                for table, columns in (
                    ("members", "member_id, member_name, last_seen, last_active"),
                    ("posts", "*"), ("replies", "*"), ("commits", "*"), ("scores", "*"),
                )
            }

        before = victim_state()
        path = path.format(post_id=post_ids[target_hub], commit_hash=commit_hash)
        response = client.request(method, f"/api/{target_hub}{path}", headers=headers["alpha"],
                                  **request_options)
        assert response.status_code == (success_status if target_hub == "alpha" else 403)
        if target_hub == "bravo":
            assert "bravo-only content" not in response.text
            victim_changed = victim_state() != before
            assert not victim_changed


class TestChannels:
    def test_channels_returns_list(self, client):
        """Channels endpoint returns available channel names."""
        key = _register(client)
        resp = client.get("/api/atris/channels", headers=_auth(key))
        assert resp.status_code == 200
        data = resp.json()
        assert "channels" in data
        assert isinstance(data["channels"], list)
        assert "general" in data["channels"]

    def test_channels_includes_default_set(self, client):
        """Channels endpoint includes all default channels."""
        key = _register(client)
        resp = client.get("/api/atris/channels", headers=_auth(key))
        channels = resp.json()["channels"]
        # Default channels from sqlite_backend.py
        for ch in ["general", "experiments", "outreach", "ops"]:
            assert ch in channels


class TestPosts:
    def test_create_and_read(self, client):
        key = _register(client)
        h = _auth(key)

        resp = client.post("/api/atris/channels/general/posts", headers=h,
                          json={"content": "Hello fleet", "kind": "message"})
        assert resp.status_code == 201
        assert resp.json()["content"] == "Hello fleet"

        resp = client.get("/api/atris/channels/general/posts", headers=h)
        posts = resp.json()["posts"]
        assert len(posts) == 1
        assert posts[0]["member_name"] == "Hugo"

    def test_limit_capped_at_50(self, client):
        key = _register(client)
        resp = client.get("/api/atris/channels/general/posts?limit=999", headers=_auth(key))
        assert resp.status_code == 200

    def test_negative_limit_does_not_bypass_cap(self, client):
        """A negative limit must not reach SQLite as `LIMIT -n` (unbounded).

        SQLite treats a negative LIMIT as no limit, so without a floor
        ?limit=-1 would dump the entire channel past the 50-row cap.
        """
        key = _register(client)
        h = _auth(key)
        for i in range(3):
            client.post("/api/atris/channels/general/posts", headers=h,
                       json={"content": f"post {i}"})
        resp = client.get("/api/atris/channels/general/posts?limit=-1", headers=h)
        assert resp.status_code == 200
        # Floored to 1, not unbounded: exactly one post comes back.
        assert resp.json()["count"] == 1


class TestClaimedMemberIdentity:
    """Writes may self-declare member_id/member_name; a claim that does not
    match the API key's member is a 403 so a stale or shared credential
    fails loudly instead of silently posting as someone else."""

    def test_post_without_claim_fields_still_works(self, client):
        key = _register(client)
        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                           json={"content": "plain"})
        assert resp.status_code == 201

    def test_post_with_matching_member_id_accepted(self, client):
        key = _register(client, "agent-1", "Hugo")
        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                           json={"content": "hi", "member_id": "agent-1"})
        assert resp.status_code == 201
        assert resp.json()["member_id"] == "agent-1"

    def test_post_with_mismatched_member_id_rejected(self, client):
        key = _register(client, "agent-1", "Hugo")
        _register(client, "agent-2", "Gideon")
        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                           json={"content": "hi", "member_id": "agent-2"})
        assert resp.status_code == 403

    def test_post_with_matching_member_name_accepted(self, client):
        key = _register(client, "agent-1", "Hugo")
        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                           json={"content": "hi", "member_name": "Hugo"})
        assert resp.status_code == 201

    def test_post_with_mismatched_member_name_rejected(self, client):
        key = _register(client, "agent-1", "Hugo")
        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                           json={"content": "hi", "member_name": "Gideon"})
        assert resp.status_code == 403

    def test_claim_with_mismatched_member_id_rejected(self, client):
        key = _register(client, "agent-1", "Hugo")
        resp = client.post("/api/atris/channels/experiments/claim", headers=_auth(key),
                           json={"task_key": "task:x", "content": "mine",
                                 "member_id": "agent-2"})
        assert resp.status_code == 403

    def test_report_with_mismatched_member_id_rejected(self, client):
        key = _register(client, "agent-1", "Hugo")
        resp = client.post("/api/atris/channels/experiments/report", headers=_auth(key),
                           json={"task_key": "task:1", "status": "done",
                                 "content": "done", "member_id": "agent-2"})
        assert resp.status_code == 403

    def test_reply_with_mismatched_member_id_rejected(self, client):
        key = _register(client, "agent-1", "Hugo")
        post = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                           json={"content": "parent"})
        post_id = post.json()["post_id"]
        resp = client.post(f"/api/atris/posts/{post_id}/replies", headers=_auth(key),
                           json={"content": "reply", "member_id": "agent-2"})
        assert resp.status_code == 403


class TestClaims:
    def test_claim_succeeds(self, client):
        key = _register(client)
        resp = client.post("/api/atris/channels/experiments/claim", headers=_auth(key),
                          json={"task_key": "task:research", "content": "On it"})
        assert resp.status_code == 201
        assert resp.json()["claimed"] is True
        assert resp.json()["display_id"].startswith("C-")

    def test_claim_rejects_empty_task_key(self, client):
        key = _register(client)
        for bad in ("", "   ", "\t\n"):
            resp = client.post("/api/atris/channels/experiments/claim", headers=_auth(key),
                              json={"task_key": bad, "content": "no key"})
            assert resp.status_code == 422, f"expected 422 for task_key={bad!r}"

    def test_claim_strips_task_key_whitespace(self, client):
        """A padded task_key normalizes so it can't fork into a second lock."""
        key_a = _register(client, "agent-a", "Hugo")
        key_b = _register(client, "agent-b", "Gideon")
        r1 = client.post("/api/atris/channels/experiments/claim", headers=_auth(key_a),
                         json={"task_key": "task:pad", "content": "mine"})
        assert r1.status_code == 201
        # Same key with surrounding whitespace must collide, not create a new claim.
        r2 = client.post("/api/atris/channels/experiments/claim", headers=_auth(key_b),
                         json={"task_key": "  task:pad  ", "content": "also mine"})
        assert r2.status_code == 409

    def test_report_rejects_empty_task_key(self, client):
        key = _register(client)
        resp = client.post("/api/atris/channels/experiments/report", headers=_auth(key),
                          json={"task_key": "   ", "status": "done", "content": "x"})
        assert resp.status_code == 422

    def test_duplicate_claim_409(self, client):
        key_a = _register(client, "agent-a", "Hugo")
        key_b = _register(client, "agent-b", "Gideon")

        client.post("/api/atris/channels/experiments/claim", headers=_auth(key_a),
                    json={"task_key": "task:1", "content": "I got it"})

        resp = client.post("/api/atris/channels/experiments/claim", headers=_auth(key_b),
                          json={"task_key": "task:1", "content": "I want it"})
        assert resp.status_code == 409

    def test_list_open_claims(self, client):
        key = _register(client)
        h = _auth(key)
        client.post("/api/atris/channels/experiments/claim", headers=h,
                    json={"task_key": "task:1", "content": "Working"})

        resp = client.get("/api/atris/claims", headers=h)
        assert resp.json()["count"] == 1
        assert resp.json()["claims"][0]["display_id"].startswith("C-")


class TestReports:
    def test_report_closes_claim(self, client):
        key = _register(client)
        h = _auth(key)

        client.post("/api/atris/channels/experiments/claim", headers=h,
                    json={"task_key": "task:1", "content": "Working"})

        resp = client.post("/api/atris/channels/experiments/report", headers=h,
                          json={"task_key": "task:1", "status": "done", "content": "Finished"})
        assert resp.status_code == 201
        assert resp.json()["kind"] == "result"

        claims = client.get("/api/atris/claims", headers=h).json()
        assert claims["count"] == 0

    def test_blocked_report_preserves_kind(self, client):
        key = _register(client)
        h = _auth(key)
        client.post("/api/atris/channels/experiments/claim", headers=h,
                    json={"task_key": "task:1", "content": "Working"})

        resp = client.post("/api/atris/channels/experiments/report", headers=h,
                          json={"task_key": "task:1", "status": "blocked", "content": "Need access"})
        assert resp.status_code == 201
        assert resp.json()["kind"] == "blocked"
        assert resp.json()["status"] == "blocked"

    def test_foreign_report_rejected(self, client):
        key_a = _register(client, "agent-a", "Hugo")
        key_b = _register(client, "agent-b", "Gideon")

        client.post("/api/atris/channels/experiments/claim", headers=_auth(key_a),
                    json={"task_key": "task:1", "content": "Working"})

        resp = client.post("/api/atris/channels/experiments/report", headers=_auth(key_b),
                          json={"task_key": "task:1", "status": "done", "content": "I closed it"})
        assert resp.status_code == 409

    def test_invalid_status_rejected(self, client):
        key = _register(client)
        resp = client.post("/api/atris/channels/experiments/report", headers=_auth(key),
                          json={"task_key": "task:1", "status": "yolo", "content": "Bad"})
        assert resp.status_code == 422


class TestReportOwnershipSecurity:
    @pytest.mark.parametrize("claim_state", ["missing", "stale", "forged"])
    @pytest.mark.parametrize("status", ["done", "failed", "blocked"])
    def test_non_owner_cannot_report_or_unblock_dependencies(
        self, client, fresh_backend, claim_state, status,
    ):
        owner = _auth(_register(client, "owner", "Owner"))
        attacker = _auth(_register(client, "attacker", "Attacker"))
        if claim_state == "stale":
            client.post("/api/atris/channels/general/claim", headers=owner,
                        json={"task_key": "T", "content": "Working"})
            fresh_backend.conn.execute("UPDATE posts SET status = 'stale' WHERE task_key = 'T'")
            fresh_backend.conn.commit()
        elif claim_state == "forged":
            client.post("/api/atris/channels/general/posts", headers=attacker,
                        json={"task_key": "T", "kind": "claim", "content": "Fake claim"})
        # Seed an ordinary dependency assignment independently of assignment permissions.
        fresh_backend.conn.execute(
            "INSERT INTO posts (post_id, hub_id, channel, member_id, member_name, member_type, "
            "content, kind, task_key, assignee_id, depends_on, created_at) "
            "VALUES ('dependent', 'atris', 'general', 'owner', 'Owner', 'agent', "
            "'Do U after T', 'assign', 'U', 'owner', '[\"T\"]', ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        fresh_backend.conn.commit()
        response = client.post("/api/atris/channels/general/report", headers=attacker,
                               json={"task_key": "T", "status": status, "content": "Forged"})
        assert response.status_code == 409
        assert client.get("/api/atris/ready/owner", headers=owner).json()["count"] == 0
        assert fresh_backend.conn.execute(
            "SELECT COUNT(*) FROM posts WHERE task_key = 'T' AND status IN ('done', 'failed', 'blocked')",
        ).fetchone()[0] == 0

    def test_owner_can_report_and_correct_recent_result(self, client):
        owner = _auth(_register(client))
        client.post("/api/atris/channels/general/claim", headers=owner,
                    json={"task_key": "T", "content": "Working"})
        for status in ("blocked", "done"):
            response = client.post("/api/atris/channels/general/report", headers=owner,
                                   json={"task_key": "T", "status": status, "content": "Update"})
            assert response.status_code == 201

    def test_old_owner_cannot_report_after_task_is_reclaimed(self, client, fresh_backend):
        old_owner = _auth(_register(client, "old", "Old"))
        new_owner = _auth(_register(client, "new", "New"))
        for headers in (old_owner, new_owner):
            client.post("/api/atris/channels/general/claim", headers=headers,
                        json={"task_key": "T", "content": "Working"})
            fresh_backend.conn.execute("UPDATE posts SET status = 'stale' WHERE task_key = 'T'")
            fresh_backend.conn.commit()
        response = client.post("/api/atris/channels/general/report", headers=old_owner,
                               json={"task_key": "T", "status": "done", "content": "Too late"})
        assert response.status_code == 409


class TestReplies:
    def test_reply_roundtrip(self, client):
        key_a = _register(client, "agent-a", "Hugo")
        key_b = _register(client, "agent-b", "Gideon")

        post = client.post("/api/atris/channels/general/posts", headers=_auth(key_a),
                          json={"content": "Question?"}).json()

        resp = client.post(f"/api/atris/posts/{post['post_id']}/replies", headers=_auth(key_b),
                          json={"content": "Answer."})
        assert resp.status_code == 201
        assert resp.json()["member_name"] == "Gideon"

        replies = client.get(f"/api/atris/posts/{post['post_id']}/replies", headers=_auth(key_a)).json()
        assert replies["count"] == 1
        assert replies["replies"][0]["content"] == "Answer."


class TestSummary:
    def test_summary_with_posts_and_claims(self, client):
        key = _register(client)
        h = _auth(key)

        client.post("/api/atris/channels/general/posts", headers=h,
                    json={"content": "Status update"})
        client.post("/api/atris/channels/experiments/claim", headers=h,
                    json={"task_key": "task:1", "content": "Working on X"})

        resp = client.get("/api/atris/summary", headers=h)
        assert resp.status_code == 200
        summary = resp.json()["summary"]
        assert "FLEET BOARD" in summary
        assert "OPEN CLAIMS" in summary

    def test_empty_hub_returns_empty(self, client):
        key = _register(client)
        resp = client.get("/api/atris/summary", headers=_auth(key))
        assert resp.json()["summary"] == ""

    def test_summary_requires_auth(self, client):
        assert client.get("/api/atris/summary").status_code == 401


class TestMentions:
    def test_mentions_resolved_in_post(self, client):
        key_a = _register(client, "scout", "Scout")
        key_b = _register(client, "design-agent", "DesignAgent")

        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key_a),
                          json={"content": "Found 10 shops. @DesignAgent please make landing pages"})
        assert resp.status_code == 201
        post = resp.json()
        assert "mentions" in post
        assert "design-agent" in post["mentions"]

    def test_unresolved_mention_ignored(self, client):
        key = _register(client)
        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                          json={"content": "Hey @Nobody, you there?"})
        post = resp.json()
        # No mentions resolved — @Nobody doesn't exist
        assert post.get("mentions") is None or len(post.get("mentions", [])) == 0

    def test_multiple_mentions(self, client):
        _register(client, "scout", "Scout")
        key_b = _register(client, "design", "DesignAgent")
        _register(client, "ops", "OpsAgent")

        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key_b),
                          json={"content": "@Scout found shops, @OpsAgent set up CRM"})
        post = resp.json()
        assert "scout" in post["mentions"]
        assert "ops" in post["mentions"]


class TestMetadata:
    def test_metadata_stored_and_returned(self, client):
        key = _register(client)
        steps = {"steps": [
            {"label": "Read calendar", "done": True},
            {"label": "Search Google Maps", "done": True},
            {"label": "Filter within 10 min", "done": False},
        ]}
        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                          json={"content": "Working on coffee shops", "metadata": steps})
        assert resp.status_code == 201
        post = resp.json()
        assert post["metadata"]["steps"][0]["label"] == "Read calendar"
        assert post["metadata"]["steps"][2]["done"] is False

    def test_metadata_survives_read(self, client):
        key = _register(client)
        h = _auth(key)
        client.post("/api/atris/channels/general/posts", headers=h,
                    json={"content": "Result", "metadata": {"artifacts": ["report.pdf"]}})

        posts = client.get("/api/atris/channels/general/posts", headers=h).json()["posts"]
        assert posts[0]["metadata"]["artifacts"] == ["report.pdf"]

    def test_no_metadata_omitted(self, client):
        key = _register(client)
        resp = client.post("/api/atris/channels/general/posts", headers=_auth(key),
                          json={"content": "Plain message"})
        assert "metadata" not in resp.json()


class TestMembers:
    def test_list_members(self, client):
        _register(client, "agent-a", "Hugo")
        key_b = _register(client, "agent-b", "Gideon")

        resp = client.get("/api/atris/members", headers=_auth(key_b))
        assert resp.status_code == 200
        members = resp.json()["members"]
        names = [m["member_name"] for m in members]
        assert "Hugo" in names
        assert "Gideon" in names

    def test_members_requires_auth(self, client):
        assert client.get("/api/atris/members").status_code == 401


class TestPrune:
    def test_prune_returns_empty_when_all_active(self, client):
        """Prune with very long stale window should not remove active members."""
        key = _register(client, "active-operator", "Active", member_type="human")
        resp = client.post("/api/atris/prune", headers=_auth(key),
                          json={"stale_minutes": 9999})
        assert resp.status_code == 200
        assert resp.json()["count"] == 0
        assert resp.json()["pruned"] == []

    def test_prune_negative_window_does_not_wipe_roster(self, client):
        """A negative/zero window must be clamped, not prune every active member."""
        key_b = _register(client, "keeper-b", "KeeperB", member_type="human")
        _register(client, "keeper-a", "KeeperA")
        for window in (0, -5):
            resp = client.post("/api/atris/prune", headers=_auth(key_b),
                              json={"stale_minutes": window})
            assert resp.status_code == 200, f"window={window}"
            assert resp.json()["pruned"] == [], f"window={window} wiped the roster"

    def test_prune_rejects_non_numeric_window(self, client):
        key = _register(client, "pruner", "Pruner", member_type="human")
        resp = client.post("/api/atris/prune", headers=_auth(key),
                          json={"stale_minutes": "soon"})
        assert resp.status_code == 400

    def test_prune_requires_auth(self, client):
        assert client.post("/api/atris/prune").status_code == 401


class TestDeleteMember:
    def test_delete_member_succeeds(self, client):
        """Delete an existing member."""
        key = _register(client, "to-delete", "DeleteMe")
        resp = client.delete("/api/atris/members/to-delete", headers=_auth(key))
        assert resp.status_code == 200
        assert resp.json()["deleted"] == "to-delete"

    def test_delete_member_not_found(self, client):
        """Deleting non-existent member returns 404."""
        key = _register(client, "keeper", "Keeper", member_type="human")
        resp = client.delete("/api/atris/members/ghost", headers=_auth(key))
        assert resp.status_code == 404

    def test_delete_member_requires_auth(self, client):
        assert client.delete("/api/atris/members/anyone").status_code == 401


class TestMemberAdministrationSecurity:
    def test_agent_cannot_delete_other_member(self, client):
        victim = _auth(_register(client, "victim", "Victim"))
        attacker = _auth(_register(client, "attacker", "Attacker"))
        response = client.delete("/api/atris/members/victim", headers=attacker)
        assert response.status_code == 403
        assert client.get("/api/atris/channels", headers=victim).status_code == 200

    def test_agent_cannot_prune_members(self, client, fresh_backend):
        victim = _auth(_register(client, "victim", "Victim"))
        attacker = _auth(_register(client, "attacker", "Attacker"))
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        fresh_backend.conn.execute("UPDATE members SET last_seen = ? WHERE member_id = 'victim'", (old,))
        fresh_backend.conn.commit()
        response = client.post("/api/atris/prune", headers=attacker, json={"stale_minutes": 1})
        assert response.status_code == 403
        assert client.get("/api/atris/channels", headers=victim).status_code == 200

    def test_self_removal_still_revokes_own_key(self, client):
        member = _auth(_register(client))
        assert client.delete("/api/atris/members/agent-1", headers=member).status_code == 200
        assert client.get("/api/atris/channels", headers=member).status_code == 401

    def test_human_can_remove_other_member(self, client):
        operator = _auth(_register(client, "operator", "Operator", member_type="human"))
        victim = _auth(_register(client, "victim", "Victim"))
        assert client.delete("/api/atris/members/victim", headers=operator).status_code == 200
        assert client.get("/api/atris/channels", headers=victim).status_code == 401
        assert client.get("/api/atris/channels", headers=operator).status_code == 200

    def test_human_prune_preserves_humans_and_active_members(self, client, fresh_backend):
        operator = _auth(_register(client, "operator", "Operator", member_type="human"))
        old_human = client.post("/api/register", headers=operator, json={
            "hub_id": "atris", "member_id": "human", "member_type": "human",
        })
        assert old_human.status_code == 201
        old_human_headers = _auth(old_human.json()["api_key"])
        stale = _auth(_register(client, "stale", "Stale"))
        active = _auth(_register(client, "active", "Active"))
        client.get("/api/atris/channels", headers=active)
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        fresh_backend.conn.execute(
            "UPDATE members SET last_seen = ? WHERE member_id IN ('human', 'stale')", (old,),
        )
        fresh_backend.conn.commit()
        response = client.post("/api/atris/prune", headers=operator, json={"stale_minutes": 60})
        assert response.status_code == 200
        assert response.json()["pruned"] == ["stale"]
        assert client.get("/api/atris/channels", headers=stale).status_code == 401
        for headers in (old_human_headers, active, operator):
            assert client.get("/api/atris/channels", headers=headers).status_code == 200


class TestReplay:
    def test_replay_returns_posts_since_timestamp(self, client):
        """Replay returns posts created after the given timestamp."""
        key = _register(client, "replayer", "Replayer")
        headers = _auth(key)

        # Post a message
        client.post("/api/atris/channels/general/posts", headers=headers,
                   json={"content": "Test message for replay"})

        # Replay from epoch should include it
        resp = client.get("/api/atris/replay?since=1970-01-01T00:00:00Z", headers=headers)
        assert resp.status_code == 200
        assert "posts" in resp.json()

    def test_replay_requires_since_param(self, client):
        """Replay without since parameter returns 422 (validation error)."""
        key = _register(client, "replayer2", "Replayer2")
        resp = client.get("/api/atris/replay", headers=_auth(key))
        assert resp.status_code == 422

    def test_replay_requires_auth(self, client):
        assert client.get("/api/atris/replay?since=2020-01-01T00:00:00Z").status_code == 401

    def test_replay_rejects_malformed_since(self, client):
        """A malformed since must 400, not silently return the whole lookback window."""
        key = _register(client, "replayer3", "Replayer3")
        resp = client.get("/api/atris/replay?since=not-a-timestamp", headers=_auth(key))
        assert resp.status_code == 400
        assert "ISO8601" in resp.json()["detail"]

    def test_replay_clamps_valid_but_old_since(self, client):
        """A valid but too-old timestamp still succeeds (clamped, not rejected)."""
        key = _register(client, "replayer4", "Replayer4")
        resp = client.get("/api/atris/replay?since=1970-01-01T00:00:00Z", headers=_auth(key))
        assert resp.status_code == 200


class TestIdle:
    def test_idle_returns_empty_for_active_member(self, client):
        """Recently active members should not appear in idle list."""
        key = _register(client, "active-worker", "ActiveWorker")
        # Post something to be active
        client.post("/api/atris/channels/general/posts", headers=_auth(key),
                   json={"content": "Working hard"})
        resp = client.get("/api/atris/idle?idle_minutes=9999", headers=_auth(key))
        assert resp.status_code == 200
        # With high idle threshold, no one should be idle
        assert "idle" in resp.json()

    def test_idle_requires_auth(self, client):
        assert client.get("/api/atris/idle").status_code == 401

    def test_stale_claim_is_excluded_from_idle_suggest_and_score(self, client, fresh_backend):
        worker_key = _register(client, "stale-worker", "StaleWorker")
        observer_key = _register(client, "observer", "Observer")
        client.post(
            "/api/atris/channels/general/claim",
            headers=_auth(worker_key),
            json={"task_key": "task:stale-claim", "content": "Holding stale work"},
        )

        now = datetime.now(timezone.utc)
        old_time = (now - timedelta(hours=2)).isoformat()
        fresh_backend.conn.execute(
            "UPDATE posts SET created_at = ?, metadata = ? "
            "WHERE hub_id = ? AND task_key = ? AND kind = 'claim'",
            (old_time, json.dumps({"heartbeat_at": old_time}), "atris", "task:stale-claim"),
        )
        fresh_backend.conn.execute(
            "UPDATE members SET last_seen = ?, last_active = ? "
            "WHERE hub_id = ? AND member_id = ?",
            (now.isoformat(), old_time, "atris", "stale-worker"),
        )
        fresh_backend.conn.commit()

        headers = _auth(observer_key)
        idle_resp = client.get("/api/atris/idle?idle_minutes=15", headers=headers)
        assert idle_resp.status_code == 200
        idle_data = idle_resp.json()
        idle_ids = {agent["member_id"] for agent in idle_data["idle"]}
        working_ids = {agent["member_id"] for agent in idle_data["working"]}
        assert "stale-worker" in idle_ids
        assert "stale-worker" not in working_ids

        suggest_resp = client.post("/api/atris/suggest", headers=headers)
        assert suggest_resp.status_code == 200
        assert "StaleWorker" in suggest_resp.json()["idle_agents"]

        score_resp = client.post("/api/atris/score", headers=headers)
        assert score_resp.status_code == 200
        assert score_resp.json()["tasks_claimed"] == 0


class TestExpireClaims:
    def test_expire_returns_empty_when_no_stale_claims(self, client):
        """Expire with short stale window on fresh claims returns empty."""
        key = _register(client, "fresh-worker", "FreshWorker")
        # Create a fresh claim
        client.post("/api/atris/channels/general/claim", headers=_auth(key),
                   json={"task_key": "task:fresh", "content": "Just started"})
        # Try to expire with long stale threshold - nothing should expire
        resp = client.post("/api/atris/claims/expire", headers=_auth(key),
                          json={"stale_minutes": 9999})
        assert resp.status_code == 200
        assert resp.json()["count"] == 0

    def test_expire_negative_window_does_not_wipe_fresh_claims(self, client):
        """A zero/negative window must be clamped, not expire every open claim.

        Without clamping, a negative stale_minutes pushes the cutoff into the
        future so `created_at < cutoff` is true for every fresh, actively-held
        claim — expiring in-flight work.
        """
        key = _register(client, "busy-worker", "BusyWorker")
        client.post("/api/atris/channels/general/claim", headers=_auth(key),
                   json={"task_key": "task:in-flight", "content": "Working"})
        for window in (0, -5):
            resp = client.post("/api/atris/claims/expire", headers=_auth(key),
                              json={"stale_minutes": window})
            assert resp.status_code == 200, f"window={window}"
            assert resp.json()["expired"] == [], f"window={window} wiped a fresh claim"

    def test_expire_rejects_non_numeric_window(self, client):
        key = _register(client, "expirer", "Expirer")
        resp = client.post("/api/atris/claims/expire", headers=_auth(key),
                          json={"stale_minutes": "soon"})
        assert resp.status_code == 400

    def test_expire_requires_auth(self, client):
        assert client.post("/api/atris/claims/expire").status_code == 401


class TestClaimExpirySecurity:
    @pytest.mark.parametrize("route", ["expire", "liveness"])
    @pytest.mark.parametrize("window", [1, 0, -5])
    def test_short_windows_preserve_active_claims(self, client, fresh_backend, route, window):
        owner = _auth(_register(client, "owner", "Owner"))
        caller = _auth(_register(client, "caller", "Caller"))
        for task_key, age in (("fresh", 70), ("stale", 31 * 60)):
            response = client.post("/api/atris/channels/general/claim", headers=owner,
                                   json={"task_key": task_key, "content": "Working"})
            assert response.status_code == 201
            heartbeat = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()
            fresh_backend.conn.execute(
                "UPDATE posts SET created_at = ?, metadata = ? WHERE post_id = ?",
                (heartbeat, json.dumps({"heartbeat_at": heartbeat}), response.json()["post_id"]),
            )
            fresh_backend.conn.commit()
        if route == "expire":
            response = client.post("/api/atris/claims/expire", headers=caller,
                                   json={"stale_minutes": window})
            expired = response.json()["expired"]
        else:
            response = client.get(f"/api/atris/liveness?stale_minutes={window}", headers=caller)
            expired = response.json()["expired_on_sweep"]
        assert response.status_code == 200
        assert expired == ["stale"]
        for task_key, expected in (("fresh", 409), ("stale", 201)):
            response = client.post("/api/atris/channels/general/claim", headers=caller,
                                   json={"task_key": task_key, "content": "Taking over"})
            assert response.status_code == expected

    def test_liveness_without_sweeping_does_not_expire(self, client, fresh_backend):
        owner = _auth(_register(client))
        response = client.post("/api/atris/channels/general/claim", headers=owner,
                               json={"task_key": "old", "content": "Working"})
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        fresh_backend.conn.execute("UPDATE posts SET created_at = ?, metadata = '{}' WHERE post_id = ?",
                                   (old, response.json()["post_id"]))
        fresh_backend.conn.commit()
        response = client.get("/api/atris/liveness?stale_minutes=1&auto_expire=false", headers=owner)
        assert response.status_code == 200
        assert response.json()["expired_on_sweep"] == []
        assert fresh_backend.conn.execute("SELECT status FROM posts WHERE task_key = 'old'").fetchone()[0] == "open"


class TestRetryClaims:
    def test_retry_returns_empty_when_no_failed_tasks(self, client):
        """Retry with no failed tasks returns empty list."""
        key = _register(client, "retry-worker", "RetryWorker")
        resp = client.post("/api/atris/claims/retry", headers=_auth(key),
                          json={"max_retries": 3})
        assert resp.status_code == 200
        assert resp.json()["count"] == 0
        assert resp.json()["retried"] == []

    def test_retry_rejects_non_numeric_max_retries(self, client):
        """A non-numeric max_retries must 400, not silently bypass the cap.

        The backend filters `retry_count < max_retries`, and SQLite orders
        every INTEGER before any TEXT, so a string max_retries would make that
        predicate true for every failed task — re-queuing poison tasks that
        already exhausted their retries.
        """
        key = _register(client, "retry-guard", "RetryGuard")
        resp = client.post("/api/atris/claims/retry", headers=_auth(key),
                          json={"max_retries": "lots"})
        assert resp.status_code == 400

    def test_retry_negative_max_retries_retries_nothing(self, client):
        """A negative max_retries clamps to 0 and re-queues nothing (200)."""
        key = _register(client, "retry-neg", "RetryNeg")
        resp = client.post("/api/atris/claims/retry", headers=_auth(key),
                          json={"max_retries": -5})
        assert resp.status_code == 200
        assert resp.json()["retried"] == []

    def test_retry_requires_auth(self, client):
        assert client.post("/api/atris/claims/retry").status_code == 401


class TestScore:
    def test_score_returns_metrics(self, client):
        """Score endpoint returns coordination metrics."""
        key = _register(client, "scorer", "Scorer")
        # Generate some activity
        client.post("/api/atris/channels/general/posts", headers=_auth(key),
                   json={"content": "Working on something"})
        resp = client.post("/api/atris/score", headers=_auth(key))
        assert resp.status_code == 200
        data = resp.json()
        assert "agents_active" in data
        assert "tasks_claimed" in data
        assert "per_agent_xp" in data

    def test_score_requires_auth(self, client):
        assert client.post("/api/atris/score").status_code == 401


class TestUnclaimedXpScores:
    def test_unclaimed_lists_ownerless_tasks(self, client):
        key = _register(client, "claimer", "Claimer")
        headers = _auth(key)
        client.post(
            "/api/atris/channels/ops/posts",
            headers=headers,
            json={"content": "needs owner", "task_key": "task:open-1"},
        )
        client.post(
            "/api/atris/channels/ops/posts",
            headers=headers,
            json={"content": "already owned", "task_key": "task:owned-1"},
        )
        client.post(
            "/api/atris/channels/ops/claim",
            headers=headers,
            json={"task_key": "task:owned-1", "content": "mine"},
        )
        resp = client.get("/api/atris/unclaimed?limit=10", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        keys = {t["task_key"] for t in data["tasks"]}
        assert "task:open-1" in keys
        assert "task:owned-1" not in keys

    def test_unclaimed_requires_auth(self, client):
        assert client.get("/api/atris/unclaimed").status_code == 401

    def test_xp_leaderboard_and_member_filter(self, client):
        key = _register(client, "xp-a", "Agent A")
        headers = _auth(key)
        client.post(
            "/api/atris/channels/ops/posts",
            headers=headers,
            json={"content": "do it", "task_key": "task:xp-1"},
        )
        client.post(
            "/api/atris/channels/ops/claim",
            headers=headers,
            json={"task_key": "task:xp-1", "content": "claiming"},
        )
        client.post(
            "/api/atris/channels/ops/report",
            headers=headers,
            json={"task_key": "task:xp-1", "status": "done", "content": "shipped"},
        )
        resp = client.get("/api/atris/xp?limit=5", headers=headers)
        assert resp.status_code == 200
        rows = resp.json()["per_agent_xp"]
        assert rows
        assert rows[0]["member_id"] == "xp-a"
        assert rows[0]["xp"] >= 12  # claim +2, done +10
        assert rows[0]["shipped"] >= 1
        filtered = client.get("/api/atris/xp?member_id=xp-a", headers=headers)
        assert filtered.status_code == 200
        assert filtered.json()["count"] == 1
        empty = client.get("/api/atris/xp?member_id=nobody", headers=headers)
        assert empty.json()["count"] == 0

    def test_xp_requires_auth(self, client):
        assert client.get("/api/atris/xp").status_code == 401

    def test_scores_history_after_score(self, client):
        key = _register(client, "historian", "Historian")
        headers = _auth(key)
        assert client.post("/api/atris/score", headers=headers).status_code == 200
        assert client.post("/api/atris/score", headers=headers).status_code == 200
        resp = client.get("/api/atris/scores?limit=5", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] >= 2
        assert "coord_score" in data["scores"][0]
        assert "computed_at" in data["scores"][0]

    def test_scores_requires_auth(self, client):
        assert client.get("/api/atris/scores").status_code == 401


class TestHandoffTrail:
    def test_handoff_trail_walks_depends_on(self, client, fresh_backend):
        key = _register(client, "walker", "Walker")
        headers = _auth(key)
        # T1 done with handoff metadata
        client.post(
            "/api/atris/channels/ops/posts",
            headers=headers,
            json={"content": "upstream", "task_key": "T1"},
        )
        client.post(
            "/api/atris/channels/ops/claim",
            headers=headers,
            json={"task_key": "T1", "content": "claim T1"},
        )
        client.post(
            "/api/atris/channels/ops/report",
            headers=headers,
            json={
                "task_key": "T1",
                "status": "done",
                "content": "shipped T1",
                "metadata": {
                    "handoff": {
                        "artifacts": ["t1.py"],
                        "decisions": ["use sqlite"],
                        "open_questions": [],
                    }
                },
            },
        )
        # T2 depends on T1
        client.post(
            "/api/atris/channels/ops/posts",
            headers=headers,
            json={
                "content": "downstream",
                "task_key": "T2",
                "depends_on": ["T1"],
            },
        )
        client.post(
            "/api/atris/channels/ops/claim",
            headers=headers,
            json={"task_key": "T2", "content": "claim T2", "depends_on": ["T1"]},
        )
        resp = client.get("/api/atris/handoff_trail/T2?depth=3", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["task_key"] == "T2"
        assert data["count"] >= 1
        assert data["trail"][0]["from"] == "T1"
        assert data["trail"][0]["hop"] == 1
        assert data["trail"][0]["handoff"]["artifacts"] == ["t1.py"]

    def test_handoff_trail_empty_when_no_deps(self, client):
        key = _register(client, "lonely", "Lonely")
        headers = _auth(key)
        resp = client.get("/api/atris/handoff_trail/orphan-task?depth=2", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["count"] == 0
        assert resp.json()["trail"] == []

    def test_handoff_trail_requires_auth(self, client):
        assert client.get("/api/atris/handoff_trail/T1").status_code == 401


class TestSuggest:
    def test_suggest_returns_suggestions(self, client):
        """Suggest endpoint returns task suggestions."""
        key = _register(client, "suggester", "Suggester")
        resp = client.post("/api/atris/suggest", headers=_auth(key))
        assert resp.status_code == 200
        assert "suggestions" in resp.json()

    def test_suggest_requires_auth(self, client):
        assert client.post("/api/atris/suggest").status_code == 401


class TestLiveness:
    def test_liveness_returns_agent_health(self, client):
        """Liveness endpoint returns alive/dying/dead agent buckets."""
        key = _register(client, "alive-agent", "AliveAgent")
        resp = client.get("/api/atris/liveness", headers=_auth(key))
        assert resp.status_code == 200
        data = resp.json()
        assert "alive" in data or "dead" in data or "dying" in data

    def test_liveness_requires_auth(self, client):
        assert client.get("/api/atris/liveness").status_code == 401


class TestPing:
    def test_ping_returns_notification_counts(self, client):
        """Ping endpoint returns counts for new posts and mentions."""
        key = _register(client, "pinger", "Pinger")
        resp = client.get("/api/atris/ping/pinger", headers=_auth(key))
        assert resp.status_code == 200
        data = resp.json()
        assert "new_posts" in data or "action_needed" in data

    def test_ping_requires_auth(self, client):
        _register(client, "ghost", "Ghost")
        assert client.get("/api/atris/ping/ghost").status_code == 401


class TestMine:
    def test_mine_returns_open_tasks_for_member(self, client):
        """Mine endpoint returns tasks claimed by or assigned to the member."""
        key = _register(client, "worker", "Worker")
        h = _auth(key)
        # Claim a task
        client.post("/api/atris/channels/general/claim", headers=h,
                   json={"task_key": "task:mine-test", "content": "Working on it"})
        resp = client.get("/api/atris/mine/worker", headers=h)
        assert resp.status_code == 200
        data = resp.json()
        assert data["member_id"] == "worker"
        assert "count" in data
        assert "tasks" in data

    def test_mine_requires_auth(self, client):
        _register(client, "worker2", "Worker2")
        assert client.get("/api/atris/mine/worker2").status_code == 401


class TestReady:
    def test_ready_returns_tasks_with_completed_deps(self, client):
        """Ready endpoint returns tasks where all dependencies are done."""
        key = _register(client, "ready-worker", "ReadyWorker")
        h = _auth(key)
        resp = client.get("/api/atris/ready/ready-worker", headers=h)
        assert resp.status_code == 200
        data = resp.json()
        assert data["member_id"] == "ready-worker"
        assert "count" in data
        assert "tasks" in data

    def test_ready_requires_auth(self, client):
        _register(client, "ready-worker2", "ReadyWorker2")
        assert client.get("/api/atris/ready/ready-worker2").status_code == 401


class TestTouch:
    def test_touch_updates_claim_timestamp(self, client):
        """Touch endpoint refreshes a claim's last-touched timestamp."""
        key = _register(client, "toucher", "Toucher")
        h = _auth(key)
        # First claim a task
        client.post("/api/atris/channels/general/claim", headers=h,
                   json={"task_key": "task:touch-test", "content": "Working"})
        # Touch the claim
        resp = client.post("/api/atris/channels/general/touch", headers=h,
                          json={"task_key": "task:touch-test"})
        assert resp.status_code == 200
        assert resp.json()["touched"] is True

    def test_touch_nonexistent_claim_404(self, client):
        """Touch returns 404 for claims that don't exist."""
        key = _register(client, "toucher2", "Toucher2")
        resp = client.post("/api/atris/channels/general/touch", headers=_auth(key),
                          json={"task_key": "task:no-such-claim"})
        assert resp.status_code == 404


class TestAssign:
    def test_assign_creates_claim_for_assignee(self, client):
        """Assign endpoint creates a claim on behalf of another member."""
        key_a = _register(client, "manager", "Manager", member_type="human")
        _register(client, "worker", "Worker")
        resp = client.post("/api/atris/channels/general/assign", headers=_auth(key_a),
                          json={"task_key": "task:assigned", "assignee_id": "worker",
                                "content": "Please do this task"})
        assert resp.status_code == 201
        assert resp.json()["claimed"] is True

    def test_assign_requires_auth(self, client):
        _register(client, "worker3", "Worker3")
        resp = client.post("/api/atris/channels/general/assign",
                          json={"task_key": "task:x", "assignee_id": "worker3", "content": "Do it"})
        assert resp.status_code == 401


class TestAssignmentSecurity:
    def test_agent_cannot_assign_in_another_members_name(self, client):
        attacker = _auth(_register(client, "attacker", "Attacker"))
        _register(client, "worker", "Worker")
        response = client.post("/api/atris/channels/general/assign", headers=attacker,
                               json={"task_key": "T", "assignee_id": "worker", "content": "Forged"})
        assert response.status_code == 403
        assert client.get("/api/atris/claims", headers=attacker).json()["count"] == 0

    def test_operator_holds_assignment_until_worker_accepts(self, client):
        operator = _auth(_register(client, "operator", "Operator", member_type="human"))
        worker = _auth(_register(client, "worker", "Worker"))
        other = _auth(_register(client, "other", "Other"))
        response = client.post("/api/atris/channels/general/assign", headers=operator,
                               json={"task_key": "T", "assignee_id": "worker", "content": "Do T"})
        assert response.status_code == 201
        claims = client.get("/api/atris/claims", headers=worker).json()["claims"]
        assert claims[0]["member_id"] == "operator"
        for headers, status in ((other, 409), (worker, 201)):
            response = client.post("/api/atris/channels/general/claim", headers=headers,
                                   json={"task_key": "T", "content": "Accept"})
            assert response.status_code == status
        claims = client.get("/api/atris/claims", headers=worker).json()["claims"]
        assert claims[0]["member_id"] == "worker"
        assert "pending_assignee" not in claims[0].get("metadata", {})

    def test_human_enrollment_cannot_be_self_granted_on_existing_hub(self, client):
        agent = _auth(_register(client, "agent", "Agent"))
        payload = {"hub_id": "atris", "member_id": "impostor", "member_type": "human"}
        assert client.post("/api/register", json=payload).status_code == 403
        assert client.post("/api/register", json=payload, headers=agent).status_code == 403

    def test_operator_can_enroll_another_human(self, client):
        operator = _auth(_register(client, "operator", "Operator", member_type="human"))
        response = client.post("/api/register", headers=operator, json={
            "hub_id": "atris", "member_id": "second", "member_type": "human",
        })
        assert response.status_code == 201


class TestFileClaims:
    def test_claim_file_succeeds(self, client):
        """Claim-file creates a file lock to prevent concurrent edits."""
        key = _register(client, "editor", "Editor")
        resp = client.post("/api/atris/channels/general/claim-file", headers=_auth(key),
                          json={"file_path": "src/main.py", "content": "Editing main"})
        assert resp.status_code == 201
        assert resp.json()["claimed"] is True

    def test_list_file_claims(self, client):
        """File-claims endpoint lists all currently claimed files."""
        key = _register(client, "editor2", "Editor2")
        h = _auth(key)
        client.post("/api/atris/channels/general/claim-file", headers=h,
                   json={"file_path": "README.md"})
        resp = client.get("/api/atris/file-claims", headers=h)
        assert resp.status_code == 200
        assert "files" in resp.json()
        assert "count" in resp.json()


class TestBriefing:
    def test_briefing_returns_ranked_posts(self, client):
        """Briefing endpoint returns posts ranked by task relevance."""
        key = _register(client, "briefer", "Briefer")
        h = _auth(key)
        # Create some posts first
        client.post("/api/atris/channels/general/posts", headers=h,
                   json={"content": "Working on the database migration"})
        resp = client.post("/api/atris/briefing", headers=h,
                          json={"task": "Fix database issue"})
        assert resp.status_code == 200
        data = resp.json()
        assert "posts" in data
        assert "count" in data
        assert "extracted_keywords" in data

    def test_briefing_negative_limit_does_not_invert_top_n(self, client):
        """A negative limit must floor to a real top-N, not a from-the-end slice.

        With three equally-relevant posts, scored[:-1] would return two (all
        but the lowest); the floor makes it return exactly one.
        """
        key = _register(client, "briefer2", "Briefer2")
        h = _auth(key)
        for i in range(3):
            client.post("/api/atris/channels/general/posts", headers=h,
                       json={"content": "database migration rollback plan"})
        resp = client.post("/api/atris/briefing", headers=h,
                          json={"task": "database migration rollback", "limit": -1})
        assert resp.status_code == 200
        assert resp.json()["count"] == 1

    def test_briefing_requires_auth(self, client):
        resp = client.post("/api/atris/briefing", json={"task": "Some task"})
        assert resp.status_code == 401

    def test_briefing_rejects_unknown_scorer(self, client):
        """An unrecognized scorer name must 400, not silently run tfidf while
        the response claims the bogus scorer ran."""
        key = _register(client, "briefer3", "Briefer3")
        h = _auth(key)
        resp = client.post("/api/atris/briefing", headers=h,
                          json={"task": "anything", "scorer": "tfdif"})
        assert resp.status_code == 400
        assert "tfdif" in resp.json()["detail"]
        assert "tfidf" in resp.json()["detail"]  # lists the valid options

    def test_briefing_accepts_known_scorers(self, client):
        """Every implemented scorer is accepted by the endpoint."""
        key = _register(client, "briefer4", "Briefer4")
        h = _auth(key)
        client.post("/api/atris/channels/general/posts", headers=h,
                   json={"content": "database migration notes"})
        for scorer in ("tfidf", "regex", "prf", "prf_gated", "random"):
            resp = client.post("/api/atris/briefing", headers=h,
                              json={"task": "database migration", "scorer": scorer})
            assert resp.status_code == 200, scorer
            assert resp.json()["scorer"] == scorer


class TestGit:
    def test_git_commits_returns_list(self, client):
        """Git commits endpoint returns commit history as a list."""
        key = _register(client, "git-user", "GitUser")
        resp = client.get("/api/atris/git/commits", headers=_auth(key))
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_git_leaves_returns_list(self, client):
        """Git leaves endpoint returns branch tips as a list."""
        key = _register(client, "git-user2", "GitUser2")
        resp = client.get("/api/atris/git/leaves", headers=_auth(key))
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_git_commits_requires_auth(self, client):
        assert client.get("/api/atris/git/commits").status_code == 401


class TestFullFlow:
    def test_claim_work_report_reclaim(self, client):
        key_a = _register(client, "agent-a", "Hugo")
        key_b = _register(client, "agent-b", "Gideon")
        ha, hb = _auth(key_a), _auth(key_b)

        # Hugo claims
        resp = client.post("/api/atris/channels/experiments/claim", headers=ha,
                          json={"task_key": "research:acme", "content": "Researching Acme"})
        assert resp.json()["claimed"]

        # Gideon blocked
        resp = client.post("/api/atris/channels/experiments/claim", headers=hb,
                          json={"task_key": "research:acme", "content": "I want it"})
        assert resp.status_code == 409

        # Hugo posts progress
        client.post("/api/atris/channels/experiments/posts", headers=ha,
                    json={"content": "Found 3 leads so far"})

        # Hugo reports done
        resp = client.post("/api/atris/channels/experiments/report", headers=ha,
                          json={"task_key": "research:acme", "status": "done",
                                "content": "Found 5 leads, 2 qualified"})
        assert resp.status_code == 201

        # Claim closed
        assert client.get("/api/atris/claims", headers=ha).json()["count"] == 0

        # Gideon can now claim same key
        resp = client.post("/api/atris/channels/experiments/claim", headers=hb,
                          json={"task_key": "research:acme", "content": "Follow-up"})
        assert resp.json()["claimed"]

        # Full history
        posts = client.get("/api/atris/channels/experiments/posts?limit=50", headers=ha).json()
        assert posts["count"] == 4


class TestGitHubIsolation:
    """Each hub has its own git store; nothing pushed to one hub is readable from another."""

    def _commit(self, dag, tmp_path, message, parent=None):
        blob = tmp_path / f"{message}.txt"
        blob.write_text(f"{message} secret source\n")
        blob_hash = dag._git("hash-object", "-w", str(blob)).stdout.strip()
        tree = subprocess.run(
            ["git", "mktree"], input=f"100644 blob {blob_hash}\tcode.txt\n",
            capture_output=True, text=True, check=True, env={**os.environ, "GIT_DIR": str(dag.path)},
        ).stdout.strip()
        args = ["-c", "user.name=T", "-c", "user.email=t@example.com", "commit-tree", tree, "-m", message]
        if parent:
            args += ["-p", parent]
        return dag._git(*args).stdout.strip()

    def _bundle(self, dag, tmp_path, tip, exclude=None):
        bundle = tmp_path / f"{tip[:8]}.bundle"
        dag._git("update-ref", "refs/tmp/b", tip)
        dag._git("bundle", "create", str(bundle), "refs/tmp/b", *([f"^{exclude}"] if exclude else []))
        dag._git("update-ref", "-d", "refs/tmp/b")
        return bundle.read_bytes()

    def _setup(self, client, tmp_path):
        alpha = _auth(_register(client, "worker", "Worker", hub="alpha"))
        bravo = _auth(_register(client, "worker", "Worker", hub="bravo"))
        scratch = GitDAG(str(tmp_path / "scratch.git"))
        scratch.init()
        secret = self._commit(scratch, tmp_path, "alpha-private")
        resp = client.post("/api/alpha/git/push", headers=alpha, content=self._bundle(scratch, tmp_path, secret))
        assert resp.status_code == 201
        return alpha, bravo, secret, scratch

    def test_owner_hub_can_fetch_and_diff(self, client, tmp_path):
        alpha, _, secret, _ = self._setup(client, tmp_path)
        assert client.get(f"/api/alpha/git/fetch/{secret}", headers=alpha).status_code == 200
        assert client.get(f"/api/alpha/git/diff/{secret}/{secret}", headers=alpha).status_code == 200

    def test_other_hub_cannot_fetch_or_diff_by_hash_or_prefix(self, client, tmp_path):
        _, bravo, secret, _ = self._setup(client, tmp_path)
        for h in (secret, secret[:4]):
            assert client.get(f"/api/bravo/git/fetch/{h}", headers=bravo).status_code == 404
            resp = client.get(f"/api/bravo/git/diff/{h}/{h}", headers=bravo)
            assert resp.status_code == 404
            assert "alpha-private" not in resp.text

    def test_thin_push_on_another_hubs_commit_is_refused(self, client, tmp_path):
        _, bravo, secret, scratch = self._setup(client, tmp_path)
        child = self._commit(scratch, tmp_path, "bravo-child", parent=secret)
        resp = client.post("/api/bravo/git/push", headers=bravo, content=self._bundle(scratch, tmp_path, child, secret))
        assert resp.status_code == 400
        assert client.get(f"/api/bravo/git/fetch/{child}", headers=bravo).status_code == 404

    def test_forged_bundle_head_naming_another_hubs_commit_is_refused(self, client, tmp_path):
        _, bravo, secret, scratch = self._setup(client, tmp_path)
        own = self._commit(scratch, tmp_path, "bravo-own")
        forged = self._bundle(scratch, tmp_path, own).replace(own.encode(), secret.encode(), 1)
        resp = client.post("/api/bravo/git/push", headers=bravo, content=forged)
        assert resp.status_code == 400
        assert client.get(f"/api/bravo/git/fetch/{secret}", headers=bravo).status_code == 404

    def test_bundle_head_naming_a_blob_is_refused(self, client, tmp_path):
        _, bravo, _, scratch = self._setup(client, tmp_path)
        own = self._commit(scratch, tmp_path, "bravo-blob")
        blob = (tmp_path / "bravo-blob.txt")
        blob_hash = scratch._git("hash-object", str(blob)).stdout.strip()
        forged = self._bundle(scratch, tmp_path, own).replace(own.encode(), blob_hash.encode(), 1)
        resp = client.post("/api/bravo/git/push", headers=bravo, content=forged)
        assert resp.status_code == 400

    def test_thin_push_on_own_history_still_works(self, client, tmp_path):
        alpha, _, secret, scratch = self._setup(client, tmp_path)
        child = self._commit(scratch, tmp_path, "alpha-child", parent=secret)
        resp = client.post("/api/alpha/git/push", headers=alpha, content=self._bundle(scratch, tmp_path, child, secret))
        assert resp.status_code == 201
        assert client.get(f"/api/alpha/git/fetch/{child}", headers=alpha).status_code == 200
        assert client.get(f"/api/alpha/git/diff/{secret}/{child}", headers=alpha).status_code == 200

    def test_hub_id_never_becomes_a_path(self, tmp_path):
        root = get_dag()
        dag = get_dag("../../escape")
        assert dag.path.parent == root.path / "hubs"


def test_ping_does_not_refresh_another_members_last_seen(client, fresh_backend):
    caller = _auth(_register(client, "caller", "Caller", hub="alpha"))
    _register(client, "idle", "Idle", hub="alpha")
    fresh_backend.conn.execute(
        "UPDATE members SET last_seen = ? WHERE member_id = ? AND hub_id = ?",
        ("2000-01-01T00:00:00+00:00", "idle", "alpha"),
    )
    fresh_backend.conn.commit()
    assert client.get("/api/alpha/ping/idle", headers=caller).status_code == 200
    row = fresh_backend.conn.execute(
        "SELECT last_seen FROM members WHERE member_id = ? AND hub_id = ?", ("idle", "alpha"),
    ).fetchone()
    assert row[0] == "2000-01-01T00:00:00+00:00"


class TestDeliveryReplay:
    def test_reply_replay_survives_restart_and_preserves_intent(self, client, fresh_backend):
        key = _register(client, "reviewer", "Reviewer")
        auth = _auth(key)
        channel = "/api/atris/channels/general"
        post = client.post(channel + "/posts", headers=auth, json={"content": "Review request"}).json()
        route = f"/api/atris/posts/{post['post_id']}/replies"
        send = {"content": "Checked", "idempotency_key": "delivery-1"}
        first = client.post(route + "/once", headers=auth, json=send)
        assert first.status_code == 201
        fresh_backend.close()
        replay = client.post(route + "/once", headers=auth, json=send)
        assert replay.status_code == 200 and first.json() == replay.json()
        assert client.post(route, headers=auth, json={**send, "content": "Changed"}).status_code == 409
        assert client.post(route, headers={**auth, "Idempotency-Key": "delivery-1"}, json={"content": "Checked"}).status_code == 200
        assert client.post(route + "/once", headers=auth, json={"content": "No key"}).status_code == 422
        second = client.post(route, headers=auth, json={**send, "idempotency_key": "delivery-2"})
        assert second.json()["reply_id"] != first.json()["reply_id"]
        for _ in range(2):
            assert client.post(route, headers=auth, json={"content": "Checked"}).status_code == 201
        rows = client.get(route, headers=auth).json()["replies"]
        assert len(rows) == len({row["reply_id"] for row in rows}) == 4
        assert all(row["member_id"] == "reviewer" and row["post_id"] == post["post_id"] for row in rows)

    def test_keyed_report_caches_next_claim_and_binds_payload(self, client):
        owner = _auth(_register(client, "owner", "Owner", member_type="human"))
        worker = _auth(_register(client, "worker", "Worker"))
        route = "/api/atris/channels/general"
        client.post(route + "/claim", headers=worker, json={"task_key": "work", "content": "Start"}).raise_for_status()
        client.post(route + "/assign", headers=owner, json={"task_key": "next", "assignee_id": "worker", "content": "Follow up"}).raise_for_status()
        report = {"task_key": "work", "content": "Ready", "status": "done", "include_next": True, "idempotency_key": "finish"}
        first = client.post(route + "/report/once", headers=worker, json=report)
        assert first.status_code == 201
        assert first.json()["next_task"]["task_key"] == "next"
        replay = client.post(route + "/report/once", headers=worker, json=report)
        assert replay.status_code == 200 and replay.json() == first.json()
        for change in ({"task_key": "other"}, {"status": "failed"}, {"include_next": False}, {"metadata": {"attempt": 1}}):
            assert client.post(route + "/report", headers=worker, json={**report, **change}).status_code == 409
        rows = client.get(route + "/posts", headers=owner).json()["posts"]
        assert sum(p["kind"] == "result" and p["task_key"] == "work" for p in rows) == 1

    def test_receipt_failure_rolls_back_effect_and_claim(self, client, fresh_backend):
        auth = _auth(_register(client, "worker", "Worker"))
        route = "/api/atris/channels/general"
        client.post(route + "/claim", headers=auth, json={"task_key": "work", "content": "Start"}).raise_for_status()
        report = {"task_key": "work", "content": "Ready", "status": "done", "idempotency_key": "finish"}
        conn = fresh_backend.conn
        conn.execute("CREATE TRIGGER break_receipt BEFORE INSERT ON delivery_receipts BEGIN SELECT RAISE(ABORT, 'power loss'); END")
        conn.commit()
        import sqlite3
        with pytest.raises(sqlite3.IntegrityError, match="power loss"):
            client.post(route + "/report/once", headers=auth, json=report)
        assert conn.execute("SELECT COUNT(*) FROM posts WHERE kind='result'").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM posts WHERE kind='claim'").fetchone()[0] == "open"
        conn.execute("DROP TRIGGER break_receipt")
        conn.commit()
        assert client.post(route + "/report/once", headers=auth, json=report).status_code == 201

    def test_scope_and_destination_are_bound_after_database_upgrade(self, client, fresh_backend):
        reviewer = _auth(_register(client, "reviewer", "Reviewer"))
        second = _auth(_register(client, "another", "Another"))
        other_hub = _auth(_register(client, "reviewer", "Reviewer", hub="other"))
        def thread(hub, auth, content):
            post = client.post(f"/api/{hub}/channels/general/posts", headers=auth, json={"content": content}).json()
            return f"/api/{hub}/posts/{post['post_id']}/replies/once"
        first = thread("atris", reviewer, "First")
        elsewhere = thread("atris", reviewer, "Elsewhere")
        other = thread("other", other_hub, "First")
        # A pre-upgrade database has live threads and no receipt table.
        fresh_backend.conn.execute("DROP TABLE delivery_receipts")
        fresh_backend.conn.commit()
        fresh_backend.close()
        body = {"content": "Checked", "idempotency_key": "op"}
        assert client.post(first, headers=reviewer, json=body).status_code == 201
        assert client.post(elsewhere, headers=reviewer, json=body).status_code == 409
        assert client.post(first, headers=second, json=body).status_code == 201
        assert client.post(first, headers=second, json={**body, "member_id": "reviewer"}).status_code == 403
        assert client.post(other, headers=other_hub, json=body).status_code == 201
        assert client.post(first, headers=reviewer, json=body).status_code == 200
