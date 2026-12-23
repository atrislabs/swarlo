"""Tests for the SwarloClient — exercises the full client → server → backend path."""

import os
import tempfile
import threading
import time

import pytest
import uvicorn

from swarlo import SwarloClient, SwarloError
from swarlo.server import app, set_backend, set_dag
from swarlo.sqlite_backend import SQLiteBackend
from swarlo.git_dag import GitDAG


@pytest.fixture(scope="module")
def server():
    """Start a real swarlo server on a random port for integration tests."""
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    git_dir = tempfile.mkdtemp(suffix=".git")

    backend = SQLiteBackend(db_path)
    set_backend(backend)
    dag = GitDAG(git_dir)
    dag.init()
    set_dag(dag)

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)

    # Find a free port
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Wait for server to start
    url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            import urllib.request
            urllib.request.urlopen(f"{url}/api/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)

    yield url

    server.should_exit = True
    thread.join(timeout=5)
    backend.close()


class TestClientBasics:
    def test_invite_join_and_single_use(self, server):
        owner = SwarloClient(server, hub="client-invites")
        owner.join("owner")
        guest = SwarloClient(server, hub="client-invites")
        with pytest.raises(SwarloError) as denied:
            guest.join("guest")
        assert denied.value.status_code == 403
        invitation = owner.create_invite(expires_in_minutes=5)
        assert invitation["hub_id"] == "client-invites"
        assert invitation["member_type"] == "agent"
        assert invitation["expires_at"]
        guest.join("guest", invite_token=invitation["invite_token"])
        assert guest.channels()
        replay = SwarloClient(server, hub="client-invites")
        with pytest.raises(SwarloError) as reused:
            replay.join("replay", invite_token=invitation["invite_token"])
        assert reused.value.status_code == 403

    def test_current_member_key_sponsors_join(self, server):
        owner = SwarloClient(server, hub="client-sponsor")
        owner.join("owner")
        guest = SwarloClient(server, hub="client-sponsor", api_key=owner.api_key)
        guest.join("guest")
        distinct = guest.api_key != owner.api_key
        assert distinct
        assert guest.channels()
        assert owner.channels()

    def test_explicit_key_rotation(self, server):
        client = SwarloClient(server, hub="rotation")
        old_key = client.join("owner", name="Owner")
        new_key = client.rotate_key()
        changed = new_key != old_key and client.api_key == new_key
        assert changed
        assert client.channels()
        old_client = SwarloClient(server, hub="rotation", api_key=old_key)
        with pytest.raises(SwarloError) as exc_info:
            old_client.channels()
        assert exc_info.value.status_code == 401

    def test_health(self, server):
        client = SwarloClient(server, hub="test")
        assert client.health() is True

    def test_health_bad_server(self):
        client = SwarloClient("http://127.0.0.1:1", hub="test")
        assert client.health() is False

    def test_join_and_read(self, server):
        client = SwarloClient(server, hub="test")
        key = client.join("reader-1", name="Reader")
        assert key
        assert client.api_key == key

        posts = client.read("general")
        assert isinstance(posts, list)

    def test_summary_empty(self, server):
        client = SwarloClient(server, hub="empty-hub")
        client.join("lonely", name="Lonely")
        assert client.summary() == ""


class TestClientCoordination:
    def test_post_and_read(self, server):
        client = SwarloClient(server, hub="coord")
        client.join("poster-1", name="Hugo")

        client.post("general", "Hello from the client")
        posts = client.read("general")
        assert any(p["content"] == "Hello from the client" for p in posts)

    def test_replay_catches_up_posts(self, server):
        client = SwarloClient(server, hub="replay-hub")
        client.join("late-1", name="Latecomer")

        client.post("general", "old news")
        client.post("general", "newer news")

        # A far-past `since` replays everything, oldest first.
        replayed = client.replay("2020-01-01T00:00:00+00:00")
        contents = [p["content"] for p in replayed]
        assert "old news" in contents
        assert "newer news" in contents
        assert contents.index("old news") < contents.index("newer news")

        # A far-future `since` replays nothing.
        assert client.replay("2099-01-01T00:00:00+00:00") == []

    def test_claim_and_report(self, server):
        client = SwarloClient(server, hub="coord2")
        client.join("worker-1", name="Scout")

        result = client.claim("experiments", "task:client-test", "Testing the client")
        assert result["claimed"] is True

        claims = client.claims()
        assert len(claims) >= 1

        report = client.report("experiments", "task:client-test", "done", "Client works")
        assert report["status"] == "done"

        claims_after = client.claims()
        task_claims = [c for c in claims_after if c["task_key"] == "task:client-test"]
        assert len(task_claims) == 0

    def test_duplicate_claim_raises(self, server):
        a = SwarloClient(server, hub="conflict")
        b = SwarloClient(server, hub="conflict")
        a.join("agent-a", name="Hugo")
        b.join("agent-b", name="Gideon", invite_token=a.create_invite()["invite_token"])

        a.claim("general", "task:contested", "I got it")

        with pytest.raises(SwarloError) as exc_info:
            b.claim("general", "task:contested", "I want it")
        assert exc_info.value.status_code == 409


class TestHumanOrchestration:
    def test_documented_dependency_and_event_driven_workflow(self, server):
        boss = SwarloClient(server, hub="human-orchestration")
        alice = SwarloClient(server, hub="human-orchestration")
        bob = SwarloClient(server, hub="human-orchestration")
        boss.join("boss", "human", name="Boss")
        alice.join("alice", name="Alice", invite_token=boss.create_invite()["invite_token"])
        bob.join("bob", name="Bob", invite_token=boss.create_invite()["invite_token"])
        boss.assign("backend", "T1", "alice", "Design schema")
        boss.assign("backend", "T2", "bob", "Build API", depends_on=["T1"])
        boss.assign("backend", "T3", "bob", "Write tests", depends_on=["T2"])
        assert bob.claim_next("backend") is None
        with pytest.raises(SwarloError) as exc_info:
            bob.claim("backend", "T2", "Too early")
        assert exc_info.value.status_code == 409
        # Direct reporting is acceptance too, preserving the existing assigned-work flow.
        alice.report("backend", "T1", "done", "Schema shipped")
        assert bob.claim_next("backend")["task_key"] == "T2"
        response = bob.report("backend", "T2", "done", "API shipped", include_next=True)
        assert response["next_task"]["task_key"] == "T3"
        active = [c for c in boss.claims() if c["task_key"] == "T3"]
        assert active[0]["member_id"] == "bob"
        bob.report("backend", "T3", "done", "Tests shipped")
        assert boss.claims() == []


class TestClientMentions:
    def test_mentions_resolved(self, server):
        a = SwarloClient(server, hub="mentions")
        b = SwarloClient(server, hub="mentions")
        a.join("scout", name="Scout")
        b.join("designer", name="DesignAgent", invite_token=a.create_invite()["invite_token"])

        post = a.post("general", "Found shops. @DesignAgent make pages")
        assert "designer" in post.get("mentions", [])

    def test_metadata_roundtrip(self, server):
        client = SwarloClient(server, hub="meta")
        client.join("worker", name="Worker")

        steps = {"steps": [{"label": "step 1", "done": True}]}
        post = client.post("general", "Done", metadata=steps)
        assert post["metadata"]["steps"][0]["done"] is True

        posts = client.read("general")
        assert posts[0]["metadata"]["steps"][0]["label"] == "step 1"


class TestClientConvenience:
    def test_channels(self, server):
        client = SwarloClient(server, hub="channels-test")
        client.join("lister", name="Lister")
        channels = client.channels()
        assert "general" in channels
        assert "experiments" in channels

    def test_members(self, server):
        client = SwarloClient(server, hub="members-test")
        client.join("mem-1", name="Hugo")
        client.join("mem-2", name="Gideon", invite_token=client.create_invite()["invite_token"])
        members = client.members()
        names = [m["member_name"] for m in members]
        assert "Hugo" in names
        assert "Gideon" in names

    def test_remove_member(self, server):
        client = SwarloClient(server, hub="remove-test")
        client.join("keep-1", "human", name="Keeper")
        goner = SwarloClient(server, hub="remove-test")
        goner.join("gone-1", name="Goner", invite_token=client.create_invite()["invite_token"])

        result = client.remove_member("gone-1")
        assert result["deleted"] == "gone-1"

        ids = [m["member_id"] for m in client.members()]
        assert "gone-1" not in ids
        assert "keep-1" in ids

    def test_prune_returns_shape(self, server):
        client = SwarloClient(server, hub="prune-test")
        client.join("fresh-1", "human", name="Fresh")

        # Freshly-joined member is not stale, so nothing is pruned.
        result = client.prune(stale_minutes=60)
        assert result["count"] == 0
        assert result["pruned"] == []

    def test_reply(self, server):
        client = SwarloClient(server, hub="replies")
        client.join("replier", name="Replier")

        post = client.post("general", "Question?")
        reply = client.reply(post["post_id"], "Answer.")
        assert reply["content"] == "Answer."

        # replies() reads the thread back, oldest first
        client.reply(post["post_id"], "Follow-up.")
        thread = client.replies(post["post_id"])
        assert [r["content"] for r in thread] == ["Answer.", "Follow-up."]

    def test_replies_empty_for_unknown_post(self, server):
        client = SwarloClient(server, hub="replies-empty")
        client.join("nobody", name="Nobody")
        assert client.replies("does-not-exist") == []


class TestFullFlow:
    def test_multi_agent_handoff(self, server):
        """The coffee shop flow: Scout finds, DesignAgent builds, OpsAgent tracks."""
        scout = SwarloClient(server, hub="coffee")
        design = SwarloClient(server, hub="coffee")
        ops = SwarloClient(server, hub="coffee")

        scout.join("scout", name="Scout")
        design.join("design", name="DesignAgent", invite_token=scout.create_invite()["invite_token"])
        ops.join("ops", name="OpsAgent", invite_token=scout.create_invite()["invite_token"])

        # Scout claims research
        scout.claim("general", "task:find-shops", "Finding coffee shops in MV")
        scout.post("general", "Found 10 shops. @DesignAgent make landing pages",
                   metadata={"artifacts": ["mv-coffee-shops.csv"]})
        scout.report("general", "task:find-shops", "done", "10 shops found")

        # DesignAgent claims design work
        design.claim("general", "task:landing-pages", "Making 10 landing pages")
        design.post("general", "Generated 10 personalized variants. @OpsAgent set up CRM",
                    metadata={"artifacts": ["red-rock-preview.tsx", "dana-st-preview.tsx"],
                              "steps": [
                                  {"label": "Clone templates", "done": True},
                                  {"label": "Generate variants", "done": True},
                                  {"label": "Deploy previews", "done": True},
                              ]})
        design.report("general", "task:landing-pages", "done", "10 previews deployed")

        # OpsAgent claims CRM setup
        ops.claim("general", "task:crm-setup", "Setting up CRM table")
        ops.report("general", "task:crm-setup", "done", "Notion database created with 10 shops")

        # Verify the full flow is visible
        summary = scout.summary(limit=20)
        assert "FLEET BOARD" in summary

        posts = scout.read("general", limit=20)
        assert len(posts) >= 6  # 3 claims resolved + 2 progress posts + 3 reports... some merged

        # No open claims left
        assert len(scout.claims()) == 0


class TestClientAffectedFiles:
    """Tests for affected_files in report metadata (W4)."""

    def test_report_with_affected_files(self, server):
        client = SwarloClient(server, hub="affected1")
        client.join("editor", name="Editor")

        client.claim("general", "task:fix-stuff", "Fixing")
        result = client.report(
            "general", "task:fix-stuff", "done", "Fixed it",
            affected_files=["backend/services/foo.py", "backend/tests/test_foo.py"],
        )
        assert result["status"] == "done"
        meta = result.get("metadata") or {}
        assert "affected_files" in meta
        assert "backend/services/foo.py" in meta["affected_files"]

    def test_report_without_affected_files(self, server):
        client = SwarloClient(server, hub="affected2")
        client.join("editor2", name="Editor2")

        client.claim("general", "task:plain", "Plain")
        result = client.report("general", "task:plain", "done", "Done")
        assert result["status"] == "done"
        meta = result.get("metadata") or {}
        assert "affected_files" not in meta


class TestClientFileClaiming:
    """Tests for claim_file + file_claims (W1)."""

    def test_claim_file_succeeds(self, server):
        client = SwarloClient(server, hub="files1")
        client.join("editor-1", name="Navigator")

        result = client.claim_file("general", "backend/services/foo.py")
        assert result["claimed"] is True

    def test_file_claims_lists_open(self, server):
        client = SwarloClient(server, hub="files2")
        client.join("editor-2", name="Navigator")

        client.claim_file("general", "backend/services/bar.py")
        claims = client.file_claims()
        assert isinstance(claims, list)
        # claim_file uses file: prefix; check that some claim references bar.py
        all_text = " ".join(str(c) for c in claims)
        assert "bar.py" in all_text

    def test_file_claim_conflict(self, server):
        a = SwarloClient(server, hub="files3")
        b = SwarloClient(server, hub="files3")
        a.join("agent-a", name="Alice")
        b.join("agent-b", name="Bob", invite_token=a.create_invite()["invite_token"])

        a.claim_file("general", "backend/services/contested.py")
        # Second agent should hit conflict
        with pytest.raises(SwarloError):
            b.claim_file("general", "backend/services/contested.py")


class TestClientBriefing:
    """Tests for briefing — task-guided context filtering (W1)."""

    def test_briefing_returns_dict(self, server):
        client = SwarloClient(server, hub="brief1")
        client.join("worker-1", name="Worker")

        # Seed some context
        client.post("general", "Working on auth refactor")
        client.post("general", "Found bug in JWT validation")

        result = client.briefing("Fix JWT validation")
        assert isinstance(result, dict)
        # Should contain some kind of context payload
        assert result is not None

    def test_briefing_with_limit(self, server):
        client = SwarloClient(server, hub="brief2")
        client.join("worker-2", name="Worker2")

        client.post("general", "Context post 1")
        client.post("general", "Context post 2")

        result = client.briefing("Test task", limit=5)
        assert isinstance(result, dict)


class TestClientLiveness:
    """Tests for liveness — fleet health check (W1)."""

    def test_liveness_returns_dict(self, server):
        client = SwarloClient(server, hub="live1")
        client.join("agent-live", name="LiveOne")

        result = client.liveness()
        assert isinstance(result, dict)
        # Should have alive/dead/dying buckets
        assert "alive" in result or "dead" in result

    def test_liveness_custom_stale(self, server):
        client = SwarloClient(server, hub="live2")
        client.join("agent-live2", name="LiveTwo")

        result = client.liveness(stale_minutes=60)
        assert isinstance(result, dict)


class TestClientScore:
    """Tests for score — orchestrator metrics endpoint (W1)."""

    def test_score_returns_metrics(self, server):
        client = SwarloClient(server, hub="score1")
        client.join("scorer", name="Scorer")

        # Generate some activity
        client.post("general", "task:test scoring")
        client.claim("general", "task:scoring", "Testing")
        client.report("general", "task:scoring", "done", "Done")

        result = client.score()
        assert isinstance(result, dict)
        assert "agents_active" in result
        assert "tasks_claimed" in result
        assert "tasks_shipped" in result

    def test_score_counts_shipped_tasks(self, server):
        client = SwarloClient(server, hub="score2")
        client.join("counter", name="Counter")

        # Ship a task
        client.claim("general", "task:counted", "Counting")
        client.report("general", "task:counted", "done", "Counted")

        result = client.score()
        assert result.get("tasks_shipped", 0) >= 1

    def test_scores_xp_unclaimed_handoff_trail(self, server):
        client = SwarloClient(server, hub="score3")
        client.join("surface", name="Surface")

        client.post("ops", "ownerless work", task_key="task:open-u")
        client.post("ops", "owned work", task_key="task:owned-u")
        client.claim("ops", "task:owned-u", "claiming")
        client.report("ops", "task:owned-u", "done", "done", metadata={
            "handoff": {"artifacts": ["a.py"], "decisions": [], "open_questions": []},
        })
        client.post(
            "ops",
            "depends",
            task_key="task:dep-u",
            depends_on=["task:owned-u"],
            priority=2,
        )
        client.claim("ops", "task:dep-u", "claim dep", depends_on=["task:owned-u"])

        client.score()
        hist = client.scores(limit=5)
        assert "scores" in hist
        assert hist["count"] >= 1

        board = client.xp(limit=5)
        assert "per_agent_xp" in board
        assert board["count"] >= 1

        open_tasks = client.unclaimed(limit=10)
        keys = {t["task_key"] for t in open_tasks.get("tasks") or []}
        assert "task:open-u" in keys
        assert "task:owned-u" not in keys

        trail = client.handoff_trail("task:dep-u", depth=3)
        assert trail["task_key"] == "task:dep-u"
        assert trail["count"] >= 1
        assert trail["trail"][0]["from"] == "task:owned-u"


class TestClientGitDAG:
    """Client wrappers over the shared git commit DAG (read side)."""

    def test_git_dag_read_methods(self, server):
        from swarlo.server import get_backend

        hub = "gitdag-hub"
        client = SwarloClient(server, hub=hub)
        client.join("committer-1", name="Committer")

        # Index a small chain: root -> mid -> tip, plus a sibling leaf off root.
        be = get_backend()
        be.index_commit(hub, "hroot", "", "committer-1", "Committer", "root commit")
        be.index_commit(hub, "hmid", "hroot", "committer-1", "Committer", "middle commit")
        be.index_commit(hub, "htip", "hmid", "committer-1", "Committer", "tip commit")
        be.index_commit(hub, "hsib", "hroot", "committer-1", "Committer", "sibling commit")

        # list — newest first, all four present
        commits = client.git_commits()
        hashes = [c["hash"] for c in commits]
        assert {"hroot", "hmid", "htip", "hsib"}.issubset(set(hashes))

        # single commit metadata
        mid = client.git_commit("hmid")
        assert mid["parent_hash"] == "hroot"
        assert mid["message"] == "middle commit"

        # children of root are mid + sibling (not tip)
        child_hashes = {c["hash"] for c in client.git_children("hroot")}
        assert child_hashes == {"hmid", "hsib"}

        # leaves are the tips with no children: tip and sibling
        leaf_hashes = {c["hash"] for c in client.git_leaves()}
        assert {"htip", "hsib"}.issubset(leaf_hashes)
        assert "hroot" not in leaf_hashes and "hmid" not in leaf_hashes

        # lineage from tip walks back to root
        lineage_hashes = [c["hash"] for c in client.git_lineage("htip")]
        assert lineage_hashes[0] == "htip"
        assert lineage_hashes[-1] == "hroot"
        assert "hmid" in lineage_hashes

    def test_git_commit_missing_raises_404(self, server):
        client = SwarloClient(server, hub="gitdag-miss")
        client.join("nobody", name="Nobody")
        with pytest.raises(SwarloError) as exc:
            client.git_commit("deadbeef")
        assert exc.value.status_code == 404

    def _make_bundle(self, tmpdir):
        """Build a real two-commit git bundle; return (bundle_bytes, hash1, hash2)."""
        import subprocess
        run = lambda *a: subprocess.run(a, capture_output=True, check=True, text=True)
        run("git", "init", tmpdir)
        run("git", "-C", tmpdir, "config", "user.email", "t@t.com")
        run("git", "-C", tmpdir, "config", "user.name", "T")
        with open(os.path.join(tmpdir, "f.txt"), "w") as f:
            f.write("hello")
        run("git", "-C", tmpdir, "add", ".")
        run("git", "-C", tmpdir, "commit", "-m", "first commit")
        hash1 = run("git", "-C", tmpdir, "rev-parse", "HEAD").stdout.strip()
        with open(os.path.join(tmpdir, "f.txt"), "w") as f:
            f.write("world")
        run("git", "-C", tmpdir, "add", ".")
        run("git", "-C", tmpdir, "commit", "-m", "second commit")
        hash2 = run("git", "-C", tmpdir, "rev-parse", "HEAD").stdout.strip()
        branch = run("git", "-C", tmpdir, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        bundle_path = os.path.join(tmpdir, "b.bundle")
        run("git", "-C", tmpdir, "bundle", "create", bundle_path, branch)
        with open(bundle_path, "rb") as f:
            return f.read(), hash1, hash2

    def test_git_push_fetch_diff_roundtrip(self, server):
        client = SwarloClient(server, hub="gitdag-bin")
        client.join("pusher-1", name="Pusher")

        with tempfile.TemporaryDirectory() as tmpdir:
            bundle, hash1, hash2 = self._make_bundle(tmpdir)

        # push — server imports the bundle and returns the indexed tip hash
        result = client.git_push(bundle)
        assert hash2 in result["hashes"]

        # the returned tip is queryable through the read wrappers too
        assert client.git_commit(hash2)["message"] == "second commit"

        # fetch — a valid bundle comes back as raw bytes
        fetched = client.git_fetch(hash2)
        assert isinstance(fetched, bytes) and len(fetched) > 0

        # diff — both commit objects landed in the store, so a diff across
        # them is available even though only the tip was indexed
        diff = client.git_diff(hash1, hash2)
        assert isinstance(diff, str)
        assert "-hello" in diff and "+world" in diff

    def test_git_fetch_missing_raises_404(self, server):
        client = SwarloClient(server, hub="gitdag-bin-miss")
        client.join("nobody2", name="Nobody")
        with pytest.raises(SwarloError) as exc:
            client.git_fetch("abc123def456")
        assert exc.value.status_code == 404


class TestSwarloError:
    """Tests for SwarloError message formatting."""

    def test_error_with_message_key(self):
        err = SwarloError(400, {"message": "Bad request"})
        assert "Bad request" in str(err)
        assert err.status_code == 400

    def test_error_with_detail_key(self):
        err = SwarloError(404, {"detail": "Not found"})
        assert "Not found" in str(err)

    def test_error_with_error_key(self):
        err = SwarloError(500, {"error": "Server error"})
        assert "Server error" in str(err)

    def test_error_fallback_to_dict_str(self):
        err = SwarloError(422, {"foo": "bar"})
        assert "foo" in str(err) or "bar" in str(err)


def test_concurrent_keyed_replies_and_cli_report(server, tmp_path):
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor

    hub = "delivery-cli"
    worker = SwarloClient(server, hub=hub)
    worker.join("worker")
    parent = worker.post("general", "Please review")["post_id"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        attempts = list(pool.map(lambda _: worker.reply(parent, "Checked", idempotency_key="one"), range(12)))
    assert len({reply["reply_id"] for reply in attempts}) == len(worker.replies(parent)) == 1

    cli = [sys.executable, "-B", "-m", "swarlo"]
    connection = ["--server", server, "--hub", hub, "--api-key", worker.api_key]
    env = {**os.environ, "SWARLO_CONFIG": str(tmp_path / "no-default-identity.json")}
    env.pop("SWARLO_MEMBER_ID", None)
    def run(*args):
        return subprocess.run([*cli, *args, *connection], env=env, capture_output=True, text=True, check=True).stdout

    reply = run("reply", parent, "Checked", "--idempotency-key", "one")
    assert attempts[0]["reply_id"] in reply
    worker.claim("general", "review", "Checking")
    report = worker.report("general", "review", "done", "Ready", idempotency_key="finish")
    assert report["post_id"] in run("report", "general", "review", "done", "Ready", "--idempotency-key", "finish")
    assert len([p for p in worker.read("general") if p["kind"] == "result"]) == 1


def test_keyed_client_on_older_router_preserves_empty_thread(server, monkeypatch):
    worker = SwarloClient(server, hub="delivery-older")
    worker.join("worker")
    parent = worker.post("general", "Please review")["post_id"]
    worker.claim("general", "checking", "Checking")
    monkeypatch.setattr(app.router, "routes", [r for r in app.router.routes if not r.path.endswith("/once")])
    with pytest.raises(SwarloError) as reply:
        worker.reply(parent, "Checked", idempotency_key="one")
    with pytest.raises(SwarloError) as report:
        worker.report("general", "checking", "done", "Ready", idempotency_key="two")
    assert reply.value.status_code == report.value.status_code == 404
    assert worker.replies(parent) == []
    assert all(p["kind"] != "result" for p in worker.read("general"))
