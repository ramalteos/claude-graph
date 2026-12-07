import json
import os
import subprocess
from pathlib import Path

import pytest

from claude_graph.github import GhGitHub, PublishError

FAKE_GH = Path(__file__).parent / "fake_gh.sh"


@pytest.fixture
def world(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").symlink_to(FAKE_GH)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_STATE", str(tmp_path / "ghstate"))
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    repo = tmp_path / "repo"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run([*git, "remote", "add", "origin", str(bare)], check=True)
    subprocess.run([*git, "branch", "t1"], check=True)
    return repo, bare, tmp_path


def argv_log(tmp_path):
    return (tmp_path / "ghstate" / "argv.log").read_text().splitlines()


def test_push_publishes_the_branch_to_origin(world):
    repo, bare, _ = world
    GhGitHub().push(repo, "t1")
    out = subprocess.run(
        ["git", "-C", str(bare), "rev-parse", "--verify", "refs/heads/t1"],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0


def test_push_failure_is_a_publish_error(world, tmp_path):
    repo, _, _ = world
    subprocess.run(
        ["git", "-C", str(repo), "remote", "set-url", "origin", str(tmp_path / "nope")], check=True
    )
    with pytest.raises(PublishError, match="nope"):
        GhGitHub().push(repo, "t1")


def test_ensure_pr_creates_a_draft_once(world):
    repo, _, tmp = world
    gh = GhGitHub()
    pr = gh.ensure_pr(repo, "t1", "main", "add x", "body")
    assert pr.number == 7 and pr.url.endswith("/pull/7")
    again = gh.ensure_pr(repo, "t1", "main", "add x", "body")
    assert again == pr
    creates = [a for a in argv_log(tmp) if a.startswith("pr create")]
    assert len(creates) == 1
    assert "--draft" in creates[0] and "--base main" in creates[0] and "--head t1" in creates[0]


def test_wait_checks_reports_none_fail_pass_and_timeout(world, monkeypatch):
    repo, _, tmp = world
    gh = GhGitHub()
    assert gh.wait_checks(repo, 7, timeout_s=5).status == "none"
    checks = tmp / "checks.json"
    checks.write_text(
        json.dumps(
            [
                {"name": "unit", "state": "SUCCESS", "bucket": "pass", "link": "https://ci/1"},
                {"name": "e2e", "state": "FAILURE", "bucket": "fail", "link": "https://ci/2"},
            ]
        )
    )
    monkeypatch.setenv("FAKE_GH_CHECKS", str(checks))
    c = gh.wait_checks(repo, 7, timeout_s=5)
    assert (
        c.status == "fail" and "e2e: fail https://ci/2" in c.summary and "unit: pass" in c.summary
    )
    checks.write_text(
        json.dumps([{"name": "unit", "state": "SUCCESS", "bucket": "pass", "link": "https://ci/1"}])
    )
    assert gh.wait_checks(repo, 7, timeout_s=5).status == "pass"
    monkeypatch.setenv("FAKE_GH_SLEEP", "5")
    c = gh.wait_checks(repo, 7, timeout_s=1)
    assert c.status == "timeout" and "1 s" in c.summary


def test_mark_ready_calls_gh(world):
    repo, _, tmp = world
    GhGitHub().mark_ready(repo, 7)
    assert "pr ready 7" in argv_log(tmp)


def test_update_pr_edits_title_and_body(world):
    repo, _, tmp = world
    GhGitHub().update_pr(repo, 7, "feat(x): add y", "## What")
    assert any(a.startswith("pr edit 7 --title feat(x): add y --body") for a in argv_log(tmp))


def test_rename_branch_renames_in_the_repo_and_refuses_a_taken_name(world):
    repo, _, _ = world
    gh = GhGitHub()
    assert gh.rename_branch(repo, "t1", "optimize-product-read") is True
    names = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "*"],
        capture_output=True,
        text=True,
    ).stdout
    assert "optimize-product-read" in names and " t1" not in names
    subprocess.run(["git", "-C", str(repo), "branch", "other"], check=True)
    assert gh.rename_branch(repo, "optimize-product-read", "other") is False


def test_label_risk_creates_the_missing_labels_then_swaps_them(world, monkeypatch):
    from claude_graph.github import RISK_LABELS

    repo, _, tmp = world
    monkeypatch.setenv("FAKE_GH_LABELS", '[{"name":"risk:low"},{"name":"deploy:dublin"}]')
    GhGitHub().label_risk(repo, 7, "high")
    log = argv_log(tmp)
    assert log[0] == "label list --json name --limit 200"
    created = [ln for ln in log if ln.startswith("label create")]
    assert created == [
        f"label create risk:{level} -c {color} -d {text}"
        for level, (color, text) in RISK_LABELS.items()
        if level != "low"
    ]
    assert log[-1] == (
        "pr edit 7 --add-label risk:high --remove-label risk:low --remove-label risk:medium"
    )


def test_wait_bot_review_reads_coderabbit_after_a_point_in_time(world, monkeypatch):
    from claude_graph.github import BotReview

    repo, _, _ = world
    reviews = json.dumps(
        [
            {
                "user": {"login": "ramalteos"},
                "submitted_at": "2026-10-28T22:30:58Z",
                "body": "approve",
            },
            {
                "user": {"login": "coderabbitai[bot]"},
                "submitted_at": "2026-10-28T22:43:50Z",
                "body": "<!-- x -->\n\n**Actionable comments posted: 1**\n\n---",
            },
        ]
    )
    comments = json.dumps(
        [
            {
                "user": {"login": "coderabbitai[bot]"},
                "created_at": "2026-10-28T22:08:40Z",
                "body": "Walkthrough",
            },
            {
                "user": {"login": "coderabbitai[bot]"},
                "created_at": "2026-10-28T22:50:00Z",
                "body": "No actionable comments were generated in the recent review.",
            },
        ]
    )
    monkeypatch.setenv("FAKE_GH_REVIEWS", reviews)
    monkeypatch.setenv("FAKE_GH_COMMENTS", comments)
    gh = GhGitHub()
    assert gh.bot_present(repo, 7) is True
    assert gh.wait_bot_review(repo, 7, "2026-10-28T22:31:00Z", 0) == BotReview(
        "actionable", "CodeRabbit posted 1 actionable comment(s) at 2026-10-28T22:43:50Z"
    )
    assert gh.wait_bot_review(repo, 7, "2026-10-28T22:45:00Z", 0).status == "clean"
    assert gh.wait_bot_review(repo, 7, "2026-10-28T23:00:00Z", 0) == BotReview(
        "none", "no CodeRabbit review within 0 s"
    )
    monkeypatch.setenv("FAKE_GH_COMMENTS", "[]")
    monkeypatch.setenv("FAKE_GH_REVIEWS", "[]")
    assert gh.bot_present(repo, 7) is False


def _git(repo, *args):
    cmd = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args]
    subprocess.run(cmd, check=True, capture_output=True)


def test_default_branch_follows_origin_head(world):
    repo, _, _ = world
    gh = GhGitHub()
    gh.push(repo, "main")
    gh.fetch(repo)
    _git(repo, "update-ref", "-d", "refs/remotes/origin/HEAD")
    assert gh.default_branch(repo) == "main"
    # the ref is back only if `git remote set-head origin --auto` ran
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD")


def test_default_branch_of_a_trunk_repo(tmp_path, monkeypatch):
    bare = tmp_path / "trunk.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "trunk", str(bare)], check=True)
    repo = tmp_path / "trunk-repo"
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(repo)], check=True)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    gh = GhGitHub()
    gh.push(repo, "trunk")
    gh.fetch(repo)
    assert gh.default_branch(repo) == "trunk"


def test_fetch_without_origin_is_a_publish_error(tmp_path):
    repo = tmp_path / "bare-less"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    with pytest.raises(PublishError):
        GhGitHub().fetch(repo)


def test_pr_state_reads_gh(world, monkeypatch):
    repo, _, tmp = world
    monkeypatch.setenv("FAKE_GH_PR_STATE", "MERGED")
    assert GhGitHub().pr_state(repo, 7) == "MERGED"
    assert "pr view 7 --json state" in argv_log(tmp)
