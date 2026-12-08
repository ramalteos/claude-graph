"""The planner and fold boxes: split a request into tasks, fold the user's answers back.

Both run read-only in the repos root without a worktree, each with one retry that carries the
host's objections. Nothing a box reports is used before the host has validated it.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path

from claude_graph.boxes import BoxResult, BoxRunner
from claude_graph.config import Settings
from claude_graph.project.plan import records_from_report, validate
from claude_graph.project.record import (
    ANSWER_SEP,
    ANSWERED,
    STARTED,
    ProjectRecord,
    TaskRecord,
    split_question,
    unanswered,
)
from claude_graph.reports import (
    FoldedTask,
    FoldReport,
    FollowUpDecision,
    FollowUpsReport,
    PlannerReport,
    parse_report,
)
from claude_graph.roles import system_prompt

_UNSTARTED = frozenset({"draft", "ready"})
_BUILT_RULE = (
    "Tasks with status in-progress, in-review, done or blocked are built: "
    "you may only give them a note."
)
_UNPARSEABLE = "no valid report: end with exactly one fenced json block in the report schema"


class PlanError(Exception):
    pass


class FoldError(Exception):
    pass


class FollowUpError(Exception):
    """The followups box gave no usable report, twice."""


@dataclass
class FollowUpsOutcome:
    tasks: list[TaskRecord]  # the whole new task list, validated
    seen: list[list[str]]  # every task's follow_ups as the box saw them
    boxes: int  # boxes run (1 or 2)


@dataclass
class FoldOutcome:
    tasks: list[TaskRecord]  # the whole new task list, validated
    lines: list[str]  # report lines for the terminal
    seen: list[list[str]]  # every task's open_questions as the fold saw them
    boxes: int  # boxes run (1 or 2)


def list_repos(root: Path) -> dict[str, str]:
    """Git repos directly under `root`, minus `_`/`.` dirs: name -> first README line."""
    return {
        child.name: _readme_line(child)
        for child in sorted(root.iterdir())
        if child.is_dir() and child.name[0] not in "_." and (child / ".git").exists()
    }


def _readme_line(repo: Path) -> str:
    readme = next((p for p in sorted(repo.glob("README*")) if p.is_file()), None)
    if readme is None:
        return ""
    for line in readme.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()
    return ""


# --- prompts ---------------------------------------------------------------------------


def planner_prompt(request: str, repos: dict[str, str], today: str) -> str:
    return (
        f"# Request\n\n{request.strip()}\n\n## Repositories\n\n{_repo_lines(repos)}\n\n"
        f"Today: {today}"
    )


def fold_prompt(record: ProjectRecord, repos: dict[str, str]) -> str:
    goal = record.objective
    parts = [f"# Project {record.slug}: {record.title}", "", record.description]
    parts += ["", "## Request", "", record.request.strip()]
    if record.context:
        parts += ["", "## Context", "", record.context]
    parts += ["", "## Objective", "", f"Goal: {goal.goal}"]
    parts += [f"Done when: {_joined(goal.done_when, '; ')}"]
    parts += [f"Not doing: {_joined(goal.not_doing, '; ')}"]
    parts += ["", "## Tasks"]
    for task in record.tasks:
        parts += ["", *_task_lines(task)]
    parts += ["", "## Repositories", "", _repo_lines(repos), "", "## Built tasks", "", _BUILT_RULE]
    return "\n".join(parts)


def _task_lines(task: TaskRecord) -> list[str]:
    lines = [
        f"### {task.id}: {task.title}",
        f"Status: {task.status}",
        f"Repo: {task.target_repo or '(not chosen)'}",
        f"Depends on: {_joined(task.depends_on)}",
        f"Description: {task.description}",
        f"Context: {task.context or '(none)'}",
        "Acceptance criteria:",
        *(f"- {c}" for c in task.acceptance_criteria),
        "Questions:" if task.open_questions else "Questions: (none)",
    ]
    for q in task.open_questions:
        question, answer = split_question(q)
        lines += [f"- {question}", f"  Answer: {answer}" if answer is not None else "  (open)"]
    return lines


def _repo_lines(repos: dict[str, str]) -> str:
    lines = (f"- {n} — {line}" if line else f"- {n}" for n, line in repos.items())
    return "\n".join(lines) or "(none)"


def _joined(items: list[str], sep: str = ", ") -> str:
    return sep.join(items) or "(none)"


def _rejected(prompt: str, errors: list[str]) -> str:
    listed = "\n".join(f"- {e}" for e in errors)
    return (
        f"{prompt}\n\n## Your previous report was rejected\n\n{listed}\n\n"
        "Fix every point and report again."
    )


# --- boxes -----------------------------------------------------------------------------


def _run_box(
    runner: BoxRunner,
    settings: Settings,
    *,
    role: str,
    task_id: str,
    attempt: int,
    root: Path,
    prompt: str,
) -> BoxResult:
    return runner.run(
        role=role,
        task_id=task_id,
        attempt=attempt,
        repo=root,
        system_prompt=system_prompt(role),
        prompt=prompt,
        model=settings.model(role),
        effort=settings.effort(role),
        worktree=False,
    )


def _failure(res: BoxResult, role: str) -> str | None:
    if res.exit_code != 0 or res.is_error or res.result_text is None:
        return f"the {role} box failed (exit {res.exit_code})"
    return None


def plan_project(
    runner: BoxRunner,
    settings: Settings,
    *,
    request: str,
    repos: dict[str, str],
    root: Path,
    today: str,
    log_id: str,
) -> PlannerReport:
    base = planner_prompt(request, repos, today)
    errors: list[str] = []
    for attempt in (1, 2):
        prompt = base if attempt == 1 else _rejected(base, errors)
        res = _run_box(
            runner,
            settings,
            role="planner",
            task_id=log_id,
            attempt=attempt,
            root=root,
            prompt=prompt,
        )
        failed = _failure(res, "planner")
        report = None if failed else parse_report(res.result_text, PlannerReport)
        if report is None:
            errors = [failed or _UNPARSEABLE]
            continue
        errors = _plan_errors(records_from_report(report), repos)
        if not errors:
            return report
    raise PlanError("; ".join(errors))


def _plan_errors(tasks: list[TaskRecord], repos: dict[str, str]) -> list[str]:
    """`validate`, plus: a fresh plan's question with the separator would read as answered."""
    errors = validate(tasks, repos)
    for task in tasks:
        if any(ANSWER_SEP in q for q in task.open_questions):
            err = f"{task.id}: an open question must not contain '{ANSWER_SEP}'"
            if err not in errors:
                errors.append(err)
    return errors


def fold_project(
    runner: BoxRunner,
    settings: Settings,
    *,
    record: ProjectRecord,
    repos: dict[str, str],
    root: Path,
) -> FoldOutcome:
    seen = [list(t.open_questions) for t in record.tasks]
    base = fold_prompt(record, repos)
    errors: list[str] = []
    for n in (1, 2):
        prompt = base if n == 1 else _rejected(base, errors)
        res = _run_box(
            runner,
            settings,
            role="fold",
            task_id=record.slug[:33],
            attempt=record.fold_runs + n,
            root=root,
            prompt=prompt,
        )
        failed = _failure(res, "fold")
        report = None if failed else parse_report(res.result_text, FoldReport)
        if report is None:
            errors = [failed or _UNPARSEABLE]
            continue
        tasks, lines = apply_fold(record, report)
        known = {t.id for t in record.tasks}
        errors = validate(tasks, repos)
        errors += [f"fold: unknown task {e.id}" for e in report.tasks if e.id not in known]
        if not errors:
            return FoldOutcome(tasks=tasks, lines=lines, seen=seen, boxes=n)
    raise FoldError("; ".join(errors))


# --- applying a fold -------------------------------------------------------------------


def apply_fold(record: ProjectRecord, report: FoldReport) -> tuple[list[TaskRecord], list[str]]:
    """The record's tasks with the fold applied, on a copy, and the terminal lines it earned.
    Entries for unknown ids are skipped: `fold_project` reports them."""
    tasks = copy.deepcopy(record.tasks)
    for task in tasks:
        task.notes += [f"{ANSWERED}{q}" for q in task.open_questions if _answered(q)]
        task.open_questions = _open(task.open_questions)
    by_id = {t.id: t for t in tasks}
    lines: list[str] = []
    for entry in report.tasks:
        task = by_id.get(entry.id)
        if task is None:
            continue
        fields = _folded_fields(entry)
        if task.status in _UNSTARTED:
            if entry.cancelled:
                task.status, task.result = "cancelled", entry.reason
            else:
                for name, value in fields.items():
                    setattr(task, name, value)
        elif task.status in STARTED:
            changed = [n for n, v in fields.items() if getattr(task, n) != v]
            changed += ["cancelled"] if entry.cancelled else []
            if entry.note or changed:
                task.notes.append(
                    f"after build: {entry.note or 'the plan changed: ' + ', '.join(changed)}"
                )
                lines.append(f"an answer changed {task.id} after it was built — check its PR")
    for task in tasks:  # a question holds back its task, even one already promoted
        if task.status == "ready" and (unanswered(task) or not task.target_repo):
            task.status = "draft"
    return tasks, lines


def _folded_fields(entry: FoldedTask) -> dict[str, object]:
    return {
        "title": entry.title,
        "context": entry.context,
        "acceptance_criteria": list(entry.acceptance_criteria),
        "target_repo": entry.target_repo,
        "depends_on": list(entry.depends_on),
        "open_questions": _open(entry.open_questions),
    }


def _answered(q: str) -> bool:
    return split_question(q)[1] is not None


def _open(questions: list[str]) -> list[str]:
    return [q for q in questions if not _answered(q)]


# --- follow-ups --------------------------------------------------------------------------

FOLLOW_SEP = ANSWER_SEP  # "<what> --- <what became of it>"


def pending_follow_ups(task: TaskRecord) -> list[tuple[int, str]]:
    """A task's follow-ups nobody has decided yet, numbered from 1 as in its list."""
    return [(n, f) for n, f in enumerate(task.follow_ups, 1) if FOLLOW_SEP not in f]


def follow_ups_prompt(record: ProjectRecord, repos: dict[str, str]) -> str:
    parts = [f"# Project {record.slug}: {record.title}", "", record.description, "", "## Tasks"]
    for task in record.tasks:
        parts += ["", *_task_lines(task)]
    parts += ["", "## Follow-ups to decide"]
    for task in record.tasks:
        if task.status == "cancelled":
            continue
        parts += [f"- {task.id} entry {n}: {text}" for n, text in pending_follow_ups(task)]
    parts += ["", "## Repositories", "", _repo_lines(repos)]
    return "\n".join(parts)


def collect_follow_ups(
    runner: BoxRunner,
    settings: Settings,
    *,
    record: ProjectRecord,
    repos: dict[str, str],
    root: Path,
) -> FollowUpsOutcome:
    seen = [list(t.follow_ups) for t in record.tasks]
    base = follow_ups_prompt(record, repos)
    errors: list[str] = []
    for n in (1, 2):
        res = _run_box(
            runner,
            settings,
            role="followups",
            task_id=record.slug[:33],
            attempt=record.followup_runs + n,
            root=root,
            prompt=base if n == 1 else _rejected(base, errors),
        )
        failed = _failure(res, "followups")
        report = None if failed else parse_report(res.result_text, FollowUpsReport)
        if report is None:
            errors = [failed or _UNPARSEABLE]
            continue
        tasks, errors = apply_follow_ups(record, report)
        errors += validate(tasks, repos)
        if not errors:
            return FollowUpsOutcome(tasks=tasks, seen=seen, boxes=n)
    raise FollowUpError("; ".join(errors))


def apply_follow_ups(
    record: ProjectRecord, report: FollowUpsReport
) -> tuple[list[TaskRecord], list[str]]:
    """The record's tasks with each decision applied, on a copy, and what did not fit. A drafted
    task is a draft that names its source; an added entry goes into a task not started yet."""
    tasks = copy.deepcopy(record.tasks)
    by_id = {t.id: t for t in tasks}
    errors: list[str] = []
    for d in report.decisions:
        source = by_id.get(d.task)
        where = f"{d.task} entry {d.entry}"
        if source is None:
            errors.append(f"followups: unknown task {d.task}")
            continue
        if not 1 <= d.entry <= len(source.follow_ups):
            errors.append(f"followups: {d.task} has no entry {d.entry}")
            continue
        text = source.follow_ups[d.entry - 1]
        if FOLLOW_SEP in text:
            errors.append(f"followups: {where} is already decided")
            continue
        mark = _follow_up_mark(d, text, by_id, tasks, errors)
        if mark:
            source.follow_ups[d.entry - 1] = f"{text}{FOLLOW_SEP}{mark}"
    return tasks, errors


def _follow_up_mark(
    d: FollowUpDecision,
    text: str,
    by_id: dict[str, TaskRecord],
    tasks: list[TaskRecord],
    errors: list[str],
) -> str:
    where = f"{d.task} entry {d.entry}"
    if d.action == "skip":
        if not d.why.strip():
            errors.append(f"followups: skipping {where} needs why")
            return ""
        return f"skipped: {d.why.strip()}"
    if d.action == "add":
        into = by_id.get(d.into)
        if into is None:
            errors.append(f"followups: unknown task {d.into or '(none)'} to add {where} to")
            return ""
        if into.status not in _UNSTARTED:
            errors.append(f"followups: {d.into} has started; add only to a draft or ready task")
            return ""
        into.context = f"{into.context}\n\nFollow-up from {d.task}: {text}".strip()
        return f"added to {d.into}"
    if d.new_task is None:
        errors.append(f"followups: drafting {where} needs new_task")
        return ""
    if d.new_task.id in by_id:
        errors.append(f"followups: {d.new_task.id} exists; a drafted task needs a new id")
        return ""
    new = TaskRecord(
        id=d.new_task.id,
        title=d.new_task.title,
        description=d.new_task.description,
        target_repo=d.new_task.target_repo,
        context=d.new_task.context,
        acceptance_criteria=list(d.new_task.acceptance_criteria),
        depends_on=list(d.new_task.depends_on),
        open_questions=list(d.new_task.open_questions),
        follow_up_of=d.task,
    )
    tasks.append(new)
    by_id[new.id] = new
    return f"drafted {new.id}"
