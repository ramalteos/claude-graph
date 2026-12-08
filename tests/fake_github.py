"""A GitHub seam that records calls and answers from a script."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from claude_graph.github import BotReview, Checks, PublishError, PullRequest
from claude_graph.review import ReviewScan


@dataclass
class FakeGitHub:
    checks: tuple[str, str] = ("pass", "build: pass https://ci/1")
    fail_push: bool = False
    calls: list[str] = field(default_factory=list)
    prs: dict[str, PullRequest] = field(default_factory=dict)
    titles: list[str] = field(default_factory=list)
    bodies: list[str] = field(default_factory=list)
    pushed: list[str] = field(default_factory=list)
    pushed_heads: list[str] = field(default_factory=list)  # what each push answers; last repeats
    renamed: list[tuple[str, str]] = field(default_factory=list)
    rename_ok: bool = True
    labels: list[tuple[int, str]] = field(default_factory=list)
    fail_label: bool = False
    bot: list[BotReview] = field(default_factory=list)  # answers, in order; empty = no bot
    waited_since: list[str] = field(default_factory=list)
    # review_scan answers, in order; the last one repeats. An ask moves on_ask to the front.
    scans: list[ReviewScan] = field(default_factory=list)
    on_ask: list[ReviewScan] = field(default_factory=list)
    asked: list[tuple[int, str]] = field(default_factory=list)
    fail_scan: bool = False
    fetched: list[Path] = field(default_factory=list)
    default: str = "main"
    states: dict[int, str] = field(default_factory=dict)  # missing means OPEN
    bases: list[str] = field(default_factory=list)

    def push(self, repo: Path, branch: str) -> str:
        self.calls.append("push")
        self.pushed.append(branch)
        if self.fail_push:
            raise PublishError("push rejected: no remote")
        return (
            self.pushed_heads.pop(0)
            if len(self.pushed_heads) > 1
            else (self.pushed_heads or ["h1"])[0]
        )

    def fetch(self, repo: Path) -> None:
        self.calls.append("fetch")
        self.fetched.append(repo)

    def default_branch(self, repo: Path) -> str:
        self.calls.append("default_branch")
        return self.default

    def pr_state(self, repo: Path, number: int) -> str:
        self.calls.append("pr_state")
        return self.states.get(number, "OPEN")

    def ensure_pr(self, repo: Path, branch: str, base: str, title: str, body: str) -> PullRequest:
        self.calls.append("ensure_pr")
        self.bases.append(base)
        self.titles.append(title)
        self.bodies.append(body)
        if branch not in self.prs:
            self.prs[branch] = PullRequest(
                url=f"https://github.com/o/r/pull/{len(self.prs) + 7}", number=len(self.prs) + 7
            )
        return self.prs[branch]

    def wait_checks(self, repo: Path, number: int, timeout_s: int) -> Checks:
        self.calls.append("wait_checks")
        return Checks(status=self.checks[0], summary=self.checks[1])

    def mark_ready(self, repo: Path, number: int) -> None:
        self.calls.append("mark_ready")

    def rename_branch(self, repo: Path, old: str, new: str) -> bool:
        self.calls.append("rename_branch")
        self.renamed.append((old, new))
        return self.rename_ok

    def update_pr(self, repo: Path, number: int, title: str, body: str) -> None:
        self.calls.append("update_pr")
        self.titles.append(title)
        self.bodies.append(body)

    def label_risk(self, repo: Path, number: int, risk: str) -> None:
        self.calls.append("label_risk")
        if self.fail_label:
            raise PublishError("label: HTTP 403")
        self.labels.append((number, risk))

    def bot_present(self, repo: Path, number: int) -> bool:
        self.calls.append("bot_present")
        return bool(self.bot)

    def wait_bot_review(self, repo: Path, number: int, since: str, timeout_s: int) -> BotReview:
        self.calls.append("wait_bot_review")
        self.waited_since.append(since)
        return self.bot.pop(0)

    def ask_review(self, repo: Path, number: int, bot: str) -> None:
        self.calls.append("ask_review")
        self.asked.append((number, bot))
        if self.on_ask:
            self.scans[:0] = [self.on_ask.pop(0)]

    def review_scan(self, repo: Path, number: int, bots: tuple[str, ...]) -> ReviewScan:
        self.calls.append("review_scan")
        if self.fail_scan:
            raise PublishError("graphql: HTTP 502")
        if not self.scans:
            return ReviewScan(
                head="h1", state="OPEN", draft=False, reviews=(), limits=(), findings=()
            )
        return self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]
