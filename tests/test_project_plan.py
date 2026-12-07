from claude_graph.project.plan import (
    PROJECT_SLUG,
    project_slug,
    records_from_report,
    same_repo_base,
    topo_order,
    validate,
)
from claude_graph.project.record import TaskRecord
from claude_graph.reports import PlannerReport


def t(id, repo="api", deps=(), q=(), status="draft"):
    return TaskRecord(
        id=id,
        title=id,
        description="d",
        target_repo=repo,
        context="",
        acceptance_criteria=["a"],
        depends_on=list(deps),
        open_questions=list(q),
        status=status,
    )


def errors(tasks, repos=("api",)):
    return validate(tasks, set(repos))


def test_same_repo_base_reaches_through_another_repo():
    tasks = [t("t1"), t("t2", repo="infra", deps=["t1"]), t("t3", deps=["t2"])]
    assert same_repo_base(tasks, "t3") == "t1"
    assert same_repo_base(tasks, "t2") is None and same_repo_base(tasks, "t1") is None


def test_same_repo_base_is_the_nearest():
    tasks = [t("t1"), t("t2", deps=["t1"]), t("t3", deps=["t2", "t1"])]
    assert same_repo_base(tasks, "t3") == "t2"


def test_two_unchained_same_repo_ancestors_are_refused():
    tasks = [t("t1"), t("t2"), t("t3", deps=["t1", "t2"])]
    assert any("two same-repo ancestors" in e for e in validate(tasks, {"api"}))


def test_topo_order_ties_by_number():
    assert topo_order([t("t10"), t("t2"), t("t1")]) == ["t1", "t2", "t10"]
    assert topo_order([t("t1", deps=["t2"]), t("t2")]) == ["t2", "t1"]


def test_valid_plan_has_no_errors():
    assert errors([t("t1"), t("t2", deps=["t1"])]) == []


def test_no_tasks():
    assert any("no tasks" in e for e in errors([]))


def test_bad_id():
    assert any("x1: bad id" in e for e in errors([t("x1")]))


def test_duplicate_id():
    assert any("t1: duplicate id" in e for e in errors([t("t1"), t("t1")]))


def test_unknown_repo():
    assert any("t1: unknown repo 'web'" in e for e in errors([t("t1", repo="web")]))


def test_empty_repo_needs_an_open_question():
    assert any(
        "t1: empty target_repo needs an open question" in e for e in errors([t("t1", repo="")])
    )
    assert errors([t("t1", repo="", q=["Which repo?"])]) == []
    answered = [t("t1", repo="", q=["Which repo? --- api"])]
    assert any("empty target_repo needs" in e for e in errors(answered))


def test_unknown_dependency():
    assert any("t1: unknown dependency 't9'" in e for e in errors([t("t1", deps=["t9"])]))


def test_self_dependency_is_a_cycle():
    assert any(e.startswith("cycle:") for e in errors([t("t1", deps=["t1"])]))


def test_two_task_cycle():
    es = errors([t("t1", deps=["t2"]), t("t2", deps=["t1"])])
    assert any(e.startswith("cycle:") and "t1" in e and "t2" in e for e in es)


def test_depends_on_cancelled():
    tasks = [t("t1", status="cancelled"), t("t2", deps=["t1"])]
    assert any("t2: depends on cancelled t1" in e for e in errors(tasks))
    both = [t("t1", status="cancelled"), t("t2", deps=["t1"], status="cancelled")]
    assert errors(both) == []


def test_cancelled_tasks_skip_repo_and_question_rules():
    assert errors([t("t1", repo="web", status="cancelled")]) == []
    assert errors([t("t1", q=["a --- b --- c"], status="cancelled")]) == []


def test_separator_with_no_answer_in_a_question():
    # "Q --- " has the separator but nothing after it: neither a clean question nor an answer
    es = errors([t("t1", q=["Which repo? --- "])])
    assert any("t1: an open question must not contain ' --- '" in e for e in es)
    assert errors([t("t1", q=["Which? --- api"])]) == []
    assert errors([t("t1", q=["Which? --- "], status="cancelled")]) == []


def test_project_slug_keeps_a_good_one_and_repairs_a_bad_one():
    assert project_slug("hubspot-dlq", "x") == "hubspot-dlq"
    assert project_slug("HubSpot DLQ!", "x") == "hubspot-dlq"


def test_project_slug_falls_back_to_title():
    assert project_slug("", "HubSpot DLQ") == "hubspot-dlq"


def test_project_slug_always_matches():
    for raw, title in [("../etc", ""), ("", ""), ("!!!", "???"), ("a" * 80, ""), ("-x", "")]:
        slug = project_slug(raw, title)
        assert PROJECT_SLUG.match(slug), (raw, title, slug)
    assert len(project_slug("w" * 80, "")) <= 40


def test_records_from_report():
    report = PlannerReport.model_validate(
        {
            "project": {"slug": "p", "title": "P", "description": "d"},
            "objective": {"goal": "g", "done_when": ["x"]},
            "tasks": [
                {
                    "id": "t1",
                    "title": "T",
                    "description": "d",
                    "target_repo": "api",
                    "acceptance_criteria": ["a"],
                    "open_questions": ["q?"],
                },
                {
                    "id": "t2",
                    "title": "U",
                    "description": "e",
                    "target_repo": "web",
                    "acceptance_criteria": ["b"],
                    "depends_on": ["t1"],
                },
            ],
        }
    )
    recs = records_from_report(report)
    assert [r.id for r in recs] == ["t1", "t2"]
    assert all(r.status == "draft" for r in recs)
    assert recs[0].open_questions == ["q?"] and recs[1].depends_on == ["t1"]
    assert recs[1].target_repo == "web" and recs[1].context == ""
