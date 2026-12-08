from claude_graph.prbody import render_pr_body

CRITERIA = ["GET /health answers 200", "the route is documented"]


def test_criteria_are_ticked_only_where_qa_verified_them():
    body = render_pr_body(
        "## What\n- a route",
        CRITERIA,
        [{"n": 1, "met": True, "evidence": "health.spec.ts in unit-tests"}],
        "pass",
        "build: pass https://ci/1",
    )
    assert body.startswith("## What\n- a route")
    assert "- [x] 1. GET /health answers 200 (health.spec.ts in unit-tests)" in body
    assert "- [ ] 2. the route is documented" in body
    assert "## Blocked on" not in body


def test_blocked_on_says_what_ci_and_qa_left_open_and_comes_first():
    body = render_pr_body(
        "## What\n- a route",
        CRITERIA,
        [{"n": 2, "met": False, "evidence": "README has no /health section"}],
        "fail",
        "build: pass https://ci/1\nintegration: fail https://ci/2\nlint: pending",
    )
    assert body.startswith("## Blocked on\n\n")
    blocked = body.split("## What")[0]
    assert "CI `integration` failed" in blocked and "CI `lint` is still running" in blocked
    assert "criterion 2: README has no /health section" in blocked
    assert "build" not in blocked


def test_a_ci_run_that_did_not_finish_or_could_not_be_read_is_a_blocker():
    assert "CI is still running" in render_pr_body(
        "b", [], [], "timeout", "CI still running after 900 s"
    )
    assert "CI could not be read" in render_pr_body("b", [], [], "error", "push rejected")


def test_depends_on_sits_between_the_coders_text_and_the_criteria():
    body = render_pr_body("b", CRITERIA, [], "pass", "", ["https://github.com/o/infra/pull/3"])
    assert body.index("## Depends on") < body.index("## Acceptance criteria")
    assert "- https://github.com/o/infra/pull/3" in body


def test_a_result_for_a_criterion_that_does_not_exist_is_ignored():
    body = render_pr_body("b", CRITERIA, [{"n": 7, "met": False, "evidence": "x"}], "pass", "")
    assert "## Blocked on" not in body and "criterion 7" not in body
