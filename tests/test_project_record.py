import json
import threading
import time
from pathlib import Path

from claude_graph.project.record import (
    Objective,
    ProjectRecord,
    TaskRecord,
    list_records,
    load_record,
    project_lock,
    projects_dir,
    record_path,
    save_record,
    split_question,
    unanswered,
)


def _task(**kw) -> TaskRecord:
    base = dict(
        id="t1",
        title="T",
        description="d",
        target_repo="r",
        context="c",
        acceptance_criteria=["a"],
        depends_on=[],
        open_questions=[],
    )
    base.update(kw)
    return TaskRecord(**base)


def _record(slug: str = "demo") -> ProjectRecord:
    return ProjectRecord(
        slug=slug,
        title="Demo",
        description="d",
        context="c",
        request="req",
        objective=Objective(goal="g", why_now="w", done_when=["x"], not_doing=["y"]),
        tasks=[_task(), _task(id="t2", depends_on=["t1"], pr_number=3)],
        panel="panel.md",
        max_iterations=4,
    )


def test_round_trip_through_disk(tmp_path: Path):
    rec = _record()
    save_record(tmp_path, rec)
    assert load_record(tmp_path, "demo") == rec
    assert load_record(tmp_path, "demo").task("t2").depends_on == ["t1"]
    assert load_record(tmp_path, "missing") is None


def test_save_is_atomic_and_leaves_no_temp(tmp_path: Path):
    save_record(tmp_path, _record())
    assert list(projects_dir(tmp_path).glob(".*.tmp")) == []
    assert json.loads(record_path(tmp_path, "demo").read_text(encoding="utf-8"))["slug"] == "demo"


def test_split_question():
    assert split_question("Q1: which? --- infra") == ("Q1: which?", "infra")
    assert split_question("Q2: x") == ("Q2: x", None)
    assert split_question("Q3 --- a --- b") == ("Q3", "a --- b")


def test_unanswered_numbers_from_one():
    assert unanswered(_task(open_questions=["Q1 --- a", "Q2"])) == [(2, "Q2")]


def test_project_lock_serialises(tmp_path: Path):
    held = threading.Event()

    def hold():
        with project_lock(tmp_path, "demo"):
            held.set()
            time.sleep(0.3)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(5)
    start = time.monotonic()
    with project_lock(tmp_path, "demo"):
        elapsed = time.monotonic() - start
    thread.join()
    assert elapsed >= 0.25


def test_list_records_skips_temp_and_broken_files(tmp_path: Path):
    save_record(tmp_path, _record("b"))
    save_record(tmp_path, _record("a"))
    pdir = projects_dir(tmp_path)
    (pdir / ".c.json.tmp").write_text("{}", encoding="utf-8")
    (pdir / ".d.json").write_text("{}", encoding="utf-8")
    (pdir / "broken.json").write_text("{not json", encoding="utf-8")
    assert [r.slug for r in list_records(tmp_path)] == ["a", "b"]
    assert list_records(tmp_path / "nowhere") == []
