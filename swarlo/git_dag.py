"""Git DAG layer for Swarlo. Bare repo + bundles. Same pattern as karpathy/agenthub.

Git is the blob store. SQLite tracks metadata (hash, parent, member, message).
All git operations are subprocess calls to the git binary.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import subprocess
import tempfile
import threading
from pathlib import Path

# A small bundle can unpack into gigabytes, so output from git is read up to a cap.
MAX_GIT_OUTPUT_BYTES = 10 * 1024 * 1024
MAX_COMMIT_BYTES = 1024 * 1024
MAX_BUNDLE_HEADS = 100
# Git treats blobs above this as binary and streams them instead of loading them.
_BIG_FILE = ("-c", "core.bigFileThreshold=1m")

HASH_RE = re.compile(r"^[0-9a-f]{4,64}$")


def _valid_hash(h: str) -> bool:
    """Check if string is a valid git commit hash (4-64 hex chars)."""
    return bool(HASH_RE.match(h))


class GitOutputTooLarge(ValueError):
    """Git produced more output than the server is willing to hold."""


class GitDAG:
    """Wraps a bare git repository for bundle-based code exchange."""

    def __init__(self, repo_path: str):
        self.path = Path(repo_path).resolve()
        self._lock = asyncio.Lock()
        self._initialized = False

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        """Run a git command in the bare repo context."""
        env = {**os.environ, "GIT_DIR": str(self.path)}
        return subprocess.run(
            ["git", *args],
            cwd=str(self.path),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=check,
        )

    def _git_capped(self, *args: str, limit: int = MAX_GIT_OUTPUT_BYTES, timeout: float = 60) -> str:
        """Run git and stop it as soon as its output passes ``limit`` bytes."""
        env = {**os.environ, "GIT_DIR": str(self.path)}
        proc = subprocess.Popen(["git", *args], cwd=str(self.path), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            out = proc.stdout.read(limit + 1)
            if len(out) > limit:
                raise GitOutputTooLarge(f"Git output is larger than {limit} bytes")
            if proc.wait() != 0:
                raise subprocess.CalledProcessError(proc.returncode, "git")
        finally:
            timer.cancel()
            proc.kill()
            proc.stdout.close()
            proc.wait()
        return out.decode("utf-8", errors="replace")

    def init(self) -> None:
        """Create or open a bare git repository."""
        if (self.path / "HEAD").exists():
            self._initialized = True
            return
        subprocess.run(
            ["git", "init", "--bare", str(self.path)],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self._initialized = True

    def _ensure_init(self) -> None:
        """Lazy init: create bare repo if not already initialized."""
        if not self._initialized:
            self.init()

    def commit_exists(self, hash: str) -> bool:
        """Check if a commit exists in the repository."""
        if not _valid_hash(hash):
            return False
        result = self._git("cat-file", "-t", hash, check=False)
        return result.returncode == 0 and result.stdout.strip() == "commit"

    def get_commit_info(self, hash: str) -> tuple[str, str]:
        """Return (parent_hash, message) for a commit."""
        if not _valid_hash(hash):
            raise ValueError(f"Invalid hash: {hash}")
        output = self._git_capped("log", "-1", "--format=%P%x00%s", hash, limit=MAX_COMMIT_BYTES).strip()
        parts = output.split("\x00", 1)
        parent_hash = ""
        message = ""
        if parts[0]:
            parents = parts[0].split()
            if parents:
                parent_hash = parents[0]
        if len(parts) > 1:
            message = parts[1]
        return parent_hash, message

    async def unbundle(self, bundle_bytes: bytes) -> list[str]:
        """Import a git bundle into the bare repo. Returns commit hashes."""
        await asyncio.to_thread(self._ensure_init)
        async with self._lock:
            bundle_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".bundle", delete=False) as f:
                    f.write(bundle_bytes)
                    bundle_path = f.name

                # List heads in the bundle
                heads = await asyncio.to_thread(
                    self._git_capped, "bundle", "list-heads", bundle_path, limit=MAX_COMMIT_BYTES)
                hashes = list(dict.fromkeys(_parse_head_hashes(heads)))
                if not hashes:
                    raise ValueError("Bundle contains no refs")

                if len(hashes) > MAX_BUNDLE_HEADS:
                    raise ValueError(f"Bundle names more than {MAX_BUNDLE_HEADS} different commits")

                # Unbundle into bare repo
                await asyncio.to_thread(self._git_capped, *_BIG_FILE, "bundle", "unbundle", bundle_path)
                for head in hashes:
                    size = await asyncio.to_thread(self._git, "cat-file", "-s", head, check=False)
                    if size.returncode == 0 and int(size.stdout) > MAX_COMMIT_BYTES:
                        raise ValueError("Bundle contains an oversized commit")
                return hashes
            finally:
                if bundle_path and os.path.exists(bundle_path):
                    os.unlink(bundle_path)

    def create_bundle(self, commit_hash: str) -> bytes:
        """Create a bundle containing a commit and its ancestors. Returns bundle bytes."""
        self._ensure_init()
        if not _valid_hash(commit_hash):
            raise ValueError(f"Invalid hash: {commit_hash}")

        # Unique per-call temporary ref avoids concurrent fetch ref races.
        tmp_ref = f"refs/tmp/bundle-{secrets.token_hex(8)}"
        bundle_path: str | None = None
        self._git("update-ref", tmp_ref, commit_hash)

        try:
            with tempfile.NamedTemporaryFile(suffix=".bundle", delete=False) as f:
                bundle_path = f.name

            self._git("bundle", "create", bundle_path, tmp_ref)
            with open(bundle_path, "rb") as f:
                return f.read()
        finally:
            self._git("update-ref", "-d", tmp_ref, check=False)
            if bundle_path and os.path.exists(bundle_path):
                os.unlink(bundle_path)

    def diff(self, hash_a: str, hash_b: str) -> str:
        """Return diff between two commits."""
        if not _valid_hash(hash_a) or not _valid_hash(hash_b):
            raise ValueError("Invalid hash")
        return self._git_capped(*_BIG_FILE, "diff", "--no-ext-diff", "--no-textconv", hash_a, hash_b)


def _parse_head_hashes(output: str) -> list[str]:
    """Extract commit hashes from git bundle list-heads output."""
    hashes = []
    for line in output.strip().split("\n"):
        fields = line.split()
        if fields and _valid_hash(fields[0]):
            hashes.append(fields[0])
    return hashes
