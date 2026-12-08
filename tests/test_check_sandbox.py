"""The sandbox submodule must point at a claude-box commit its published remote has: a fresh
clone fetches it from there, and a pointer at an unpushed commit breaks every clone."""

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_sandbox.py"


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def commit(repo, name):
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


def world(tmp_path):
    """A published claude-box with one commit, a local clone one commit ahead, and a
    claude-graph whose origin sits next to the published claude-box."""
    hub = tmp_path / "hub"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    pushed = commit(work, "a")
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(hub / "claude-box")], check=True)
    git(hub / "claude-box", "config", "uploadpack.allowReachableSHA1InWant", "true")  # as GitHub
    local = commit(work, "b")
    graph = tmp_path / "graph"
    subprocess.run(["git", "init", "-q", str(graph)], check=True)
    git(graph, "remote", "add", "origin", str(hub / "claude-graph"))
    (graph / ".gitmodules").write_text(
        '[submodule "sandbox"]\n\tpath = sandbox\n\turl = ../claude-box\n'
    )
    return graph, pushed, local


def check(graph, pointer):
    git(graph, "update-index", "--add", "--cacheinfo", f"160000,{pointer},sandbox")
    return subprocess.run([sys.executable, str(SCRIPT), str(graph)], capture_output=True, text=True)


def test_a_pointer_at_a_published_commit_passes(tmp_path):
    graph, pushed, _ = world(tmp_path)
    assert check(graph, pushed).returncode == 0


def test_a_pointer_at_an_unpushed_commit_fails_and_says_why(tmp_path):
    graph, _, local = world(tmp_path)
    out = check(graph, local)
    assert out.returncode == 1
    assert local[:7] in out.stdout and "push claude-box" in out.stdout


def test_an_unreachable_remote_skips_the_check_instead_of_failing(tmp_path):
    graph, _, local = world(tmp_path)
    git(graph, "remote", "set-url", "origin", str(tmp_path / "nowhere" / "claude-graph"))
    out = check(graph, local)
    assert out.returncode == 0 and "skipped" in out.stdout
