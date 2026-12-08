"""The project record: machine truth for a project, one JSON file per slug in the state dir.

Every write is load -> change -> save under `project_lock`, so the driver's status writes
and answers saved from the UI never lose each other's changes.
"""

from __future__ import annotations

import fcntl
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

ANSWER_SEP = " --- "
ANSWERED = "answered: "  # a task note that keeps a folded answer: ANSWERED + "Q… --- A"
STARTED = frozenset({"in-progress", "in-review", "done", "blocked"})
SATISFIED = frozenset({"in-review", "done"})
FINISHED = frozenset({"in-review", "done", "cancelled"})


@dataclass
class TaskRecord:
    id: str
    title: str
    description: str
    target_repo: str
    context: str
    acceptance_criteria: list[str]
    depends_on: list[str]  # task ids, e.g. ["t1"]
    open_questions: list[str]  # "Q…" or "Q… --- answer"
    status: str = "draft"
    graph_task: str = ""
    branch: str = ""
    pr_url: str = ""
    pr_number: int = 0
    blocked_reason: str = ""
    graph_status: str = ""  # the graph's own status: running | done | failed | exhausted
    notes: list[str] = field(default_factory=list)
    result: str = ""
    updated: str = ""
    follow_ups: list[str] = field(default_factory=list)  # "<what> --- <what became of it>"
    follow_up_of: str = ""  # the task whose follow-up this was drafted from


@dataclass
class Objective:
    goal: str
    why_now: str
    done_when: list[str]
    not_doing: list[str]
    status: str = "active"


@dataclass
class ProjectRecord:
    slug: str
    title: str
    description: str
    context: str
    request: str
    objective: Objective
    tasks: list[TaskRecord]
    panel: str
    gated: bool = False
    max_iterations: int | None = None
    status: str = "active"
    created: str = ""
    updated: str = ""
    fold_runs: int = 0
    followup_runs: int = 0

    def task(self, task_id: str) -> TaskRecord:
        for t in self.tasks:
            if t.id == task_id:
                return t
        raise KeyError(task_id)


def _known(cls, data: dict) -> dict:
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in data.items() if k in names}


def _from_dict(data: dict) -> ProjectRecord:
    data = dict(data)
    objective = Objective(**_known(Objective, data.pop("objective")))
    tasks = [TaskRecord(**_known(TaskRecord, t)) for t in data.pop("tasks")]
    return ProjectRecord(objective=objective, tasks=tasks, **_known(ProjectRecord, data))


def split_question(q: str) -> tuple[str, str | None]:
    question, sep, answer = q.partition(ANSWER_SEP)
    return (question, answer) if sep else (q, None)


def unanswered(task: TaskRecord) -> list[tuple[int, str]]:
    return [(n, q) for n, q in enumerate(task.open_questions, 1) if split_question(q)[1] is None]


def has_answers(task: TaskRecord) -> bool:
    return any(split_question(q)[1] is not None for q in task.open_questions)


def projects_dir(state: Path) -> Path:
    return state / "projects"


def record_path(state: Path, slug: str) -> Path:
    return projects_dir(state) / f"{slug}.json"


def pid_path(state: Path, slug: str) -> Path:
    return projects_dir(state) / f"{slug}.pid"


def load_record(state: Path, slug: str) -> ProjectRecord | None:
    try:
        return _from_dict(json.loads(record_path(state, slug).read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def save_record(state: Path, record: ProjectRecord) -> None:
    pdir = projects_dir(state)
    pdir.mkdir(parents=True, exist_ok=True)
    tmp = pdir / f".{record.slug}.json.tmp"
    tmp.write_text(json.dumps(asdict(record), indent=2) + "\n", encoding="utf-8")
    tmp.replace(record_path(state, record.slug))  # atomic: readers never see a half file


def list_records(state: Path) -> list[ProjectRecord]:
    pdir = projects_dir(state)
    if not pdir.is_dir():
        return []
    records = []
    for path in sorted(pdir.glob("*.json")):
        if path.name.startswith("."):
            continue
        rec = load_record(state, path.stem)
        if rec is not None:
            records.append(rec)
    return sorted(records, key=lambda r: r.slug)


@contextmanager
def project_lock(state: Path, slug: str) -> Iterator[None]:
    pdir = projects_dir(state)
    pdir.mkdir(parents=True, exist_ok=True)
    with (pdir / f"{slug}.lock").open("w", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
