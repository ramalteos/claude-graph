"""The project panel: an OKF v0.3 bundle of markdown documents mirroring the project records.

The record (JSON in the host state dir) is the machine truth; the panel is a rendering a human
reads and claude-box's tools can read. Only the host writes it. Every change to a record goes
through `update_project`, which saves the record and re-renders the documents under one lock.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from claude_graph import okf
from claude_graph.project.record import (
    ANSWER_SEP,
    STARTED,
    ProjectRecord,
    TaskRecord,
    load_record,
    project_lock,
    save_record,
    unanswered,
)

MAX_ANSWER = 2000
GENERATED_BY = "process:claude-graph"
_HOME_GITHUB = "~/Documents/GitHub"


class PanelError(Exception):
    pass


class AnswerError(ValueError):
    pass


class PromoteError(ValueError):
    pass


def default_panel() -> Path:
    return Path(
        os.environ.get("CLAUDE_GRAPH_PANEL") or "~/Documents/claude-graph-panel"
    ).expanduser()


def box_root() -> Path:
    return Path(os.environ.get("CLAUDE_BOX_ROOT") or _HOME_GITHUB).expanduser()


def repos_root() -> Path:
    return Path(os.environ.get("CLAUDE_GRAPH_ROOT") or _HOME_GITHUB).expanduser()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- skeleton ---------------------------------------------------------------------------

SCHEMA = f"""# Panel schema

This panel is an OKF v0.3 bundle. Only claude-graph writes here: it renders these documents from
its project records, so edits made here are overwritten. Answer questions and promote tasks in
the claude-graph UI.

## Layout

* `projects/<slug>/project.md` - the Project; `projects/<slug>/index.md` lists its tasks.
* `projects/<slug>/tasks/<id>.md` - one Task per file.
* `objectives/<slug>.md` - the Objective the project serves.

## Fields

Every document has `type`, `title`, `x-workflow`, `status` and `generated`.

* `x-workflow` is the board column the record is in.
  * Task: draft, ready, in-progress, in-review, blocked, done, cancelled.
  * Project: active, paused, done.
  * Objective: active, met, abandoned.
* `status` is the OKF lifecycle derived from `x-workflow`: draft, stable or deprecated.
* `generated` is `{{ by, at }}`: the writer (`{GENERATED_BY}`) and when the record last changed.

Project: `description`, `objective` (path of its Objective).

Objective: `projects` (paths of the project indexes). The body has the goal, why now, done when
and not doing.

Task: `description`, `target_repo`, `depends_on` (paths of the tasks it needs),
`acceptance_criteria`, `open_questions`, `pr` (pull request URL, or empty), `branch`,
`graph_task`, `blocked_reason`. The body has Context, Notes and Result.

## Answers

An entry of `open_questions` is `"<question>{ANSWER_SEP.rstrip()} <answer>"` once answered, and
just the question while it waits. A draft task is promoted to ready only when none is waiting.
"""

_INDEX = {
    "okf_version": "0.3",
    "title": "claude-graph panel",
    "description": "Projects, tasks and objectives that claude-graph plans and builds.",
}


def _checked_panel(panel: Path) -> Path:
    panel = Path(panel).expanduser().resolve()
    root = box_root().resolve()
    if panel == root or root in panel.parents:
        raise PanelError(f"panel {panel} must not be inside the claude-box root {root}")
    return panel


def ensure_panel(panel: Path) -> Path:
    panel = _checked_panel(panel)
    (panel / "projects").mkdir(parents=True, exist_ok=True)
    (panel / "objectives").mkdir(parents=True, exist_ok=True)
    index = panel / "index.md"
    if not index.exists():
        atomic_write(index, okf.render_frontmatter(_INDEX) + "# claude-graph panel\n")
    atomic_write(panel / "SCHEMA.md", SCHEMA)
    return panel


# --- rendering --------------------------------------------------------------------------


def task_doc_path(panel: Path, slug: str, task_id: str) -> Path:
    return Path(panel) / "projects" / slug / "tasks" / f"{task_id}.md"


def _task_path(slug: str, task_id: str) -> str:
    return f"/projects/{slug}/tasks/{task_id}.md"


def _generated(at: str) -> dict:
    return {"by": GENERATED_BY, "at": at}


def _board(doc_type: str, workflow: str) -> dict:
    return {"x-workflow": workflow, "status": okf.derive_status(doc_type, workflow)}


def _bullets(items: list[str]) -> str:
    return "".join(f"* {item}\n" for item in items)


def _task_key(task: TaskRecord) -> tuple[int, str]:
    digits = re.sub(r"\D", "", task.id)
    return (int(digits) if digits else 0, task.id)


def _project_doc(record: ProjectRecord) -> str:
    fields = {
        "type": "Project",
        "title": record.title,
        "description": record.description,
        **_board("Project", record.status),
        "objective": f"/objectives/{record.slug}.md",
        "generated": _generated(record.updated),
    }
    return okf.render_frontmatter(fields) + f"# Context\n\n{record.context}\n"


def _index_doc(record: ProjectRecord) -> str:
    lines = [
        f"* [{t.title}]({_task_path(record.slug, t.id)}) - {t.description}"
        for t in sorted(record.tasks, key=_task_key)
    ]
    return f"# {record.title}\n\n" + "".join(f"{line}\n" for line in lines)


def _objective_doc(record: ProjectRecord) -> str:
    obj = record.objective
    fields = {
        "type": "Objective",
        "title": obj.goal,
        **_board("Objective", obj.status),
        "projects": [f"/projects/{record.slug}/index.md"],
        "generated": _generated(record.updated),
    }
    body = (
        f"{obj.goal}\n\n**Why now:** {obj.why_now}\n\n"
        f"**Done when:**\n\n{_bullets(obj.done_when)}\n"
        f"**Not doing:**\n\n{_bullets(obj.not_doing)}"
    )
    return okf.render_frontmatter(fields) + body


def _task_doc(record: ProjectRecord, task: TaskRecord) -> str:
    fields = {
        "type": "Task",
        "title": task.title,
        "description": task.description,
        **_board("Task", task.status),
        "target_repo": task.target_repo,
        "depends_on": [_task_path(record.slug, d) for d in task.depends_on],
        "acceptance_criteria": task.acceptance_criteria,
        "open_questions": task.open_questions,
        "follow_ups": task.follow_ups,
        "follow_up_of": _task_path(record.slug, task.follow_up_of) if task.follow_up_of else "",
        "pr": [task.pr_url] if task.pr_url else [],
        "branch": task.branch,
        "graph_task": task.graph_task,
        "blocked_reason": task.blocked_reason,
        "generated": _generated(task.updated or record.updated),
    }
    notes = "".join(f"- {n}\n" for n in task.notes)
    body = f"# Context\n\n{task.context}\n\n# Notes\n\n{notes}\n# Result\n\n{task.result}\n"
    return okf.render_frontmatter(fields) + body


def _plan_render(record: ProjectRecord) -> tuple[Path, list[tuple[Path, str]]]:
    """Every document of the project with its target path, each checked to resolve inside the
    panel. Writes nothing, so a refusal changes nothing."""
    panel = _checked_panel(Path(record.panel))
    base = panel / "projects" / record.slug
    docs = [
        (base / "project.md", _project_doc(record)),
        (base / "index.md", _index_doc(record)),
        (panel / "objectives" / f"{record.slug}.md", _objective_doc(record)),
    ]
    for task in record.tasks:
        docs.append((task_doc_path(panel, record.slug, task.id), _task_doc(record, task)))
    for path, _ in docs:
        if not path.resolve().is_relative_to(panel):
            raise PanelError(f"{path} resolves outside the panel {panel}")
    return panel, docs


def _write_render(panel: Path, docs: list[tuple[Path, str]]) -> None:
    ensure_panel(panel)
    for path, text in docs:
        atomic_write(path, text)


def render_project(record: ProjectRecord) -> None:
    """Write every document of the project under `record.panel`."""
    _write_render(*_plan_render(record))


# --- locked updates ---------------------------------------------------------------------


def update_project(
    state: Path, slug: str, change: Callable[[ProjectRecord], None]
) -> ProjectRecord:
    """Load, change, stamp what changed, save and render, all under the project lock. A change
    that raises leaves the record and the documents as they were."""
    with project_lock(state, slug):
        record = load_record(state, slug)
        if record is None:
            raise KeyError(slug)
        before = {t.id: asdict(t) for t in record.tasks}
        change(record)
        now = _now()
        for task in record.tasks:
            if before.get(task.id) != asdict(task):
                task.updated = now
        record.updated = now
        plan = _plan_render(record)  # refuses before anything is saved or written
        save_record(state, record)
        _write_render(*plan)
        return record


def answer_question(
    state: Path, slug: str, task_id: str, n: int, question: str, text: str
) -> ProjectRecord:
    answer = text.strip()

    def change(record: ProjectRecord) -> None:
        try:
            task = record.task(task_id)
        except KeyError:
            raise AnswerError(f"unknown task {task_id}") from None
        if task.status in STARTED or task.status == "cancelled":
            raise AnswerError(f"task {task_id} is {task.status}; its questions are closed")
        if not 1 <= n <= len(task.open_questions):
            raise AnswerError(f"task {task_id} has no question {n}")
        current = task.open_questions[n - 1]
        if (n, current) not in unanswered(task):
            raise AnswerError(f"question {n} of {task_id} is already answered")
        if current != question:
            raise AnswerError(f"question {n} of {task_id} has changed; reload and answer again")
        if not answer:
            raise AnswerError("the answer is empty")
        if "\n" in answer or "\r" in answer:
            raise AnswerError("the answer must be one line")
        if len(answer) > MAX_ANSWER:
            raise AnswerError(f"the answer is longer than {MAX_ANSWER} characters")
        if ANSWER_SEP in answer:
            raise AnswerError(f"the answer must not contain {ANSWER_SEP.strip()!r}")
        panel = Path(record.panel).resolve()
        if not task_doc_path(panel, record.slug, task_id).resolve().is_relative_to(panel):
            raise AnswerError(f"the document of {task_id} is outside the panel")
        task.open_questions[n - 1] = f"{question}{ANSWER_SEP}{answer}"

    try:
        return update_project(state, slug, change)
    except KeyError:
        raise AnswerError(f"unknown project {slug}") from None


def promote_task(state: Path, slug: str, task_id: str) -> ProjectRecord:
    def change(record: ProjectRecord) -> None:
        if not record.gated:
            raise PromoteError(f"project {slug} is not gated; its tasks need no promotion")
        try:
            task = record.task(task_id)
        except KeyError:
            raise PromoteError(f"unknown task {task_id}") from None
        if task.status != "draft":
            raise PromoteError(f"task {task_id} is {task.status}, not draft")
        if unanswered(task):
            raise PromoteError(f"task {task_id} has unanswered questions")
        if not task.target_repo:
            raise PromoteError(f"task {task_id} has no target repo")
        task.status = "ready"

    try:
        return update_project(state, slug, change)
    except KeyError:
        raise PromoteError(f"unknown project {slug}") from None
