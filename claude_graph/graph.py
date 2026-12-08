"""The graph: pm → architect → coder → publish → qa → reviewer, with bounded loops back."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from claude_graph.boxes import BRANCH_PREFIX, BoxResult, BoxRunner
from claude_graph.config import Settings, state_dir
from claude_graph.github import RISK_LABELS, GitHub, PublishError
from claude_graph.prbody import render_pr_body
from claude_graph.reports import (
    ArchitectReport,
    CoderReport,
    PmReport,
    QaReport,
    ReviewReport,
    parse_report,
)
from claude_graph.review import REPLY_RULES, Finding, Limits, ReviewScan, findings_message, now_iso
from claude_graph.roles import system_prompt, user_prompt
from claude_graph.state import StepRecord, TaskState


def build_graph(
    runner: BoxRunner,
    settings: Settings | None = None,
    checkpointer: Any = None,
    github: GitHub | None = None,
    ci_timeout_s: int = 900,
    bot_timeout_s: int = 900,
    review_dir: Path | None = None,
    review_poll_s: float = 30,
) -> CompiledStateGraph:
    nodes = _Nodes(
        runner,
        settings or Settings(),
        github,
        ci_timeout_s,
        bot_timeout_s,
        Limits(review_dir or state_dir() / "review-limits"),
        review_poll_s,
    )
    g = StateGraph(TaskState)
    g.add_node("pm", nodes.pm)
    g.add_node("architect", nodes.architect)
    g.add_node("coder", nodes.coder)
    g.add_node("qa", nodes.qa)
    g.add_node("reviewer", nodes.reviewer)
    g.add_edge(START, "pm")
    g.add_conditional_edges("pm", after_pm, {"architect": "architect", END: END})
    g.add_conditional_edges("architect", after_architect, {"coder": "coder", END: END})
    if github is not None:
        g.add_node("publish", nodes.publish)
        g.add_conditional_edges(
            "coder", after_coder_with_publish, {"publish": "publish", "qa": "qa", END: END}
        )
        g.add_conditional_edges("publish", after_publish, {"qa": "qa", "bots": "bots", END: END})
    else:
        g.add_conditional_edges("coder", after_coder, {"qa": "qa", END: END})
    g.add_conditional_edges("qa", after_qa, {"reviewer": "reviewer", "coder": "coder", END: END})
    if github is not None:
        g.add_node("bots", nodes.bots)
        g.add_conditional_edges(
            "reviewer",
            after_reviewer_with_bots,
            {"coder": "coder", "architect": "architect", "bots": "bots", END: END},
        )
        g.add_conditional_edges("bots", after_bots, {"coder": "coder", END: END})
    else:
        g.add_conditional_edges(
            "reviewer", after_reviewer, {"coder": "coder", "architect": "architect", END: END}
        )
    return g.compile(checkpointer=checkpointer)


# --- routing: pure functions of state; the nodes decide, these only read ----------------


def after_pm(state: TaskState) -> str:
    return END if state["status"] == "failed" else "architect"


def after_architect(state: TaskState) -> str:
    return END if state["status"] == "failed" else "coder"


def after_coder(state: TaskState) -> str:
    return END if state["status"] == "failed" else "qa"


def after_coder_with_publish(state: TaskState) -> str:
    if state["status"] == "failed":
        return END
    return "publish" if state.get("publish") else "qa"


def after_publish(state: TaskState) -> str:
    if state["status"] == "failed":
        return END
    # A round that only resolved open threads changed no code: qa and the review stand.
    if state.get("threads_head") and state.get("head") == state["threads_head"]:
        return "bots"
    return "qa"


def after_qa(state: TaskState) -> str:
    if state["status"] == "exhausted":
        return END
    return "reviewer" if state["qa_passed"] else "coder"


def after_reviewer(state: TaskState) -> str:
    if state["status"] in ("done", "exhausted"):
        return END
    return "architect" if state["review_verdict"] == "redesign" else "coder"


def after_reviewer_with_bots(state: TaskState) -> str:
    if state["review_verdict"] == "approve" and state.get("pr_number"):
        return "bots"
    return after_reviewer(state)


def after_bots(state: TaskState) -> str:
    return "coder" if state["status"] == "running" else END


# --- nodes -------------------------------------------------------------------------------


_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*(/[a-z0-9][a-z0-9-]*)?$")


def _pr_title(state: TaskState) -> str:
    return state.get("pr_title") or state["request"].strip().splitlines()[0][:70]


def _pr_body(state: TaskState, results: list[dict], ci_status: str, ci_summary: str) -> str:
    return render_pr_body(
        state.get("pr_body") or state.get("spec", "")[:3000],
        list(state.get("acceptance_criteria") or []),
        results,
        ci_status,
        ci_summary,
        state.get("depends_on_prs") or (),
    )


def _thread_id(finding: Finding) -> str:
    return finding.kind.removeprefix("open thread ")


def _branch_for(slug: str) -> str | None:
    """The pm's `type/what` name as the branch when it is a sane ref, else None."""
    if not slug or len(slug) > 60 or ".." in slug or not _SLUG.match(slug):
        return None
    return BRANCH_PREFIX + slug


def _attempts(state: TaskState, role: str) -> int:
    return sum(1 for s in state.get("steps", []) if s["role"] == role)


def _box_failed(res: BoxResult) -> bool:
    return res.exit_code != 0 or res.is_error or res.result_text is None


def _tail(text: str | None, limit: int = 2000) -> str:
    return (text or "")[-limit:]


class _Nodes:
    def __init__(
        self,
        runner: BoxRunner,
        settings: Settings,
        github: GitHub | None = None,
        ci_timeout_s: int = 900,
        bot_timeout_s: int = 900,
        limits: Limits | None = None,
        review_poll_s: float = 30,
    ) -> None:
        self.runner = runner
        self.settings = settings
        self.github = github
        self.ci_timeout_s = ci_timeout_s
        self.bot_timeout_s = bot_timeout_s
        self.limits = limits or Limits(state_dir() / "review-limits")
        self.review_poll_s = review_poll_s

    def _run(self, role: str, state: TaskState) -> tuple[BoxResult, int]:
        attempt = _attempts(state, role) + 1
        res = self.runner.run(
            role=role,
            task_id=state["task_id"],
            attempt=attempt,
            repo=Path(state["repo"]),
            system_prompt=system_prompt(role),
            prompt=user_prompt(role, state, self.settings.slack_channel),
            model=self.settings.model(role),
            effort=self.settings.effort(role),
            base=state.get("base_ref") or None,
        )
        return res, attempt

    @staticmethod
    def _update(
        state: TaskState, role: str, attempt: int, res: BoxResult, parsed_ok: bool
    ) -> TaskState:
        step = StepRecord(
            role=role,
            attempt=attempt,
            box=res.box,
            exit_code=res.exit_code,
            duration_s=res.duration_s,
            cost_usd=res.cost_usd,
            log_path=str(res.log_path),
            parsed_ok=parsed_ok,
        )
        update = TaskState(steps=[step])
        # The first box to report the worktree pins it; later ones agree by construction.
        if res.branch and not state.get("branch"):
            update.update(
                branch=res.branch, base_sha=res.base_sha or "", worktree=str(res.worktree or "")
            )
        return update

    def pm(self, state: TaskState) -> TaskState:
        res, attempt = self._run("pm", state)
        report = parse_report(res.result_text, PmReport)
        update = self._update(state, "pm", attempt, res, report is not None)
        if _box_failed(res):
            update["status"] = "failed"
            return update
        update["spec"] = report.spec if report else res.result_text or ""
        fixed = state.get("fixed_criteria") or []
        own = report.acceptance_criteria if report else []
        update["acceptance_criteria"] = fixed + [c for c in dict.fromkeys(own) if c not in fixed]
        if report and self.github is not None and res.branch:
            named = _branch_for(report.slug)
            if named and named != res.branch:
                if self.github.rename_branch(Path(state["repo"]), res.branch, named):
                    update["branch"] = named
        return update

    def architect(self, state: TaskState) -> TaskState:
        res, attempt = self._run("architect", state)
        report = parse_report(res.result_text, ArchitectReport)
        update = self._update(state, "architect", attempt, res, report is not None)
        if _box_failed(res):
            update["status"] = "failed"
            return update
        update["plan"] = report.plan if report else res.result_text or ""
        return update

    def coder(self, state: TaskState) -> TaskState:
        state = {**state, "iteration": state["iteration"] + 1}
        res, attempt = self._run("coder", state)
        report = parse_report(res.result_text, CoderReport)
        update = self._update(state, "coder", attempt, res, report is not None)
        update["iteration"] = state["iteration"]
        if _box_failed(res):
            # QA against a tree the coder never finished burns an iteration for nothing.
            update["status"] = "failed"
            update["coder_summary"] = (
                f"coder box failed (exit {res.exit_code}); see its log. " + _tail(res.result_text)
            )
        elif report:
            update["coder_summary"] = report.summary
            if report.pr_title:
                update["pr_title"] = report.pr_title
            if report.pr_body:
                update["pr_body"] = report.pr_body
            if report.risk in RISK_LABELS:
                update["risk"] = report.risk
            if report.follow_ups:
                update["follow_ups"] = list(report.follow_ups)
        else:
            update["coder_summary"] = _tail(res.result_text)
        return update

    def publish(self, state: TaskState) -> TaskState:
        """Host side, no box: push the branch, keep one draft PR, wait for its checks, then
        write the body from state: what CI left open, and the criteria, none verified yet (qa
        verifies this head next)."""
        assert self.github is not None
        repo, branch = Path(state["repo"]), state["branch"]
        title = _pr_title(state)
        try:
            head = self.github.push(repo, branch)
            pr = self.github.ensure_pr(
                repo, branch, state.get("base_branch") or "main", title, _pr_body(state, [], "", "")
            )
            checks = self.github.wait_checks(repo, pr.number, self.ci_timeout_s)
            self.github.update_pr(
                repo, pr.number, title, _pr_body(state, [], checks.status, checks.summary)
            )
        except PublishError as e:
            return TaskState(status="failed", ci_status="error", ci_summary=str(e))
        summary = checks.summary
        if state.get("risk"):
            try:
                self.github.label_risk(repo, pr.number, state["risk"])
            except PublishError as e:  # a label is not worth failing the task
                summary = f"{summary}\nrisk label: {e}".strip()
        return TaskState(
            pr_url=pr.url,
            pr_number=pr.number,
            ci_status=checks.status,
            ci_summary=summary,
            head=head,
            qa_criteria=[],
        )

    def qa(self, state: TaskState) -> TaskState:
        res, attempt = self._run("qa", state)
        # A verdict from a box that failed (stopped, timed out) is no verdict.
        report = None if _box_failed(res) else parse_report(res.result_text, QaReport)
        update = self._update(state, "qa", attempt, res, report is not None)
        if report:
            update["qa_passed"], update["qa_report"] = report.passed, report.report
            update["qa_criteria"] = [c.model_dump() for c in report.criteria]
            if report.follow_ups:
                update["follow_ups"] = list(report.follow_ups)
            self._write_body(state, update["qa_criteria"])
        else:
            update["qa_passed"] = False
            update["qa_report"] = (
                f"qa gave no verdict (box exit {res.exit_code}). Output tail:\n"
                + _tail(res.result_text)
            )
        if not update["qa_passed"] and state["iteration"] >= state["max_iterations"]:
            update["status"] = "exhausted"
        return update

    def _write_body(self, state: TaskState, results: list[dict]) -> None:
        """The PR body after a qa verdict: its criteria ticked where qa verified them."""
        if self.github is None or not state.get("pr_number"):
            return
        body = _pr_body(state, results, state.get("ci_status", ""), state.get("ci_summary", ""))
        try:
            self.github.update_pr(Path(state["repo"]), state["pr_number"], _pr_title(state), body)
        except PublishError:
            pass  # the verdict stands; the body is rewritten at the next publish or verdict

    def reviewer(self, state: TaskState) -> TaskState:
        started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        res, attempt = self._run("reviewer", state)
        report = None if _box_failed(res) else parse_report(res.result_text, ReviewReport)
        update = self._update(state, "reviewer", attempt, res, report is not None)
        if report:
            update["review_verdict"], update["review_notes"] = report.verdict, report.notes
            if report.follow_ups:
                update["follow_ups"] = list(report.follow_ups)
            if report.risk in RISK_LABELS and report.risk != state.get("risk"):
                update["risk"] = report.risk
                if self.github is not None and state.get("pr_number"):
                    try:
                        self.github.label_risk(Path(state["repo"]), state["pr_number"], report.risk)
                    except PublishError:
                        pass  # the corrected level is still in state and the notes
        else:
            update["review_verdict"] = "changes"
            update["review_notes"] = (
                f"reviewer gave no verdict (box exit {res.exit_code}). Output tail:\n"
                + _tail(res.result_text)
            )
        if update["review_verdict"] == "approve":
            update["status"] = "done"  # the bots node, when there is a PR, may still send it back
            update["reviewed_at"] = started
        if update["review_verdict"] != "approve" and state["iteration"] >= state["max_iterations"]:
            update["status"] = "exhausted"
        return update

    def bots(self, state: TaskState) -> TaskState:
        """Host side, no box. Our approval is not the last word on a PR: CodeRabbit reviews it
        once it is ready, alteos-dave-ai when asked with `@alteos-dave-ai review`, people
        whenever. Their unanswered findings send the task back to the coder; the bots are asked
        until they approve the head, at most `review_asks` times per head. A bot at its usage
        limit is not asked before the reset it named: a human approval lets the PR through."""
        assert self.github is not None
        repo, number = Path(state["repo"]), state["pr_number"]
        update = TaskState(status="done", force_review=False, threads_head="")
        try:
            self.github.mark_ready(repo, number)
        except PublishError:
            pass  # the verdict stands; the PR just stays a draft
        notes: list[str] = []
        force = bool(state.get("force_review"))
        handed = list(state.get("threads_handed") or [])
        # CodeRabbit reviews every push on its own; asking again (--review) waits for no one, and
        # neither does a round that only resolved threads: nothing new was pushed.
        if not force and not state.get("threads_head"):
            try:
                if self.github.bot_present(repo, number):
                    since = state.get("reviewed_at") or now_iso()
                    bot = self.github.wait_bot_review(repo, number, since, self.bot_timeout_s)
                    if bot.status == "actionable":
                        return self._send_back(
                            state,
                            update,
                            f"After approval, {bot.summary}. Read every CodeRabbit comment on "
                            f"PR #{number}.\n\n{REPLY_RULES}",
                            bot.summary,
                        )
                    notes.append(bot.summary)
            except PublishError as e:
                notes.append(f"could not read the review bot: {e}")
        bots = self.settings.review_bots
        asks = list(state.get("review_asks") or [])
        try:
            scan = self._scan(repo, number)
            while True:
                if scan.findings:
                    return self._send_back(
                        state,
                        update,
                        findings_message(scan.findings, number),
                        f"{len(scan.findings)} unanswered review comment(s) on PR #{number}",
                        asks,
                    )
                if not bots or (scan.approved(bots) and not force):
                    who = "a human" if scan.human_approved() else ", ".join(bots)
                    if bots:
                        notes.append(f"{who} approved PR #{number} at {scan.head[:8]}")
                    break
                limited = [(b, self.limits.until(b)) for b in bots if self.limits.until(b)]
                if limited:
                    notes += [
                        f"{b} is at its usage limit until {reset}: no review from it before "
                        "then; a human approval of the PR lets it through"
                        for b, reset in limited
                    ]
                    break
                # A bot that approves nothing while a thread is open: each open thread goes to
                # the coder once, to resolve what its reply settled; what it leaves is yours.
                if scan.refusals and scan.open_threads and not force:
                    fresh = [f for f in scan.open_threads if _thread_id(f) not in handed]
                    if fresh:
                        update["threads_handed"] = handed + [_thread_id(f) for f in fresh]
                        update["threads_head"] = scan.head
                        return self._send_back(
                            state,
                            update,
                            findings_message(tuple(fresh), number),
                            f"{len(fresh)} answered thread(s) still open on PR #{number}",
                            asks,
                            keep_verdict=True,
                        )
                    refusers = ", ".join(r.author for r in scan.refusals)
                    urls = " ".join(f.url for f in scan.open_threads)
                    notes.append(
                        f"{refusers} approves nothing while these threads are open, and they "
                        f"wait on you: {urls}. Resolve them (or answer them) on GitHub, then "
                        f"`claude-graph run --resume {state['task_id']} --review`"
                    )
                    break
                ask_now, waiting = self._who_to_ask(scan, asks, force)
                if not ask_now and not waiting:
                    notes.append(
                        f"{', '.join(bots)} has not approved PR #{number} at {scan.head[:8]} "
                        f"after {self.settings.review_asks} asks, and every point raised is "
                        f"answered; `claude-graph run --resume {state['task_id']} --review` "
                        "asks once more"
                    )
                    break
                for b in ask_now:
                    self.github.ask_review(repo, number, b)
                    asks.append({"bot": b, "head": scan.head, "at": now_iso()})
                force = False
                answered = self._wait_answers(repo, number, asks, scan.head)
                if answered is None:
                    notes.append(
                        f"no review from {', '.join(bots)} within {self.bot_timeout_s} s; "
                        f"resume to check again"
                    )
                    break
                scan = answered
        except PublishError as e:
            notes.append(f"could not read the PR's reviews: {e}")
        update["review_asks"] = asks
        update["bot_review"] = "\n".join(notes)
        return update

    def _scan(self, repo: Path, number: int) -> ReviewScan:
        assert self.github is not None
        scan = self.github.review_scan(repo, number, self.settings.review_bots)
        self.limits.record(scan)
        return scan

    def _who_to_ask(
        self, scan: ReviewScan, asks: list[dict], force: bool
    ) -> tuple[list[str], list[str]]:
        """Bots to ask now, and bots asked about this head that have not answered yet."""
        ask_now, waiting = [], []
        for b in self.settings.review_bots:
            if force:  # asked for again by a person: even an approval is asked about again
                ask_now.append(b)
                continue
            if scan.approved_by(b):
                continue
            mine = [a for a in asks if a["bot"] == b and a["head"] == scan.head]
            last = mine[-1]["at"] if mine else ""
            if not mine:
                ask_now.append(b)
            elif not scan.answered(b, last):
                waiting.append(b)
            elif len(mine) < self.settings.review_asks or any(
                x.bot == b and x.created >= last for x in scan.limits
            ):
                ask_now.append(b)  # an ask that met a (now passed) usage limit does not count
            elif (
                len(mine) <= self.settings.review_asks
                and scan.unresolved == 0
                and any(r.author == b and r.submitted >= last for r in scan.refusals)
            ):
                ask_now.append(b)  # it refused over threads since resolved: one ask past the cap
        return ask_now, waiting

    def _wait_answers(
        self, repo: Path, number: int, asks: list[dict], head: str
    ) -> ReviewScan | None:
        """Poll until every bot asked about `head` has answered since its last ask, a finding
        or a new head turns up, or the wait runs out (None)."""
        deadline = time.monotonic() + self.bot_timeout_s
        last = {a["bot"]: a["at"] for a in asks if a["head"] == head}
        while True:
            scan = self._scan(repo, number)
            if (
                scan.findings
                or scan.head != head
                or all(scan.answered(b, at) for b, at in last.items())
            ):
                return scan
            if time.monotonic() >= deadline:
                return None
            time.sleep(min(self.review_poll_s, max(0.0, deadline - time.monotonic())))

    def _send_back(
        self,
        state: TaskState,
        update: TaskState,
        message: str,
        summary: str,
        asks: list[dict] | None = None,
        keep_verdict: bool = False,
    ) -> TaskState:
        update["status"] = "running"
        if not keep_verdict:  # resolving a thread is not a change the review asked for
            update["review_verdict"] = "changes"
        update["review_notes"] = f"{state.get('review_notes', '')}\n\n{message}".strip()
        update["bot_review"] = summary
        if asks is not None:
            update["review_asks"] = asks
        if state["iteration"] >= state["max_iterations"]:
            update["status"] = "exhausted"
        return update
