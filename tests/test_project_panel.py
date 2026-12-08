import os
from dataclasses import asdict
from pathlib import Path

import pytest

from claude_graph import okf
from claude_graph.project import panel as pn
from claude_graph.project.record import (
    ANSWER_SEP,
    Objective,
    ProjectRecord,
    TaskRecord,
    load_record,
    save_record,
)

SLUG = "demo"
KEYS_PROJECT = ["type", "title", "description", "x-workflow", "status", "objective", "generated"]
KEYS_OBJECTIVE = ["type", "title", "x-workflow", "status", "projects", "generated"]
KEYS_TASK = [
    "type",
    "title",
    "description",
    "x-workflow",
    "status",
    "target_repo",
    "depends_on",
    "acceptance_criteria",
    "open_questions",
    "follow_ups",
    "follow_up_of",
    "pr",
    "branch",
    "graph_task",
    "blocked_reason",
    "generated",
]


def make_task(task_id, repo, depends=(), questions=()):
    return TaskRecord(
        id=task_id,
        title=f"Task {task_id}",
        description=f"Do {task_id}",
        target_repo=repo,
        context=f"Context of {task_id}",
        acceptance_criteria=[f"{task_id} works"],
        depends_on=list(depends),
        open_questions=list(questions),
        updated="2026-12-05T09:00:00Z",
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("CLAUDE_BOX_ROOT", str(root))
    panel = tmp_path / "panel"
    state = tmp_path / "state"
    record = ProjectRecord(
        slug=SLUG,
        title="Demo project",
        description="A demo",
        context="Why we do it",
        request="build it",
        objective=Objective(
            goal="Ship the demo",
            why_now="Now",
            done_when=["it ships"],
            not_doing=["gold plating"],
        ),
        tasks=[
            make_task("t1", "api"),
            make_task("t2", "infra", depends=["t1"], questions=["Q1: which queue?"]),
        ],
        panel=str(panel),
        gated=True,
        created="2026-12-05T09:00:00Z",
        updated="2026-12-05T09:00:00Z",
    )
    save_record(state, record)
    return tmp_path, panel, state, record


def task_doc(panel, task_id):
    return panel / "projects" / SLUG / "tasks" / f"{task_id}.md"


def line_keys(path):
    lines = path.read_text(encoding="utf-8").split("\n")
    end = lines.index("---", 1)
    return [line.split(":", 1)[0] for line in lines[1:end]]


def test_ensure_panel_creates_the_skeleton(env):
    tmp, panel, _, _ = env
    assert pn.ensure_panel(panel) == panel.resolve()
    assert (panel / "projects").is_dir() and (panel / "objectives").is_dir()
    index = okf.read(str(panel / "index.md"))
    assert index.fields["okf_version"] == "0.3"
    assert index.fields["title"] == "claude-graph panel"
    assert index.fields["description"]
    assert (panel / "index.md").read_text().endswith("# claude-graph panel\n")
    schema = (panel / "SCHEMA.md").read_text()
    assert "x-workflow" in schema and ANSWER_SEP.strip() in schema and "claude-graph" in schema


def test_ensure_panel_keeps_an_existing_index(env):
    _, panel, _, _ = env
    panel.mkdir()
    (panel / "index.md").write_text("mine\n")
    (panel / "SCHEMA.md").write_text("stale\n")
    pn.ensure_panel(panel)
    assert (panel / "index.md").read_text() == "mine\n"
    assert (panel / "SCHEMA.md").read_text() != "stale\n"


def test_ensure_panel_refuses_a_path_inside_the_box_root(env):
    tmp, _, _, _ = env
    root = tmp / "root"
    with pytest.raises(pn.PanelError):
        pn.ensure_panel(root)
    with pytest.raises(pn.PanelError):
        pn.ensure_panel(root / "sub" / "panel")


def test_default_roots_follow_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_GRAPH_PANEL", str(tmp_path / "p"))
    monkeypatch.setenv("CLAUDE_BOX_ROOT", str(tmp_path / "b"))
    monkeypatch.setenv("CLAUDE_GRAPH_ROOT", str(tmp_path / "r"))
    assert pn.default_panel() == tmp_path / "p"
    assert pn.box_root() == tmp_path / "b"
    assert pn.repos_root() == tmp_path / "r"


def test_render_writes_every_document(env):
    _, panel, _, record = env
    pn.render_project(record)
    index = (panel / "projects" / SLUG / "index.md").read_text()
    assert "---" not in index
    assert index.startswith("# Demo project\n\n")
    links = [ln for ln in index.splitlines() if ln.startswith("* [")]
    assert links == [
        f"* [Task t1](/projects/{SLUG}/tasks/t1.md) - Do t1",
        f"* [Task t2](/projects/{SLUG}/tasks/t2.md) - Do t2",
    ]

    t2 = task_doc(panel, "t2")
    fields = okf.read(str(t2)).fields
    assert fields["depends_on"] == [f"/projects/{SLUG}/tasks/t1.md"]
    assert fields["open_questions"] == ["Q1: which queue?"]
    assert fields["x-workflow"] == "draft" and fields["status"] == "draft"
    assert fields["pr"] == []
    assert fields["generated"] == {"by": "process:claude-graph", "at": "2026-12-05T09:00:00Z"}
    assert line_keys(t2) == KEYS_TASK
    body = t2.read_text().split("---\n", 2)[2]
    assert body.startswith("# Context\n\nContext of t2\n")
    assert "# Notes\n" in body and body.rstrip().endswith("# Result")

    project = panel / "projects" / SLUG / "project.md"
    pf = okf.read(str(project)).fields
    assert line_keys(project) == KEYS_PROJECT
    assert (pf["x-workflow"], pf["status"]) == ("active", "stable")
    assert pf["objective"] == f"/objectives/{SLUG}.md"
    assert project.read_text().endswith("# Context\n\nWhy we do it\n")

    objective = panel / "objectives" / f"{SLUG}.md"
    of = okf.read(str(objective)).fields
    assert line_keys(objective) == KEYS_OBJECTIVE
    assert of["title"] == "Ship the demo"
    assert of["projects"] == [f"/projects/{SLUG}/index.md"]
    text = objective.read_text()
    assert "**Why now:** Now" in text and "**Done when:**\n\n* it ships" in text
    assert "**Not doing:**\n\n* gold plating" in text

    assert [f for f in okf.check(str(panel)) if not f.message.startswith("warning:")] == []


def test_render_shows_pr_and_task_lifecycle(env):
    _, panel, _, record = env
    t1 = record.task("t1")
    t1.status, t1.pr_url, t1.branch = "done", "https://example.test/pr/1", "b1"
    record.task("t2").status = "cancelled"
    pn.render_project(record)
    f1 = okf.read(str(task_doc(panel, "t1"))).fields
    assert (f1["x-workflow"], f1["status"], f1["pr"]) == (
        "done",
        "stable",
        ["https://example.test/pr/1"],
    )
    f2 = okf.read(str(task_doc(panel, "t2"))).fields
    assert (f2["x-workflow"], f2["status"]) == ("cancelled", "deprecated")


def test_render_leaves_no_temp_files(env):
    _, panel, _, record = env
    pn.render_project(record)
    pn.render_project(record)
    names = [p.name for p in panel.rglob("*") if p.is_file()]
    assert names and not [n for n in names if n.endswith(".tmp") or n.startswith(".")]


def test_update_project_saves_and_renders(env):
    _, panel, state, _ = env

    def change(rec):
        rec.task("t1").status = "ready"

    out = pn.update_project(state, SLUG, change)
    assert out.task("t1").status == "ready"
    assert out.task("t1").updated != "2026-12-05T09:00:00Z"
    assert out.task("t2").updated == "2026-12-05T09:00:00Z"
    assert out.updated != "2026-12-05T09:00:00Z"
    assert load_record(state, SLUG).task("t1").status == "ready"
    assert okf.get(str(task_doc(panel, "t1")), "x-workflow") == "ready"
    with pytest.raises(KeyError):
        pn.update_project(state, "nope", lambda r: None)


def test_update_project_error_in_change_saves_nothing(env):
    _, panel, state, record = env

    def change(rec):
        rec.task("t1").status = "ready"
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        pn.update_project(state, SLUG, change)
    assert asdict(load_record(state, SLUG)) == asdict(record)
    assert not panel.exists()


def test_answer_question_writes_record_and_doc(env):
    _, panel, state, _ = env
    out = pn.answer_question(state, SLUG, "t2", 1, "Q1: which queue?", "  dlq-main ")
    want = f"Q1: which queue?{ANSWER_SEP}dlq-main"
    assert out.task("t2").open_questions == [want]
    assert load_record(state, SLUG).task("t2").open_questions == [want]
    assert okf.get(str(task_doc(panel, "t2")), "open_questions") == [want]


def started(rec):
    rec.task("t2").status = "in-progress"


def answered(rec):
    rec.task("t2").open_questions = [f"Q1: which queue?{ANSWER_SEP}x"]


REFUSALS = {
    "unknown project": (None, "nope", "t2", 1, "Q1: which queue?", "a"),
    "unknown task": (None, SLUG, "t9", 1, "Q1: which queue?", "a"),
    "n out of range": (None, SLUG, "t2", 2, "Q1: which queue?", "a"),
    "stale question": (None, SLUG, "t2", 1, "Q1: old wording", "a"),
    "already answered": (answered, SLUG, "t2", 1, "Q1: which queue?", "a"),
    "newline": (None, SLUG, "t2", 1, "Q1: which queue?", "a\nb"),
    "blank": (None, SLUG, "t2", 1, "Q1: which queue?", "  "),
    "too long": (None, SLUG, "t2", 1, "Q1: which queue?", "x" * 2001),
    "separator": (None, SLUG, "t2", 1, "Q1: which queue?", "a --- b"),
    "task started": (started, SLUG, "t2", 1, "Q1: which queue?", "a"),
}


@pytest.mark.parametrize("case", REFUSALS, ids=list(REFUSALS))
def test_answer_refusals(env, case):
    _, panel, state, record = env
    prep, slug, task_id, n, question, text = REFUSALS[case]
    if prep:
        prep(record)
        save_record(state, record)
    pn.render_project(load_record(state, SLUG))
    before = asdict(load_record(state, SLUG))
    doc_before = task_doc(panel, "t2").read_text()
    with pytest.raises(pn.AnswerError):
        pn.answer_question(state, slug, task_id, n, question, text)
    assert asdict(load_record(state, SLUG)) == before
    assert task_doc(panel, "t2").read_text() == doc_before


def test_answer_refuses_a_cancelled_task(env):
    _, _, state, record = env
    record.task("t2").status = "cancelled"
    save_record(state, record)
    with pytest.raises(pn.AnswerError):
        pn.answer_question(state, SLUG, "t2", 1, "Q1: which queue?", "a")


def test_answer_refuses_a_task_doc_outside_the_panel(env):
    tmp, panel, state, record = env
    pn.render_project(record)
    elsewhere = tmp / "elsewhere"
    tasks = panel / "projects" / SLUG / "tasks"
    for child in tasks.iterdir():
        child.unlink()
    tasks.rmdir()
    elsewhere.mkdir()
    os.symlink(elsewhere, tasks)
    with pytest.raises(pn.AnswerError):
        pn.answer_question(state, SLUG, "t2", 1, "Q1: which queue?", "a")
    assert load_record(state, SLUG).task("t2").open_questions == ["Q1: which queue?"]
    assert list(elsewhere.iterdir()) == []


def test_promote_task_and_its_refusals(env):
    _, panel, state, record = env
    # not draft
    record.task("t1").status = "ready"
    save_record(state, record)
    with pytest.raises(pn.PromoteError):
        pn.promote_task(state, SLUG, "t1")
    record.task("t1").status = "draft"
    save_record(state, record)
    # unanswered question
    with pytest.raises(pn.PromoteError):
        pn.promote_task(state, SLUG, "t2")
    # empty target repo
    record.task("t1").target_repo = ""
    save_record(state, record)
    with pytest.raises(pn.PromoteError):
        pn.promote_task(state, SLUG, "t1")
    record.task("t1").target_repo = "api"
    # not gated
    record.gated = False
    save_record(state, record)
    with pytest.raises(pn.PromoteError):
        pn.promote_task(state, SLUG, "t1")
    # unknown project and task
    with pytest.raises(pn.PromoteError):
        pn.promote_task(state, "nope", "t1")
    with pytest.raises(pn.PromoteError):
        pn.promote_task(state, SLUG, "t9")
    assert not panel.exists()

    record.gated = True
    save_record(state, record)
    out = pn.promote_task(state, SLUG, "t1")
    assert out.task("t1").status == "ready"
    assert load_record(state, SLUG).task("t1").status == "ready"
    assert okf.get(str(task_doc(panel, "t1")), "x-workflow") == "ready"
    pn.answer_question(state, SLUG, "t2", 1, "Q1: which queue?", "dlq")
    assert pn.promote_task(state, SLUG, "t2").task("t2").status == "ready"


def test_task_doc_path_shape():
    assert pn.task_doc_path(Path("/p"), "s", "t1") == Path("/p/projects/s/tasks/t1.md")


def test_promote_refuses_a_symlinked_tasks_dir_and_changes_nothing(env):
    tmp, panel, state, record = env
    pn.render_project(record)
    elsewhere = tmp / "elsewhere"
    tasks = panel / "projects" / SLUG / "tasks"
    for child in tasks.iterdir():
        child.unlink()
    tasks.rmdir()
    elsewhere.mkdir()
    os.symlink(elsewhere, tasks)
    before = asdict(load_record(state, SLUG))
    with pytest.raises(pn.PanelError):
        pn.promote_task(state, SLUG, "t1")
    assert asdict(load_record(state, SLUG)) == before
    assert list(elsewhere.iterdir()) == []


def test_a_task_id_that_escapes_the_panel_is_refused(env):
    tmp, panel, state, record = env
    record.tasks.append(make_task("../../../../evil", "api"))
    save_record(state, record)
    before = asdict(load_record(state, SLUG))
    with pytest.raises(pn.PanelError):
        pn.update_project(state, SLUG, lambda r: setattr(r.task("t1"), "status", "ready"))
    with pytest.raises(pn.PanelError):
        pn.render_project(record)
    assert asdict(load_record(state, SLUG)) == before
    assert not (tmp / "evil.md").exists() and not panel.exists()


def test_update_project_with_a_panel_in_the_box_root_saves_nothing(env):
    tmp, _, state, record = env
    record.panel = str(tmp / "root" / "panel")
    save_record(state, record)
    before = asdict(load_record(state, SLUG))
    with pytest.raises(pn.PanelError):
        pn.update_project(state, SLUG, lambda r: setattr(r.task("t1"), "status", "ready"))
    assert asdict(load_record(state, SLUG)) == before
    assert not (tmp / "root" / "panel").exists()
