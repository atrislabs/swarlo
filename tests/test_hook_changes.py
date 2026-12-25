"""The installed commit hook, run by real git commits against a real server."""

import os
import subprocess
import sys
import uuid

import pytest

from swarlo import server
from swarlo._precommit_hook_source import SOURCE
from swarlo.client import SwarloClient
from tests.test_integration import live_server  # noqa: F401


@pytest.fixture
def repo(live_server, tmp_path):  # noqa: F811
    """A git repo whose hook runs as Bob. Alice shares the hub."""
    hub = f"hook-{uuid.uuid4().hex[:8]}"
    alice, bob = (SwarloClient(live_server, hub=hub) for _ in range(2))
    alice.join("alice", name="Alice")
    key = bob.join("bob", name="Bob", invite_token=alice.create_invite()["invite_token"])
    path = tmp_path / "repo"
    path.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SWARLO_", "GIT_"))} | {
        "HOME": str(tmp_path), "SWARLO_SERVER": live_server, "SWARLO_HUB": hub,
        "SWARLO_MEMBER_ID": "bob", "SWARLO_TOKEN": key,
    }

    def git(*args, check=True):
        return subprocess.run(["git", "-c", "user.name=Bob", "-c", "user.email=b@test", *args],
                              cwd=path, env=env, capture_output=True, text=True, check=check)

    git("init", "-q")
    for name in ("held.py", "café.py"):
        (path / name).write_text("a line\n" * 20)
    git("add", ".")
    git("commit", "-qm", "base")
    hook = path / ".git" / "hooks" / "pre-commit"
    hook.write_text(SOURCE)
    hook.chmod(0o755)
    return path, git, alice, bob


@pytest.mark.parametrize("change", ["delete", "rename", "symlink", "accented"])
def test_hook_blocks_every_kind_of_change_to_a_held_file(repo, change):
    path, git, alice, _ = repo
    held = "café.py" if change == "accented" else "held.py"
    alice.claim_file("general", held)
    if change == "delete":
        git("rm", "-q", held)
    elif change == "rename":
        git("mv", held, "moved.py")
    elif change == "symlink":
        (path / held).unlink()
        (path / held).symlink_to("elsewhere.py")
        git("add", held)
    else:
        (path / held).write_text("changed\n")
        git("add", held)

    result = git("commit", "-m", change, check=False)
    assert result.returncode == 1
    assert held in result.stderr


def test_large_commit_locks_every_file_and_leaves_room_to_report(repo):
    path, git, alice, bob = repo
    for i in range(14):
        (path / f"new{i}.py").write_text(f"{i}\n")
    git("add", ".")
    result = git("commit", "-m", "14 files")
    assert "could not be claimed" not in result.stderr
    assert len(alice.file_claims()) == 14
    bob.claim("ops", "job", "Starting")
    bob.report("ops", "job", "done", "Finished")


def test_hook_says_when_files_are_left_unlocked(repo, monkeypatch):
    path, git, alice, _ = repo
    monkeypatch.setattr(server, "FILE_CLAIM_RATE_LIMIT_PER_MINUTE", 2)
    for i in range(3):
        (path / f"new{i}.py").write_text(f"{i}\n")
    git("add", ".")
    result = git("commit", "-m", "3 files")
    assert "1 of 3 files could not be claimed" in result.stderr


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS file names must be UTF-8")
def test_a_name_in_another_encoding_does_not_turn_the_hook_off(repo):
    path, git, alice, _ = repo
    alice.claim_file("general", "held.py")
    (path / "held.py").write_text("changed\n")
    with open(os.fsencode(path) + b"/caf\xe9.txt", "w") as f:
        f.write("x")
    git("add", ".")
    assert git("commit", "-m", "mixed", check=False).returncode == 1


def test_finishing_a_merge_does_not_lock_the_merged_files(repo):
    path, git, alice, _ = repo
    main = git("branch", "--show-current").stdout.strip()
    for branch, text in (("theirs", "one"), (main, "two")):
        git("checkout", "-q", *(["-b"] if branch == "theirs" else []), branch)
        (path / "held.py").write_text(text)
        git("add", ".")
        git("commit", "-qm", branch, "--no-verify")
    assert git("merge", "theirs", check=False).returncode
    (path / "held.py").write_text("both")
    git("add", ".")
    git("commit", "-qm", "merged")
    assert alice.file_claims() == []
