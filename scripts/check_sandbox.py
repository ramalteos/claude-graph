"""Fail when the sandbox submodule points at a claude-box commit its published remote lacks.

A fresh clone fetches the sandbox from the claude-box next to its own origin (`.gitmodules` says
`../claude-box`). claude-box is developed locally and pushed rarely, so a pointer bumped to a
local commit breaks every clone until that commit is pushed. This asks the published remote for
the commit the index points at. An unreachable remote (offline, a private copy this login cannot
read) skips the check rather than failing it.

Usage: python scripts/check_sandbox.py [repo]
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

_MISSING = re.compile(
    r"not our ref|unadvertised object|couldn't find remote ref|no such remote ref", re.I
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def published_url(repo: Path) -> str:
    """The sandbox's url from .gitmodules, a relative one resolved against origin."""
    url = _git(repo, "config", "-f", ".gitmodules", "submodule.sandbox.url")
    if not url.startswith("../"):
        return url
    base = _git(repo, "remote", "get-url", "origin").rstrip("/")
    while url.startswith("../"):
        base, url = base.rsplit("/", 1)[0], url[3:]
    return f"{base}/{url}"


def pointer(repo: Path) -> str:
    """The commit the index (what the next commit records) points the sandbox at."""
    return _git(repo, "ls-files", "--stage", "--", "sandbox").split()[1]


def check(repo: Path) -> tuple[int, str]:
    sha, url = pointer(repo), published_url(repo)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["git", "init", "-q", tmp], check=True)
        got = subprocess.run(
            ["git", "-C", tmp, "fetch", "-q", "--depth=1", "--filter=blob:none", url, sha],
            capture_output=True,
            text=True,
        )
    if got.returncode == 0:
        return 0, f"sandbox {sha[:7]} is published at {url}"
    if _MISSING.search(got.stderr):
        return 1, (
            f"sandbox points at {sha[:7]}, which {url} does not have, so a fresh clone cannot "
            "fetch it: push claude-box, or point sandbox at a pushed commit"
        )
    first = (got.stderr.strip().splitlines() or ["no answer"])[0]
    return 0, f"sandbox check skipped: {url} is not reachable ({first})"


def main(argv: list[str]) -> int:
    code, message = check(Path(argv[1] if len(argv) > 1 else ".").resolve())
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
