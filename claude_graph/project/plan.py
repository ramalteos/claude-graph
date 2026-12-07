"""Pure functions over a project's tasks: validate a plan, order it, find each task's base."""

from __future__ import annotations

import re
from collections.abc import Collection

from claude_graph.project.record import ANSWER_SEP, TaskRecord, split_question, unanswered
from claude_graph.reports import PlannerReport
from claude_graph.running import make_slug

TASK_REF = re.compile(r"^t[1-9][0-9]{0,2}\Z")
PROJECT_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")


def _num(task_id: str) -> int:
    return int(task_id[1:])


def _deps(tasks: list[TaskRecord]) -> dict[str, list[str]]:
    ids = {t.id for t in tasks}
    return {t.id: [d for d in t.depends_on if d in ids] for t in tasks}


def _cycle(deps: dict[str, list[str]]) -> list[str]:
    """Ids that Kahn's algorithm cannot order: on a cycle or downstream of one."""
    left = {i: len(d) for i, d in deps.items()}
    ready = [i for i, n in left.items() if n == 0]
    while ready:
        done = ready.pop()
        left.pop(done)
        for i, d in deps.items():
            if done in d and i in left:
                left[i] -= d.count(done)
                if left[i] == 0:
                    ready.append(i)
    return sorted(left, key=lambda i: (_num(i) if TASK_REF.match(i) else 0, i))


def ancestors(tasks: list[TaskRecord], task_id: str) -> set[str]:
    deps = _deps(tasks)
    seen: set[str] = set()
    todo = list(deps.get(task_id, []))
    while todo:
        cur = todo.pop()
        if cur not in seen:
            seen.add(cur)
            todo.extend(deps.get(cur, []))
    seen.discard(task_id)
    return seen


def validate(tasks: list[TaskRecord], repos: Collection[str]) -> list[str]:
    """One message per problem; [] means the plan is valid."""
    if not tasks:
        return ["no tasks"]
    errors: list[str] = []
    seen: set[str] = set()
    for task in tasks:
        if not TASK_REF.match(task.id):
            errors.append(f"{task.id}: bad id")
        if task.id in seen:
            errors.append(f"{task.id}: duplicate id")
        seen.add(task.id)
    by_id = {t.id: t for t in tasks}
    for task in tasks:
        live = task.status != "cancelled"
        if live:
            if task.target_repo and task.target_repo not in repos:
                errors.append(f"{task.id}: unknown repo '{task.target_repo}'")
            if not task.target_repo and not unanswered(task):
                errors.append(f"{task.id}: empty target_repo needs an open question")
            for q in task.open_questions:
                answer = split_question(q)[1]
                if answer is not None and not answer.strip() and ANSWER_SEP in q:
                    errors.append(f"{task.id}: an open question must not contain '{ANSWER_SEP}'")
                    break
        for dep in task.depends_on:
            if dep not in by_id:
                errors.append(f"{task.id}: unknown dependency '{dep}'")
            elif live and by_id[dep].status == "cancelled":
                errors.append(f"{task.id}: depends on cancelled {dep}")
    stuck = _cycle(_deps(tasks))
    if stuck:
        errors.append(f"cycle: {', '.join(stuck)}")
        return errors
    for task in tasks:
        if task.status == "cancelled" or not task.target_repo:
            continue
        same = sorted(
            (a for a in ancestors(tasks, task.id) if by_id[a].target_repo == task.target_repo),
            key=_num,
        )
        for i, a in enumerate(same):
            for b in same[i + 1 :]:
                if a not in ancestors(tasks, b) and b not in ancestors(tasks, a):
                    errors.append(f"{task.id}: two same-repo ancestors not on one chain: {a}, {b}")
    return errors


def topo_order(tasks: list[TaskRecord]) -> list[str]:
    """Kahn's algorithm, ties broken by task number. Needs valid input."""
    deps = _deps(tasks)
    left = {i: len(set(d)) for i, d in deps.items()}
    order: list[str] = []
    while left:
        ready = sorted((i for i, n in left.items() if n == 0), key=_num)
        if not ready:
            break
        nxt = ready[0]
        order.append(nxt)
        del left[nxt]
        for i, d in deps.items():
            if i in left and nxt in d:
                left[i] -= 1
    return order


def same_repo_base(tasks: list[TaskRecord], task_id: str) -> str | None:
    """The same-repo ancestor that has every other one among its own ancestors."""
    by_id = {t.id: t for t in tasks}
    repo = by_id[task_id].target_repo
    same = [a for a in ancestors(tasks, task_id) if by_id[a].target_repo == repo]
    for cand in same:
        if all(o == cand or o in ancestors(tasks, cand) for o in same):
            return cand
    return None


def records_from_report(report: PlannerReport) -> list[TaskRecord]:
    return [
        TaskRecord(
            id=p.id,
            title=p.title,
            description=p.description,
            target_repo=p.target_repo,
            context=p.context,
            acceptance_criteria=list(p.acceptance_criteria),
            depends_on=list(p.depends_on),
            open_questions=list(p.open_questions),
            status="draft",
        )
        for p in report.tasks
    ]


def project_slug(raw: str, title: str) -> str:
    """`raw` when it is already a valid slug, else a repaired one; always a safe path part."""
    if PROJECT_SLUG.match(raw):
        return raw
    slug = make_slug(raw or title)[:40].strip("-")
    return slug if PROJECT_SLUG.match(slug) else "project"
