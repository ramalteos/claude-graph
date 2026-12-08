"""Host-side GitHub seam: push the task branch, keep one draft PR per branch, read its checks."""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from claude_graph.review import QUERY, ReviewScan, parse_scan

CiStatus = Literal["pass", "fail", "none", "timeout"]
# risk:<level> labels, created in a repo on first use. Colours as in the Alteos monorepo.
RISK_LABELS = {
    "low": ("0e8a16", "small, reversible, no behaviour change beyond the request"),
    "medium": ("fbca04", "a behaviour change on an existing path; rolled back by a revert"),
    "high": ("b60205", "schema, auth, money, data deletion, infra or shared code"),
}


class PublishError(Exception):
    pass


@dataclass(frozen=True)
class PullRequest:
    url: str
    number: int


@dataclass(frozen=True)
class Checks:
    status: CiStatus
    summary: str


BOT = "coderabbit"  # login substring of the review bot
BotStatus = Literal["actionable", "clean", "none"]  # none: nothing from the bot in time


@dataclass(frozen=True)
class BotReview:
    status: BotStatus
    summary: str


class GitHub(Protocol):
    def push(self, repo: Path, branch: str) -> str: ...  # the commit pushed

    def fetch(self, repo: Path) -> None: ...

    def default_branch(self, repo: Path) -> str: ...

    def pr_state(self, repo: Path, number: int) -> str: ...

    def ensure_pr(
        self, repo: Path, branch: str, base: str, title: str, body: str
    ) -> PullRequest: ...

    def wait_checks(self, repo: Path, number: int, timeout_s: int) -> Checks: ...

    def mark_ready(self, repo: Path, number: int) -> None: ...

    def update_pr(self, repo: Path, number: int, title: str, body: str) -> None: ...

    def rename_branch(self, repo: Path, old: str, new: str) -> bool: ...

    def label_risk(self, repo: Path, number: int, risk: str) -> None: ...

    def bot_present(self, repo: Path, number: int) -> bool: ...

    def wait_bot_review(self, repo: Path, number: int, since: str, timeout_s: int) -> BotReview: ...

    def ask_review(self, repo: Path, number: int, bot: str) -> None: ...

    def review_scan(self, repo: Path, number: int, bots: tuple[str, ...]) -> ReviewScan: ...


@dataclass(frozen=True)
class GhGitHub:
    """`git push` plus the `gh` CLI, run on the host with the host's login."""

    gh: str = "gh"

    def push(self, repo: Path, branch: str) -> str:
        _run(["git", "-C", str(repo), "push", "-u", "origin", branch], timeout=300)
        return _run(["git", "-C", str(repo), "rev-parse", branch], timeout=30).strip()

    def fetch(self, repo: Path) -> None:
        _run(["git", "-C", str(repo), "fetch", "origin"], timeout=300)

    def default_branch(self, repo: Path) -> str:
        """origin's default branch; `set-head --auto` once when origin/HEAD is unset, else main."""
        for attempt in range(2):
            proc = subprocess.run(
                ["git", "-C", str(repo), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip().removeprefix("origin/")
            if attempt == 0:
                subprocess.run(
                    ["git", "-C", str(repo), "remote", "set-head", "origin", "--auto"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
        return "main"

    def pr_state(self, repo: Path, number: int) -> str:
        """OPEN, MERGED or CLOSED."""
        out = _run([self.gh, "pr", "view", str(number), "--json", "state"], cwd=repo, timeout=60)
        try:
            return str(json.loads(out)["state"])
        except (ValueError, KeyError, TypeError) as e:
            raise PublishError(f"pr view #{number}: {e}") from None

    def ensure_pr(self, repo: Path, branch: str, base: str, title: str, body: str) -> PullRequest:
        listed = _run(
            [
                self.gh,
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "url,number",
                "--limit",
                "1",
            ],
            cwd=repo,
            timeout=60,
        )
        found = json.loads(listed or "[]")
        if found:
            return PullRequest(url=found[0]["url"], number=int(found[0]["number"]))
        out = _run(
            [
                self.gh,
                "pr",
                "create",
                "--draft",
                "--head",
                branch,
                "--base",
                base,
                "--title",
                title,
                "--body",
                body,
            ],
            cwd=repo,
            timeout=120,
        )
        url = out.strip().splitlines()[-1]
        return PullRequest(url=url, number=int(url.rstrip("/").rsplit("/", 1)[1]))

    def wait_checks(self, repo: Path, number: int, timeout_s: int) -> Checks:
        try:
            subprocess.run(
                [self.gh, "pr", "checks", str(number), "--watch"],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return Checks("timeout", f"CI still running after {timeout_s} s on PR #{number}")
        except OSError as e:
            raise PublishError(f"{self.gh}: {e}") from None
        proc = subprocess.run(
            [self.gh, "pr", "checks", str(number), "--json", "name,state,bucket,link"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        try:
            checks = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError:
            checks = []
        if not checks:
            return Checks("none", "no CI checks reported on the pull request")
        lines = [
            f"{c.get('name')}: {c.get('bucket') or c.get('state')} {c.get('link') or ''}".rstrip()
            for c in checks
        ]
        buckets = {c.get("bucket") for c in checks}
        if buckets & {"fail", "cancel"}:
            status: CiStatus = "fail"
        elif buckets <= {"pass", "skipping"}:
            status = "pass"
        else:
            status = "timeout"  # something still pending when the watch ended
        return Checks(status, "\n".join(lines))

    def rename_branch(self, repo: Path, old: str, new: str) -> bool:
        """`git branch -m`; False when the name is taken or the old branch is missing."""
        proc = subprocess.run(
            ["git", "-C", str(repo), "branch", "-m", old, new],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return proc.returncode == 0

    def update_pr(self, repo: Path, number: int, title: str, body: str) -> None:
        _run(
            [self.gh, "pr", "edit", str(number), "--title", title, "--body", body],
            cwd=repo,
            timeout=60,
        )

    def label_risk(self, repo: Path, number: int, risk: str) -> None:
        """`risk:<level>` on the PR and the other levels off; missing labels are created."""
        listed = _run(
            [self.gh, "label", "list", "--json", "name", "--limit", "200"], cwd=repo, timeout=60
        )
        have = {label["name"] for label in json.loads(listed or "[]")}
        for level, (color, description) in RISK_LABELS.items():
            if f"risk:{level}" not in have:
                _run(
                    [self.gh, "label", "create", f"risk:{level}", "-c", color, "-d", description],
                    cwd=repo,
                    timeout=60,
                )
        argv = [self.gh, "pr", "edit", str(number), "--add-label", f"risk:{risk}"]
        for level in RISK_LABELS:
            if level != risk:
                argv += ["--remove-label", f"risk:{level}"]
        _run(argv, cwd=repo, timeout=60)

    def bot_present(self, repo: Path, number: int) -> bool:
        """Has the review bot said anything on this PR (its walkthrough comes with a draft)?"""
        return any(BOT in login for login, _, _ in self._bot_posts(repo, number))

    def wait_bot_review(self, repo: Path, number: int, since: str, timeout_s: int) -> BotReview:
        """The bot's first review or comment after `since` (ISO-8601 UTC), polled every 20 s."""
        deadline = time.monotonic() + timeout_s
        while True:
            posts = [
                (at, body)
                for login, at, body in self._bot_posts(repo, number)
                if BOT in login and at > since and _bot_verdict(body) is not None
            ]
            if posts:
                at, body = min(posts)
                count = _bot_verdict(body) or 0
                if count:
                    return BotReview(
                        "actionable", f"CodeRabbit posted {count} actionable comment(s) at {at}"
                    )
                return BotReview("clean", f"CodeRabbit: no actionable comments at {at}")
            if time.monotonic() >= deadline:
                return BotReview("none", f"no CodeRabbit review within {timeout_s} s")
            time.sleep(min(20, max(0.0, deadline - time.monotonic())))

    def _bot_posts(self, repo: Path, number: int) -> list[tuple[str, str, str]]:
        """(login, time, body) of every review and issue comment on the PR."""
        out = []
        for path, stamp in (
            (f"repos/{{owner}}/{{repo}}/pulls/{number}/reviews", "submitted_at"),
            (f"repos/{{owner}}/{{repo}}/issues/{number}/comments", "created_at"),
        ):
            raw = _run([self.gh, "api", "--paginate", path], cwd=repo, timeout=120)
            try:
                items = json.loads(raw or "[]")
            except json.JSONDecodeError:
                items = []
            out += [
                ((i.get("user") or {}).get("login", ""), i.get(stamp) or "", i.get("body") or "")
                for i in items
            ]
        return out

    def ask_review(self, repo: Path, number: int, bot: str) -> None:
        """`@<bot> review` as a PR comment: how alteos-dave-ai is asked for a review."""
        _run(
            [self.gh, "pr", "comment", str(number), "--body", f"@{bot} review"],
            cwd=repo,
            timeout=60,
        )

    def review_scan(self, repo: Path, number: int, bots: tuple[str, ...]) -> ReviewScan:
        """Threads, reviews of the head and bot replies, as one GraphQL read."""
        me = _run([self.gh, "api", "user", "--jq", ".login"], cwd=repo, timeout=60).strip()
        full = _run(
            [self.gh, "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
            cwd=repo,
            timeout=60,
        ).strip()
        owner, _, name = full.partition("/")
        raw = _run(
            [
                self.gh,
                "api",
                "graphql",
                "-f",
                f"query={QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={number}",
            ],
            cwd=repo,
            timeout=120,
        )
        try:
            return parse_scan(json.loads(raw), me, bots)
        except (ValueError, KeyError, TypeError) as e:
            raise PublishError(f"review scan of #{number}: {e}") from None

    def mark_ready(self, repo: Path, number: int) -> None:
        subprocess.run(
            [self.gh, "pr", "ready", str(number)],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


def _bot_verdict(body: str) -> int | None:
    """Actionable-comment count from a CodeRabbit review or comment; None when it is not one."""
    m = re.search(r"Actionable comments posted:\s*\**(\d+)", body)
    if m:
        return int(m.group(1))
    return 0 if "No actionable comments" in body else None


def _run(argv: list[str], *, cwd: Path | None = None, timeout: int) -> str:
    try:
        proc = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PublishError(f"{' '.join(argv[:3])}: {e}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[-800:]
        raise PublishError(detail or f"{argv[0]} exited {proc.returncode}")
    return proc.stdout
