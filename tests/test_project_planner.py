from pathlib import Path

import pytest

from claude_graph.config import Settings
from claude_graph.project.planner import (
    FoldError,
    FollowUpError,
    PlanError,
    apply_fold,
    apply_follow_ups,
    collect_follow_ups,
    fold_project,
    list_repos,
    plan_project,
)
from claude_graph.project.record import Objective, ProjectRecord, TaskRecord
from claude_graph.reports import FoldReport, FollowUpsReport, PlannerReport
from claude_graph.roles import system_prompt
from fake_runner import FakeRunner, report, result

REPOS = {"api": "The API", "infra": ""}
SEP_ERROR = "t1: an open question must not contain ' --- '"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "api" / ".git").mkdir(parents=True)
    (tmp_path / "api" / "README.md").write_text("\n# The API\n\nMore.\n", encoding="utf-8")
    (tmp_path / "infra" / ".git").mkdir(parents=True)
    (tmp_path / "_graph-panel" / ".git").mkdir(parents=True)
    (tmp_path / ".cache" / ".git").mkdir(parents=True)
    (tmp_path / "notes").mkdir()
    return tmp_path


def planned(repo="api", questions=()):
    return result(
        report(
            {
                "project": {"slug": "health", "title": "Health", "description": "d"},
                "objective": {"goal": "g", "done_when": ["x"]},
                "tasks": [
                    {
                        "id": "t1",
                        "title": "Add the route",
                        "description": "d",
                        "target_repo": repo,
                        "acceptance_criteria": ["GET /health answers 200"],
                        "open_questions": list(questions),
                    }
                ],
            }
        )
    )


def plan(runner, root):
    return plan_project(
        runner,
        Settings(),
        request="add a /health route",
        repos=list_repos(root),
        root=root,
        today="2026-12-05",
        log_id="add-health-1205120000",
    )


def test_list_repos_reads_first_readme_line_and_skips_the_rest(root):
    assert list_repos(root) == {"api": "The API", "infra": ""}


def test_plan_runs_a_box_without_a_worktree_in_the_root(root):
    runner = FakeRunner({"planner": [planned()]})
    got = plan(runner, root)
    assert isinstance(got, PlannerReport) and got.tasks[0].target_repo == "api"
    [call] = runner.calls
    assert call["worktree"] is False
    assert call["repo"] == root
    assert call["role"] == "planner"
    assert call["task_id"] == "add-health-1205120000" and call["attempt"] == 1
    assert call["system_prompt"] == system_prompt("planner")
    assert call["model"] == "opus"
    assert "add a /health route" in call["prompt"]
    assert "- api — The API" in call["prompt"]
    assert "Today: 2026-12-05" in call["prompt"]
    assert "rejected" not in call["prompt"]


def test_plan_retries_once_with_the_errors(root):
    runner = FakeRunner({"planner": [planned(repo="nope"), planned()]})
    assert plan(runner, root).tasks[0].target_repo == "api"
    assert [c["attempt"] for c in runner.calls] == [1, 2]
    second = runner.calls[1]["prompt"]
    assert "## Your previous report was rejected" in second
    assert "unknown repo 'nope'" in second


def test_plan_fails_after_two_bad_reports(root):
    runner = FakeRunner({"planner": [planned(repo="nope"), planned(repo="nope")]})
    with pytest.raises(PlanError, match="unknown repo 'nope'"):
        plan(runner, root)
    failed = result("crashed", exit_code=1)
    runner = FakeRunner({"planner": [failed, failed]})
    with pytest.raises(PlanError, match="exit 1"):
        plan(runner, root)
    assert len(runner.calls) == 2
    runner = FakeRunner({"planner": [result("no json here"), result(None)]})
    with pytest.raises(PlanError):
        plan(runner, root)
    assert "fenced json block" in runner.calls[1]["prompt"]


def test_plan_rejects_a_question_that_reads_as_answered(root):
    bad = planned(questions=["Q1: which db? --- postgres", "Q2: which port? --- "])
    runner = FakeRunner({"planner": [bad, planned()]})
    plan(runner, root)
    assert runner.calls[1]["prompt"].count(SEP_ERROR) == 1
    runner = FakeRunner({"planner": [bad, bad]})
    with pytest.raises(PlanError, match=SEP_ERROR):
        plan(runner, root)


def task(id, repo="api", deps=(), q=(), status="draft", context="c"):
    return TaskRecord(
        id=id,
        title=id.upper(),
        description="d",
        target_repo=repo,
        context=context,
        acceptance_criteria=["a"],
        depends_on=list(deps),
        open_questions=list(q),
        status=status,
    )


def project(*tasks, slug="health-route", fold_runs=0):
    return ProjectRecord(
        slug=slug,
        title="Health",
        description="Add a health route",
        context="",
        request="add a /health route",
        objective=Objective(goal="g", why_now="w", done_when=["x"], not_doing=[]),
        tasks=list(tasks),
        panel="/panel",
        fold_runs=fold_runs,
    )


def entry(id, repo="api", deps=(), q=(), context="c", **kw):
    return {
        "id": id,
        "title": id.upper(),
        "context": context,
        "acceptance_criteria": ["a"],
        "target_repo": repo,
        "depends_on": list(deps),
        "open_questions": list(q),
        **kw,
    }


def folded(*entries):
    return result(report({"tasks": list(entries)}))


def fold(runner, record, root):
    return fold_project(runner, Settings(), record=record, repos=REPOS, root=root)


def test_fold_applies_answers_to_unstarted_tasks(root):
    slug = "health-route-for-the-public-gateway-x"
    record = project(task("t1", repo="", q=["Q1: which repo? --- infra"]), slug=slug)
    runner = FakeRunner({"fold": [folded(entry("t1", repo="infra"))]})
    out = fold(runner, record, root)
    [t1] = out.tasks
    assert t1.target_repo == "infra" and t1.open_questions == []
    assert t1.notes == ["answered: Q1: which repo? --- infra"]
    assert t1.status == "draft"
    assert out.lines == [] and out.boxes == 1
    assert out.seen == [["Q1: which repo? --- infra"]]
    assert record.tasks[0].target_repo == "" and record.tasks[0].notes == []
    [call] = runner.calls
    assert call["role"] == "fold" and call["worktree"] is False and call["repo"] == root
    assert call["task_id"] == slug[:33] and call["attempt"] == 1
    assert call["system_prompt"] == system_prompt("fold")
    prompt = call["prompt"]
    assert "Q1: which repo?" in prompt and "Answer: infra" in prompt
    assert "- api — The API" in prompt
    assert "in-progress, in-review, done or blocked are built: you may only give them a note" in (
        prompt
    )


def test_fold_cancels_a_task_and_its_dependent(root):
    record = project(task("t1", q=["Q1: still wanted? --- no"]), task("t2", deps=["t1"]))
    runner = FakeRunner(
        {
            "fold": [
                folded(
                    entry("t1", cancelled=True, reason="the user declined it"),
                    entry("t2", deps=["t1"], cancelled=True, reason="needs t1"),
                )
            ]
        }
    )
    t1, t2 = fold(runner, record, root).tasks
    assert (t1.status, t1.result) == ("cancelled", "the user declined it")
    assert (t2.status, t2.result) == ("cancelled", "needs t1")
    assert t1.open_questions == [] and t1.notes == ["answered: Q1: still wanted? --- no"]


def test_fold_that_leaves_a_dependent_on_a_cancelled_task_is_retried(root):
    record = project(
        task("t1", q=["Q1: still wanted? --- no"]), task("t2", deps=["t1"]), fold_runs=2
    )
    cancel_t1 = entry("t1", cancelled=True, reason="declined")
    runner = FakeRunner({"fold": [folded(cancel_t1), folded(cancel_t1, entry("t2"))]})
    out = fold(runner, record, root)
    assert [c["attempt"] for c in runner.calls] == [3, 4]
    second = runner.calls[1]["prompt"]
    assert "## Your previous report was rejected" in second
    assert "t2: depends on cancelled t1" in second
    assert out.boxes == 2
    assert out.tasks[0].status == "cancelled"
    assert out.tasks[1].status == "draft" and out.tasks[1].depends_on == []


def test_fold_keeps_a_started_task_and_reports_it(root):
    record = project(
        task("t1", status="in-review"),
        task("t2", deps=["t1"], q=["Q1: also log it? --- yes"]),
    )
    runner = FakeRunner(
        {"fold": [folded(entry("t1", context="log every probe"), entry("t2", deps=["t1"]))]}
    )
    out = fold(runner, record, root)
    t1 = out.tasks[0]
    assert t1.context == "c" and t1.status == "in-review"
    assert t1.notes == ["after build: the plan changed: context"]
    assert out.lines == ["an answer changed t1 after it was built — check its PR"]


def test_started_task_note_is_kept_and_an_unchanged_entry_adds_nothing():
    record = project(
        task("t1", status="done"),
        task("t2", status="blocked", q=["Q1: retry? --- yes"]),
    )
    tasks, lines = apply_fold(
        record,
        FoldReport.model_validate(
            {
                "tasks": [
                    entry("t1", note="the probe now logs"),
                    entry("t2", q=["Q1: retry? --- yes"]),
                ]
            }
        ),
    )
    assert tasks[0].notes == ["after build: the probe now logs"]
    assert tasks[1].notes == ["answered: Q1: retry? --- yes"] and tasks[1].open_questions == []
    assert lines == ["an answer changed t1 after it was built — check its PR"]


def test_fold_rejects_unknown_ids(root):
    record = project(task("t1", repo="", q=["Q1: which repo? --- api"]))
    good = entry("t1")
    runner = FakeRunner({"fold": [folded(good, entry("t9")), folded(good)]})
    out = fold(runner, record, root)
    assert "fold: unknown task t9" in runner.calls[1]["prompt"]
    assert out.boxes == 2 and [t.id for t in out.tasks] == ["t1"]


def test_fold_error_after_two_failures(root):
    record = project(task("t1", repo="", q=["Q1: which repo? --- infra"]))
    runner = FakeRunner({"fold": [result("crashed", exit_code=1), folded(entry("t1", repo="x"))]})
    with pytest.raises(FoldError, match="unknown repo 'x'"):
        fold(runner, record, root)
    assert "exit 1" in runner.calls[1]["prompt"]
    assert record.tasks[0].open_questions == ["Q1: which repo? --- infra"]


FOLLOW = ["Guard the sweep (sync.ts:12)", "Log the parked row (job.ts:155)", "Rename x"]


def with_follow_ups(*tasks):
    src = task("t1", status="in-review")
    src.follow_ups = list(FOLLOW)
    return project(src, *tasks)


def new_task(id="t3", deps=("t1",)):
    return {
        "id": id,
        "title": "Guard",
        "description": "d",
        "target_repo": "api",
        "context": "c",
        "acceptance_criteria": ["a"],
        "depends_on": list(deps),
    }


def decisions(*items):
    return FollowUpsReport.model_validate({"decisions": list(items)})


def test_follow_ups_are_drafted_added_or_skipped_and_marked():
    rec = with_follow_ups(task("t2"))
    tasks, errors = apply_follow_ups(
        rec,
        decisions(
            {"task": "t1", "entry": 1, "action": "draft", "new_task": new_task()},
            {"task": "t1", "entry": 2, "action": "add", "into": "t2"},
            {"task": "t1", "entry": 3, "action": "skip", "why": "done on main"},
        ),
    )
    assert errors == []
    by = {t.id: t for t in tasks}
    assert by["t1"].follow_ups == [
        "Guard the sweep (sync.ts:12) --- drafted t3",
        "Log the parked row (job.ts:155) --- added to t2",
        "Rename x --- skipped: done on main",
    ]
    assert (by["t3"].status, by["t3"].follow_up_of, by["t3"].depends_on) == ("draft", "t1", ["t1"])
    assert "Log the parked row (job.ts:155)" in by["t2"].context


@pytest.mark.parametrize(
    "decision, error",
    [
        ({"task": "t9", "entry": 1, "action": "skip", "why": "x"}, "unknown task t9"),
        ({"task": "t1", "entry": 4, "action": "skip", "why": "x"}, "no entry 4"),
        ({"task": "t1", "entry": 1, "action": "add", "into": "t1"}, "has started"),
        ({"task": "t1", "entry": 1, "action": "draft", "new_task": new_task("t2")}, "t2 exists"),
        ({"task": "t1", "entry": 1, "action": "draft"}, "needs new_task"),
        ({"task": "t1", "entry": 1, "action": "skip"}, "needs why"),
    ],
)
def test_a_follow_up_decision_that_does_not_fit_is_an_error(decision, error):
    _, errors = apply_follow_ups(with_follow_ups(task("t2")), decisions(decision))
    assert any(error in e for e in errors), errors


def test_a_marked_entry_is_not_decided_again():
    rec = with_follow_ups()
    rec.tasks[0].follow_ups[0] += " --- skipped: done"
    _, errors = apply_follow_ups(
        rec, decisions({"task": "t1", "entry": 1, "action": "skip", "why": "y"})
    )
    assert any("already" in e for e in errors)


def test_collect_retries_once_with_the_errors(root):
    bad = result(report({"decisions": [{"task": "t9", "entry": 1, "action": "skip", "why": "x"}]}))
    good = result(report({"decisions": [{"task": "t1", "entry": 1, "action": "skip", "why": "x"}]}))
    runner = FakeRunner({"followups": [bad, good]})
    out = collect_follow_ups(runner, Settings(), record=with_follow_ups(), repos=REPOS, root=root)
    assert out.boxes == 2 and "unknown task t9" in runner.calls[1]["prompt"]
    assert out.tasks[0].follow_ups[0].endswith(" --- skipped: x")
    with pytest.raises(FollowUpError):
        collect_follow_ups(
            FakeRunner({"followups": [bad, bad]}),
            Settings(),
            record=with_follow_ups(),
            repos=REPOS,
            root=root,
        )
