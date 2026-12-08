"""The project driver: build a planned project's tasks one at a time, in dependency order.

Each task runs through the unchanged per-task graph. After every node the driver mirrors the
task's graph state into the project record and its panel document. Nothing is ever merged.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from claude_graph.boxes import BoxRunner
from claude_graph.config import Settings
from claude_graph.github import GitHub, PublishError
from claude_graph.graph import build_graph
from claude_graph.project.panel import ensure_panel, render_project, update_project
from claude_graph.project.plan import (
    ancestors,
    project_slug,
    records_from_report,
    same_repo_base,
    topo_order,
)
from claude_graph.project.planner import (
    FOLLOW_SEP,
    FoldError,
    FollowUpError,
    collect_follow_ups,
    fold_project,
    list_repos,
    pending_follow_ups,
    plan_project,
)
from claude_graph.project.record import (
    ANSWERED,
    FINISHED,
    SATISFIED,
    Objective,
    ProjectRecord,
    TaskRecord,
    has_answers,
    list_records,
    load_record,
    pid_path,
    project_lock,
    record_path,
    save_record,
    unanswered,
)
from claude_graph.running import (
    RunError,
    branch_exists,
    drive,
    free_id,
    live_pid,
    make_slug,
    release_pid,
    reopen,
    thread_config,
)
from claude_graph.state import DEFAULT_MAX_ITERATIONS, MAX_TASK_ID, TaskState, initial_state

EXIT_DONE, EXIT_BLOCKED, EXIT_ANSWERS, EXIT_GATED = 0, 1, 2, 3
MAX_REASON = 200
PR_CLOSED = "PR closed without merging; reopen it or cancel the task"
PROJECT_SLUG_MAX = 40  # what plan.PROJECT_SLUG allows


class DriverBusy(Exception):
    pass


def _stderr(line: str) -> None:
    print(line, file=sys.stderr)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- pure helpers ----------------------------------------------------------------------


def graph_id(slug: str, task_id: str, taken: Callable[[str], bool]) -> str:
    """`<slug>-<task id>`, the slug cut so the id fits MAX_TASK_ID even with a `-NN` suffix."""
    head = slug[: MAX_TASK_ID - len(task_id) - 1 - 3].rstrip("-")
    return free_id(f"{head}-{task_id}", taken)


def _first_line(text: str | None) -> str:
    lines = (text or "").strip().splitlines()
    return lines[0].strip() if lines else ""


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def blocked_reason(values: TaskState) -> str:
    """Why a failed or exhausted graph stopped, in one line of at most MAX_REASON chars."""
    steps = values.get("steps") or []
    role = steps[-1]["role"] if steps else "pm"
    code = steps[-1]["exit_code"] if steps else 0
    if values.get("status") == "exhausted":
        cap = values.get("max_iterations", 0)
        notes = values.get("qa_report") if role == "qa" else None
        notes = notes or values.get("review_notes") or values.get("qa_report")
        hint = f"; resume with --max-iterations > {cap}"
        head = f"used its {cap} coder runs; last {role}: {_first_line(notes)}"
        return _clip(head, MAX_REASON - len(hint)) + hint
    # a box that failed after an earlier publish error is the box's failure, not publish's
    if values.get("ci_status") == "error" and code == 0:
        return _clip(f"publish failed: {_first_line(values.get('ci_summary'))}", MAX_REASON)
    task_id = values.get("task_id", "")
    return _clip(
        f"{role} box failed (exit {code}); see: claude-graph logs {task_id} {role}", MAX_REASON
    )


def _board_status(graph_status: str, finished: bool) -> str:
    """The panel column for a graph status. `done` is final only once the graph has ended:
    the bots step after the reviewer can still send the task back to the coder."""
    if graph_status in ("failed", "exhausted"):
        return "blocked"
    if graph_status == "done" and finished:
        return "in-review"
    return "in-progress"


def _waiting_on(record: ProjectRecord, task: TaskRecord) -> list[str]:
    return [d for d in task.depends_on if record.task(d).status not in SATISFIED]


def _promotable(record: ProjectRecord, task: TaskRecord) -> bool:
    """A draft with a repo, no open question of its own and none up its dependency chain, and
    no answer of its own the fold has not taken yet."""
    if task.status != "draft" or not task.target_repo or unanswered(task) or has_answers(task):
        return False
    return not any(
        unanswered(record.task(a))
        for a in ancestors(record.tasks, task.id)
        if record.task(a).status != "cancelled"
    )


def _runnable(
    record: ProjectRecord, task: TaskRecord, tried: set[str], reopen_exhausted: bool
) -> bool:
    """Whether this run should build (or continue, or retry) the task now. A task that already
    ran in this run is not runnable again: a failure would otherwise loop forever. A task with
    an answer the fold has not taken yet waits for that fold; one with an open question or no
    repo is never built."""
    if task.id in tried or has_answers(task) or unanswered(task) or not task.target_repo:
        return False
    retry = task.status == "blocked" and (
        task.graph_status == "failed" or (task.graph_status == "exhausted" and reopen_exhausted)
    )
    if task.status not in ("ready", "in-progress") and not retry:
        return False
    return not _waiting_on(record, task)


def _pick(record: ProjectRecord, tried: set[str], reopen_exhausted: bool) -> TaskRecord | None:
    for task_id in topo_order(record.tasks):
        task = record.task(task_id)
        if _runnable(record, task, tried, reopen_exhausted):
            return task
    return None


def _answers_to_fold(record: ProjectRecord) -> bool:
    """A cancelled task may keep its questions; they are never folded."""
    return any(has_answers(t) for t in record.tasks if t.status != "cancelled")


def _waits_promotion(record: ProjectRecord, task: TaskRecord) -> bool:
    return record.gated and task.status == "draft" and not unanswered(task)


def _exit_code(record: ProjectRecord) -> int:
    if all(t.status in FINISHED for t in record.tasks):
        return EXIT_DONE
    if any(t.status == "blocked" for t in record.tasks):
        return EXIT_BLOCKED
    if any(_waits_promotion(record, t) for t in record.tasks):
        return EXIT_GATED
    return EXIT_ANSWERS


def _task_line(record: ProjectRecord, task: TaskRecord) -> str:
    detail = ""
    if task.status in ("in-review", "done"):
        detail = task.pr_url
    elif task.status == "blocked":
        detail = task.blocked_reason
    elif _waits_promotion(record, task):
        detail = "waiting for promotion"
    elif task.status in ("ready", "draft") and _waiting_on(record, task):
        detail = f"waiting on {', '.join(_waiting_on(record, task))}"
    line = f"{task.id} {task.status}"
    return f"{line}: {detail}" if detail else line


def summary(record: ProjectRecord) -> str:
    """One line per task, its open questions under it, and how to answer them."""
    lines = [f"project {record.slug}: {record.title} ({record.status})"]
    asking = False
    for task in record.tasks:
        lines.append(_task_line(record, task))
        if task.status == "draft":
            questions = unanswered(task)
            asking = asking or bool(questions)
            lines += [f"  {q}" for _, q in questions]
    if asking:
        lines.append(
            f"answer with: claude-graph answer --project {record.slug}, "
            "or in the dashboard (claude-graph ui --actions)"
        )
    return "\n".join(lines)


# --- the driver ------------------------------------------------------------------------


@dataclass
class Driver:
    state: Path
    planner_runner: BoxRunner
    task_runner: BoxRunner
    github: GitHub
    checkpointer: Any
    settings_for: Callable[[Path], Settings]
    repos_root: Path
    ci_timeout_s: int = 900
    bot_timeout_s: int = 900
    say: Callable[[str], None] = _stderr
    review_dir: Path | None = None
    review_poll_s: float = 30

    # drafted follow-ups promoted in this run; run() resets it
    _follow_ups_promoted: int = field(default=0, init=False, repr=False)

    def create(
        self, request: str, panel: Path, gated: bool, max_iterations: int | None
    ) -> ProjectRecord:
        """Plan the request and save it as a project, every task `draft`. A PlanError leaves
        nothing behind."""
        now = datetime.now(UTC)
        report = plan_project(
            self.planner_runner,
            self.settings_for(self.repos_root),
            request=request,
            repos=list_repos(self.repos_root),
            root=self.repos_root,
            today=now.date().isoformat(),
            log_id=make_slug(request)[:20] + "-" + now.strftime("%m%d%H%M%S"),
        )
        panel = ensure_panel(panel)

        def taken(slug: str) -> bool:
            return record_path(self.state, slug).exists() or (panel / "projects" / slug).exists()

        base = project_slug(report.project.slug, report.project.title)
        if taken(base):  # leave room for `-NN`, so the slug stays a valid PROJECT_SLUG
            base = base[: PROJECT_SLUG_MAX - 3].rstrip("-")
        slug = free_id(base, taken)
        stamp = _now()
        obj = report.objective
        record = ProjectRecord(
            slug=slug,
            title=report.project.title,
            description=report.project.description,
            context=report.project.context,
            request=request,
            objective=Objective(
                goal=obj.goal,
                why_now=obj.why_now,
                done_when=list(obj.done_when),
                not_doing=list(obj.not_doing),
            ),
            tasks=records_from_report(report),
            panel=str(panel),
            gated=gated,
            max_iterations=max_iterations,
            created=stamp,
            updated=stamp,
        )
        with project_lock(self.state, slug):
            save_record(self.state, record)
            render_project(record)
        return record

    def run(self, slug: str, max_iterations: int | None = None, gated: bool | None = None) -> int:
        """Build every runnable task, then print the summary and return the exit code."""
        self._load(slug)
        self._follow_ups_promoted = 0  # per run: see _promote
        pid_file = pid_path(self.state, slug)
        self._claim(slug, pid_file)
        try:
            if max_iterations is not None or gated is not None:
                update_project(self.state, slug, _overrides(max_iterations, gated))
            try:
                self.check_merged(slug)
            except PublishError as e:
                self.say(f"could not check merged pull requests: {e}")
            tried: set[str] = set()
            while True:
                try:
                    if self.fold_if_answered(slug):
                        continue  # every answer is folded before anything is promoted or started
                except FoldError as e:
                    self.say(
                        f"fold failed: {e}; the answers are kept — "
                        f"claude-graph do --resume --project {slug} folds again"
                    )
                    return EXIT_BLOCKED
                self._promote(slug)
                task = _pick(self._load(slug), tried, max_iterations is not None)
                if task is None:
                    if self.finish_or_continue(slug, tried, max_iterations):
                        break
                    continue
                self._run_task(slug, task.id, max_iterations)
                tried.add(task.id)
            self.collect_follow_ups(slug)
            record = self._load(slug)
            print(summary(record))
            return _exit_code(record)
        finally:
            release_pid(pid_file)

    def fold_if_answered(self, slug: str) -> bool:
        """Fold the saved answers back into the plan. The fold box runs outside the lock, so an
        answer or a promotion can land meanwhile: then the outcome is dropped and the next pass
        folds again."""
        record = self._load(slug)
        if not _answers_to_fold(record):
            return False
        statuses = [t.status for t in record.tasks]
        outcome = fold_project(
            self.planner_runner,
            self.settings_for(self.repos_root),
            record=record,
            repos=list_repos(self.repos_root),
            root=self.repos_root,
        )

        def change(rec: ProjectRecord) -> None:
            rec.fold_runs += outcome.boxes
            unchanged = [t.status for t in rec.tasks] == statuses
            if unchanged and [t.open_questions for t in rec.tasks] == outcome.seen:
                rec.tasks = outcome.tasks

        update_project(self.state, slug, change)
        for line in outcome.lines:
            self.say(line)
        return True

    def collect_follow_ups(self, slug: str) -> None:
        """Decide the follow-ups the builders listed: draft a task, add the entry to an
        unstarted one, or skip it. The box runs outside the lock; its outcome lands only if no
        task's follow-ups or status moved meanwhile, else the next run decides again."""
        record = self._load(slug)
        if not any(pending_follow_ups(t) for t in record.tasks if t.status != "cancelled"):
            return
        before = [(t.id, t.status) for t in record.tasks]
        try:
            outcome = collect_follow_ups(
                self.planner_runner,
                self.settings_for(self.repos_root),
                record=record,
                repos=list_repos(self.repos_root),
                root=self.repos_root,
            )
        except FollowUpError as e:
            self.say(f"follow-ups not collected: {e}; the next run decides them")
            return

        def change(rec: ProjectRecord) -> None:
            rec.followup_runs += outcome.boxes
            same = [(t.id, t.status) for t in rec.tasks] == before
            if same and [list(t.follow_ups) for t in rec.tasks] == outcome.seen:
                rec.tasks = outcome.tasks

        update_project(self.state, slug, change)
        drafted = sum(
            f.split(FOLLOW_SEP, 1)[1].startswith("drafted ")
            for t in outcome.tasks
            for f in t.follow_ups
            if FOLLOW_SEP in f
        )
        self.say(f"follow-ups collected: {drafted} drafted")

    def finish_or_continue(
        self, slug: str, tried: set[str], max_iterations: int | None = None
    ) -> bool:
        """With nothing left to pick: True once our pid file is gone, False when an answer or a
        runnable task arrived. Deciding and unlinking share the lock, and the UI saves an answer
        before it looks for a driver, so the answer is folded by us or by a driver it starts."""
        with project_lock(self.state, slug):
            record = self._load(slug)
            if _answers_to_fold(record) or _pick(record, tried, max_iterations is not None):
                return False
            release_pid(pid_path(self.state, slug))
            return True

    def check_merged(self, slug: str) -> None:
        """An in-review task whose PR merged is done; one whose PR closed unmerged is blocked
        until the PR is reopened. With every task done or cancelled, so is the project."""
        record = self._load(slug)
        moved = {}
        for t in record.tasks:
            if _pr_can_move(t):
                state = self.github.pr_state(self.repos_root / t.target_repo, t.pr_number)
                status, reason = _after_pr(state)
                if status != t.status:
                    moved[t.id] = (t.status, t.pr_number, status, reason)
        if not moved and (record.status == "done" or not _all_closed(record)):
            return

        def change(rec: ProjectRecord) -> None:
            for task_id, (was, number, status, reason) in moved.items():
                task = rec.task(task_id)
                if task.status == was and task.pr_number == number:
                    task.status, task.blocked_reason = status, reason
            if _all_closed(rec):
                rec.status = "done"

        update_project(self.state, slug, change)

    # --- internals ---------------------------------------------------------------------

    def _load(self, slug: str) -> ProjectRecord:
        record = load_record(self.state, slug)
        if record is None:
            raise KeyError(slug)
        return record

    def _claim(self, slug: str, pid_file: Path) -> None:
        """Write our pid, refusing while another driver of this project is alive. Under the
        project lock, so two drivers never both take over the same stale pid file."""
        with project_lock(self.state, slug):
            for attempt in (1, 2):
                holder = live_pid(pid_file)
                if holder:
                    raise DriverBusy(f"project {slug} already has a running driver (pid {holder})")
                try:
                    fd = os.open(pid_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                except FileExistsError:
                    if attempt == 2:
                        raise DriverBusy(f"project {slug}: could not claim {pid_file}") from None
                    pid_file.unlink(missing_ok=True)  # stale: its driver is gone
                    continue
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(str(os.getpid()))
                return

    def _promote(self, slug: str) -> None:
        """Straight mode: every fully answered draft becomes ready."""
        record = self._load(slug)
        if record.gated or not any(_promotable(record, t) for t in record.tasks):
            return

        cap = self.settings_for(self.repos_root).follow_ups_per_run

        def change(rec: ProjectRecord) -> None:
            for task in rec.tasks:
                if rec.gated or not _promotable(rec, task):
                    continue
                if task.follow_up_of:  # a review can leave a dozen: a few per run
                    if self._follow_ups_promoted >= cap:
                        continue
                    self._follow_ups_promoted += 1
                task.status = "ready"

        update_project(self.state, slug, change)

    def _task_pid(self, gid: str) -> Path:
        return self.state / "tasks" / f"{gid}.pid"

    def _hold(self, gid: str, held: list[Path]) -> int | None:
        """Claim the task's pid file, the one `claude-graph run` checks and writes, so a
        `run --resume` of it is refused meanwhile. Returns the pid of another live orchestrator
        holding it instead."""
        pid_file = self._task_pid(gid)
        holder = live_pid(pid_file)
        if holder and holder != os.getpid():
            return holder
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
        held.append(pid_file)
        return None

    def _run_task(self, slug: str, task_id: str, max_iterations: int | None = None) -> None:
        """Start, continue or retry one task's graph and mirror it into the record; skip it
        while another orchestrator (a `run --resume`) drives that graph."""
        record = self._load(slug)
        task = record.task(task_id)
        held: list[Path] = []
        try:
            holder = self._hold(task.graph_task, held) if task.graph_task else None
            if holder:
                self.say(f"{task_id} {task.graph_task}: skipped, already running (pid {holder})")
                return
            self._drive_task(slug, record, task, held, max_iterations)
        finally:
            for pid_file in held:
                release_pid(pid_file)

    def _drive_task(
        self,
        slug: str,
        record: ProjectRecord,
        task: TaskRecord,
        held: list[Path],
        max_iterations: int | None,
    ) -> None:
        """The task's graph run; a new graph's pid file joins `held`."""
        task_id = task.id
        repo = self.repos_root / task.target_repo
        graph = build_graph(
            self.task_runner,
            self.settings_for(repo),
            checkpointer=self.checkpointer,
            github=self.github,
            ci_timeout_s=self.ci_timeout_s,
            bot_timeout_s=self.bot_timeout_s,
            review_dir=self.review_dir or self.state / "review-limits",
            review_poll_s=self.review_poll_s,
        )
        snapshot = graph.get_state(thread_config(task.graph_task)) if task.graph_task else None
        state: TaskState | None = None
        if snapshot is None or not snapshot.values:
            gid, state = self._start(record, task, repo, graph, held)
            cfg = thread_config(gid)
        else:
            cfg = thread_config(task.graph_task)
            values = snapshot.values
            status = values["status"]
            if snapshot.next:
                self.say(f"{task_id} {task.graph_task}: resuming at {', '.join(snapshot.next)}")
            elif status == "failed":
                reopen(graph, cfg, values, max_iterations)
                self.say(f"{task_id} {task.graph_task}: retrying")
            elif status == "exhausted":
                try:  # refused unless this run raised the cap
                    reopen(graph, cfg, values, max_iterations)
                except RunError:
                    self._exhausted(slug, task_id, values["max_iterations"])
                    return
                self.say(f"{task_id} {task.graph_task}: reopened with {max_iterations} coder runs")
            else:  # done: the graph ended after its last write here
                self._mirror(slug, task_id, values, finished=True)
                return
        drive(graph, state, cfg, self.state, on_values=lambda v: self._mirror(slug, task_id, v))
        final = graph.get_state(cfg)
        self._mirror(slug, task_id, final.values, finished=not final.next)

    def _start(
        self, record: ProjectRecord, task: TaskRecord, repo: Path, graph: Any, held: list[Path]
    ) -> tuple[str, TaskState]:
        """The first state of a task's graph; marks the task in-progress."""
        gid = graph_id(
            record.slug,
            task.id,
            lambda g: (
                bool(graph.get_state(thread_config(g)).values)
                or branch_exists(repo, g)
                or bool(live_pid(self._task_pid(g)))
            ),
        )
        self._hold(gid, held)  # free: no live orchestrator holds it (above)
        ancestor = same_repo_base(record.tasks, task.id)
        # a merged ancestor's branch may be gone, and its change is on the default branch
        if ancestor and record.task(ancestor).status != "done":
            base_ref = base_branch = record.task(ancestor).branch
        else:
            self.github.fetch(repo)
            base_branch = self.github.default_branch(repo)
            base_ref = f"origin/{base_branch}"
        depends_on_prs = [
            dep.pr_url
            for dep in (record.task(d) for d in task.depends_on)
            if dep.target_repo != task.target_repo and dep.pr_url
        ]
        request = (
            f"{task.title}\n\n{task.context}\n\n"
            f"Task {task.id} of project {record.title} ({record.slug})."
        )
        answers = [n.removeprefix(ANSWERED) for n in task.notes if n.startswith(ANSWERED)]
        if answers:  # the builders never see the notes, only this request
            request += "\n\n## Answers from the user\n\n" + "\n".join(f"- {a}" for a in answers)
        state = initial_state(
            task_id=gid,
            request=request,
            repo=str(repo),
            max_iterations=record.max_iterations or DEFAULT_MAX_ITERATIONS,
            publish=True,
            base_branch=base_branch,
            base_ref=base_ref,
            fixed_criteria=task.acceptance_criteria,
            depends_on_prs=depends_on_prs,
            project=record.slug,
            panel_task=f"/projects/{record.slug}/tasks/{task.id}.md",
        )

        def change(rec: ProjectRecord) -> None:
            t = rec.task(task.id)
            t.status, t.graph_task, t.graph_status = "in-progress", gid, "running"
            t.blocked_reason = ""

        update_project(self.state, record.slug, change)
        self.say(f"{task.id} {gid}: building in {task.target_repo} on {base_ref}")
        return gid, state

    def _mirror(self, slug: str, task_id: str, values: TaskState, finished: bool = False) -> None:
        """Copy the graph's state onto the task: column, branch, PR and why it stopped."""
        graph_status = values.get("status", "running")
        board = _board_status(graph_status, finished)
        reason = blocked_reason(values) if board == "blocked" else ""

        def change(rec: ProjectRecord) -> None:
            task = rec.task(task_id)
            for key in ("branch", "pr_url", "pr_number"):
                if values.get(key):
                    setattr(task, key, values[key])
            task.graph_status = graph_status
            task.status = board
            known = {f.split(FOLLOW_SEP, 1)[0] for f in task.follow_ups}
            for item in values.get("follow_ups") or []:
                if item not in known:
                    task.follow_ups.append(item)
                    known.add(item)
            task.blocked_reason = reason
            if board == "in-review":
                task.result = f"PR {values.get('pr_url', '')}, approved by the reviewer"

        update_project(self.state, slug, change)

    def _exhausted(self, slug: str, task_id: str, cap: int) -> None:
        def change(rec: ProjectRecord) -> None:
            task = rec.task(task_id)
            task.status, task.graph_status = "blocked", "exhausted"
            task.blocked_reason = f"used its {cap} coder runs; resume with --max-iterations > {cap}"

        update_project(self.state, slug, change)


def _pr_can_move(task: TaskRecord) -> bool:
    """A task its PR's state can still move: in review, or blocked on its PR closing."""
    closed = task.status == "blocked" and task.blocked_reason == PR_CLOSED
    return bool(task.pr_number) and (task.status == "in-review" or closed)


def merge_sweep(state: Path, check: Callable[[str], None]) -> list[str]:
    """Run `check` (a driver's check_merged) for each project with a PR that can still move a
    task, and return their slugs. One GitHub cannot answer now waits for the next sweep."""
    swept = []
    for record in list_records(state):
        if not any(_pr_can_move(t) for t in record.tasks):
            continue
        try:
            check(record.slug)
        except PublishError:
            continue
        swept.append(record.slug)
    return swept


def _after_pr(state: str) -> tuple[str, str]:
    """A built task's column and blocked reason for its PR's state."""
    if state == "MERGED":
        return "done", ""
    if state == "CLOSED":
        return "blocked", PR_CLOSED
    return "in-review", ""


def _all_closed(record: ProjectRecord) -> bool:
    return all(t.status in ("done", "cancelled") for t in record.tasks)


def _overrides(max_iterations: int | None, gated: bool | None) -> Callable[[ProjectRecord], None]:
    def change(record: ProjectRecord) -> None:
        if max_iterations is not None:
            record.max_iterations = max_iterations
        if gated is not None:
            record.gated = gated

    return change
