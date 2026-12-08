import tempfile
from pathlib import Path

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from claude_graph.graph import Settings, build_graph
from claude_graph.review import REPLY_RULES, SIGN
from claude_graph.state import initial_state
from fake_runner import APPROVE, CODED, PLAN, QA_PASS, SPEC, FakeRunner, report, result

QA_FAIL = result(report({"passed": False, "report": "QA-FAILED-X"}))
CHANGES = result(report({"verdict": "changes", "notes": "FIX-THIS"}))
REDESIGN = result(report({"verdict": "redesign", "notes": "WRONG-PLACE"}))


NO_BOTS = Settings(review_bots=())


def run(
    scripts,
    max_iterations=3,
    settings=None,
    github=None,
    publish=False,
    review_dir=None,
    **state,
):
    runner = FakeRunner({"pm": [SPEC], **{k: list(v) for k, v in scripts.items()}})
    graph = build_graph(
        runner,
        # Review bots are opt-in here; the tests that need them configure them.
        settings or Settings(review_bots=()),
        github=github,
        bot_timeout_s=0,
        review_dir=review_dir or Path(tempfile.mkdtemp()),
        review_poll_s=0,
    )
    final = graph.invoke(
        initial_state(
            task_id="t1",
            request="REQ",
            repo="/r",
            max_iterations=max_iterations,
            publish=publish,
            **state,
        )
    )
    return final, runner


def prompt_for(runner, role, nth=0):
    return [c["prompt"] for c in runner.calls if c["role"] == role][nth]


def test_happy_path():
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]}
    )
    assert runner.roles() == ["pm", "architect", "coder", "qa", "reviewer"]
    assert final["status"] == "done"
    assert final["plan"] == "THE-PLAN"
    assert final["coder_summary"] == "CODED-IT"
    assert final["qa_passed"] is True
    assert final["review_verdict"] == "approve"
    assert final["iteration"] == 1
    assert (final["branch"], final["base_sha"], final["worktree"]) == (
        "t1",
        "abc123",
        "/tmp/wt/t1",
    )
    assert [s["role"] for s in final["steps"]] == ["pm", "architect", "coder", "qa", "reviewer"]
    assert all(s["parsed_ok"] for s in final["steps"])
    assert [c["attempt"] for c in runner.calls] == [1, 1, 1, 1, 1]


def test_models_and_efforts_come_from_settings():
    settings = Settings(models={"coder": "sonnet"}, efforts={"qa": "low"})
    _, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]},
        settings=settings,
    )
    by_role = {c["role"]: c for c in runner.calls}
    assert (by_role["coder"]["model"], by_role["coder"]["effort"]) == ("sonnet", "xhigh")
    assert (by_role["qa"]["model"], by_role["qa"]["effort"]) == ("opus", "low")


def test_default_models_per_role():
    _, runner = run({"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]})
    assert {c["role"]: c["model"] for c in runner.calls} == {
        "pm": "opus",
        "architect": "opus",
        "coder": "opus",
        "qa": "opus",
        "reviewer": "opus",
    }
    assert {c["effort"] for c in runner.calls} == {"xhigh"}


def test_qa_failure_loops_to_coder_with_the_report():
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [CODED, CODED],
            "qa": [QA_FAIL, QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    assert runner.roles() == ["pm", "architect", "coder", "qa", "coder", "qa", "reviewer"]
    assert final["status"] == "done"
    assert final["iteration"] == 2
    assert "QA-FAILED-X" in runner.calls[4]["prompt"]
    assert runner.calls[4]["attempt"] == 2


def test_changes_requested_loops_to_coder_with_the_notes():
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [CODED, CODED],
            "qa": [QA_PASS, QA_PASS],
            "reviewer": [CHANGES, APPROVE],
        }
    )
    assert runner.roles() == [
        "pm",
        "architect",
        "coder",
        "qa",
        "reviewer",
        "coder",
        "qa",
        "reviewer",
    ]
    assert "FIX-THIS" in runner.calls[5]["prompt"]
    assert final["status"] == "done"


def test_redesign_goes_back_to_the_architect():
    final, runner = run(
        {
            "architect": [PLAN, result(report({"plan": "PLAN-2"}))],
            "coder": [CODED, CODED],
            "qa": [QA_PASS, QA_PASS],
            "reviewer": [REDESIGN, APPROVE],
        }
    )
    assert runner.roles() == [
        "pm",
        "architect",
        "coder",
        "qa",
        "reviewer",
        "architect",
        "coder",
        "qa",
        "reviewer",
    ]
    assert "WRONG-PLACE" in runner.calls[5]["prompt"]
    assert final["plan"] == "PLAN-2"
    assert final["status"] == "done"


def test_iteration_cap_ends_exhausted():
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED, CODED], "qa": [QA_FAIL, QA_FAIL]}, max_iterations=2
    )
    assert runner.roles() == ["pm", "architect", "coder", "qa", "coder", "qa"]
    assert final["status"] == "exhausted"
    assert final["qa_passed"] is False


def test_redesign_on_the_last_iteration_is_exhausted_not_another_plan():
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [REDESIGN]},
        max_iterations=1,
    )
    assert runner.roles() == ["pm", "architect", "coder", "qa", "reviewer"]
    assert final["status"] == "exhausted"
    assert final["review_verdict"] == "redesign"


def test_architect_box_failure_ends_failed():
    final, runner = run({"architect": [result(None, exit_code=1)]})
    assert runner.roles() == ["pm", "architect"]
    assert final["status"] == "failed"


def test_architect_without_a_report_keeps_its_text_as_the_plan():
    final, _ = run(
        {
            "architect": [result("just prose, no block")],
            "coder": [CODED],
            "qa": [QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    assert final["plan"] == "just prose, no block"
    assert final["status"] == "done"
    assert final["steps"][1]["parsed_ok"] is False


def test_qa_without_a_verdict_is_a_fail():
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [CODED, CODED],
            "qa": [result("ran stuff, forgot the block"), QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    assert runner.roles()[:5] == ["pm", "architect", "coder", "qa", "coder"]
    assert "no verdict" in runner.calls[4]["prompt"]
    assert final["status"] == "done"


def test_reviewer_box_crash_is_changes_requested():
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [CODED, CODED],
            "qa": [QA_PASS, QA_PASS],
            "reviewer": [result(None, exit_code=1), APPROVE],
        }
    )
    assert runner.roles() == [
        "pm",
        "architect",
        "coder",
        "qa",
        "reviewer",
        "coder",
        "qa",
        "reviewer",
    ]
    assert final["status"] == "done"


def test_checkpointed_run_resumes_as_a_no_op_when_finished():
    runner = FakeRunner(
        {
            "pm": [SPEC],
            "architect": [PLAN],
            "coder": [CODED],
            "qa": [QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    with SqliteSaver.from_conn_string(":memory:") as saver:
        graph = build_graph(runner, Settings(), checkpointer=saver)
        config = {"configurable": {"thread_id": "t1"}}
        graph.invoke(initial_state(task_id="t1", request="REQ", repo="/r"), config)
        assert len(runner.calls) == 5
        assert graph.get_state(config).next == ()
        assert graph.get_state(config).values["status"] == "done"


def test_pm_spec_and_criteria_reach_every_later_role():
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]}
    )
    assert final["spec"] == "THE-SPEC"
    assert final["acceptance_criteria"] == ["AC-ONE", "AC-TWO"]
    for call in runner.calls[1:]:
        assert "THE-SPEC" in call["prompt"]
        assert "2. AC-TWO" in call["prompt"]
    assert "THE-SPEC" not in runner.calls[0]["prompt"]


def test_pm_box_failure_ends_failed_before_the_architect():
    runner = FakeRunner({"pm": [result(None, exit_code=1)]})
    final = build_graph(runner, Settings()).invoke(
        initial_state(task_id="t1", request="REQ", repo="/r")
    )
    assert runner.roles() == ["pm"]
    assert final["status"] == "failed"


def test_pm_without_a_report_keeps_its_text_as_the_spec():
    runner = FakeRunner(
        {
            "pm": [result("prose spec")],
            "architect": [PLAN],
            "coder": [CODED],
            "qa": [QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    final = build_graph(runner, Settings()).invoke(
        initial_state(task_id="t1", request="REQ", repo="/r")
    )
    assert final["spec"] == "prose spec"
    assert final["acceptance_criteria"] == []
    assert final["status"] == "done"


def test_a_failed_qa_box_cannot_pass_even_with_a_valid_block():
    broken_pass = result(report({"passed": True, "report": "green"}), exit_code=124)
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [CODED, CODED],
            "qa": [broken_pass, QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    assert final["status"] == "done"
    assert runner.roles() == ["pm", "architect", "coder", "qa", "coder", "qa", "reviewer"]


def test_a_failed_reviewer_box_asks_for_changes_even_with_an_approve_block():
    broken_approve = result(report({"verdict": "approve", "notes": "lgtm"}), exit_code=1)
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [CODED, CODED],
            "qa": [QA_PASS, QA_PASS],
            "reviewer": [broken_approve, APPROVE],
        }
    )
    assert final["status"] == "done"
    assert runner.roles().count("reviewer") == 2


def test_a_failed_coder_box_fails_the_task_instead_of_running_qa():
    crashed = result(None, exit_code=127)
    final, runner = run({"architect": [PLAN], "coder": [crashed]})
    assert final["status"] == "failed"
    assert runner.roles() == ["pm", "architect", "coder"]
    assert "exit 127" in final["coder_summary"]


def test_publish_pushes_opens_a_draft_pr_and_hands_ci_to_qa():
    from fake_github import FakeGitHub

    gh = FakeGitHub(checks=("pass", "build: pass https://ci/1"))
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]},
        github=gh,
        publish=True,
    )
    assert final["status"] == "done"
    assert gh.calls == [
        "push",
        "ensure_pr",
        "wait_checks",
        "update_pr",  # the body, with what CI left open
        "update_pr",  # the body, with the criteria qa verified
        "mark_ready",
        "bot_present",
        "review_scan",
    ]
    assert final["pr_url"].endswith("/pull/7") and final["pr_number"] == 7
    assert final["ci_status"] == "pass" and "build: pass" in final["ci_summary"]
    assert "https://ci/1" in prompt_for(runner, "qa") and "pull/7" in prompt_for(runner, "qa")
    assert "gh pr diff 7" in prompt_for(runner, "reviewer")


def test_a_coder_loop_pushes_again_but_keeps_one_pr():
    from fake_github import FakeGitHub

    gh = FakeGitHub()
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [CODED, CODED],
            "qa": [QA_FAIL, QA_PASS],
            "reviewer": [APPROVE],
        },
        github=gh,
        publish=True,
    )
    assert final["status"] == "done" and final["pr_number"] == 7
    assert gh.calls.count("push") == 2 and gh.calls.count("mark_ready") == 1
    assert runner.roles() == ["pm", "architect", "coder", "qa", "coder", "qa", "reviewer"]


def test_a_failed_ci_reaches_qa_and_a_changes_verdict_does_not_mark_ready():
    from fake_github import FakeGitHub

    gh = FakeGitHub(checks=("fail", "e2e: fail https://ci/9"))
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_FAIL], "reviewer": [CHANGES]},
        max_iterations=1,
        github=gh,
        publish=True,
    )
    assert final["status"] == "exhausted"
    assert "e2e: fail" in prompt_for(runner, "qa") and "mark_ready" not in gh.calls


def test_a_push_failure_fails_the_task_before_qa():
    from fake_github import FakeGitHub

    gh = FakeGitHub(fail_push=True)
    final, runner = run({"architect": [PLAN], "coder": [CODED]}, github=gh, publish=True)
    assert final["status"] == "failed" and "push rejected" in final["ci_summary"]
    assert runner.roles() == ["pm", "architect", "coder"]


def test_without_publish_the_flow_stays_local():
    from fake_github import FakeGitHub

    gh = FakeGitHub()
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]}, github=gh
    )
    assert final["status"] == "done" and gh.calls == [] and "pr_url" not in final
    assert "full test suite" in prompt_for(runner, "qa").lower()


def test_publish_uses_the_coder_pr_title_and_body_and_updates_them_each_run():
    from fake_github import FakeGitHub

    gh = FakeGitHub()
    first = result(
        report({"summary": "s", "pr_title": "feat(x): add y [DPT-0]", "pr_body": "## What\n- y"})
    )
    second = result(
        report(
            {
                "summary": "s2",
                "pr_title": "feat(x): add y and z [DPT-0]",
                "pr_body": "## What\n- y\n- z",
            }
        )
    )
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [first, second],
            "qa": [QA_FAIL, QA_PASS],
            "reviewer": [APPROVE],
        },
        github=gh,
        publish=True,
    )
    assert final["status"] == "done"
    assert (
        gh.titles[0] == "feat(x): add y [DPT-0]" and gh.titles[-1] == "feat(x): add y and z [DPT-0]"
    )
    assert gh.bodies[-1].startswith("## What\n- y\n- z")


def test_publish_falls_back_to_the_request_when_the_coder_gave_no_title():
    from fake_github import FakeGitHub

    gh = FakeGitHub()
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]},
        github=gh,
        publish=True,
    )
    assert final["status"] == "done" and gh.titles[0] == "REQ"


def test_the_pm_names_the_branch_and_everything_after_uses_it():
    from fake_github import FakeGitHub

    gh = FakeGitHub()
    named = result(
        report({"spec": "S", "acceptance_criteria": [], "slug": "optimize-product-read"})
    )
    runner = FakeRunner(
        {
            "pm": [named],
            "architect": [PLAN],
            "coder": [CODED],
            "qa": [QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    graph = build_graph(runner, NO_BOTS, github=gh)
    final = graph.invoke(initial_state(task_id="t1", request="REQ", repo="/r", publish=True))
    assert final["status"] == "done" and final["branch"] == "optimize-product-read"
    assert gh.renamed == [("t1", "optimize-product-read")]
    assert gh.pushed == ["optimize-product-read"]
    assert "optimize-product-read" in prompt_for(runner, "coder")


def test_a_bad_or_taken_slug_keeps_the_task_branch():
    from fake_github import FakeGitHub

    bad = result(report({"spec": "S", "acceptance_criteria": [], "slug": "Not A Slug!"}))
    gh = FakeGitHub()
    runner = FakeRunner(
        {"pm": [bad], "architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]}
    )
    final = build_graph(runner, NO_BOTS, github=gh).invoke(
        initial_state(task_id="t1", request="REQ", repo="/r", publish=True)
    )
    assert final["branch"] == "t1" and gh.renamed == []
    taken = FakeGitHub(rename_ok=False)
    good = result(report({"spec": "S", "acceptance_criteria": [], "slug": "optimize-product-read"}))
    runner = FakeRunner(
        {
            "pm": [good],
            "architect": [PLAN],
            "coder": [CODED],
            "qa": [QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    final = build_graph(runner, NO_BOTS, github=taken).invoke(
        initial_state(task_id="t1", request="REQ", repo="/r", publish=True)
    )
    assert final["branch"] == "t1" and taken.pushed == ["t1"]


@pytest.mark.parametrize(
    ("slug", "branch"),
    [
        ("refactor/partnership-product-read", "refactor/partnership-product-read"),
        ("partnership-product-read", "partnership-product-read"),
        ("Not A Slug!", None),
        ("a..b", None),
        ("/leading", None),
        ("trailing/", None),
        ("-dash", None),
        ("x" * 70, None),
    ],
)
def test_the_pm_slug_becomes_the_branch_only_when_it_is_a_sane_ref(slug, branch):
    from claude_graph.graph import _branch_for

    assert _branch_for(slug) == branch


RISKY = result(report({"summary": "CODED-IT", "risk": "high"}))


def test_the_coder_rates_the_risk_and_the_host_labels_the_pr():
    from fake_github import FakeGitHub

    gh = FakeGitHub()
    final, _ = run(
        {"architect": [PLAN], "coder": [RISKY], "qa": [QA_PASS], "reviewer": [APPROVE]},
        github=gh,
        publish=True,
    )
    assert final["risk"] == "high" and gh.labels == [(7, "high")]
    assert gh.calls.index("label_risk") > gh.calls.index("ensure_pr")


def test_the_reviewer_corrects_the_risk_and_an_unknown_level_is_ignored():
    from fake_github import FakeGitHub

    gh = FakeGitHub()
    corrected = result(report({"verdict": "approve", "notes": "lgtm", "risk": "medium"}))
    final, _ = run(
        {"architect": [PLAN], "coder": [RISKY], "qa": [QA_PASS], "reviewer": [corrected]},
        github=gh,
        publish=True,
    )
    assert final["risk"] == "medium" and gh.labels == [(7, "high"), (7, "medium")]
    odd = result(report({"summary": "CODED-IT", "risk": "meh"}))
    final, _ = run(
        {"architect": [PLAN], "coder": [odd], "qa": [QA_PASS], "reviewer": [APPROVE]},
        github=FakeGitHub(),
        publish=True,
    )
    assert "risk" not in final


def test_a_label_failure_is_a_note_not_a_failure():
    from fake_github import FakeGitHub

    gh = FakeGitHub(fail_label=True)
    final, _ = run(
        {"architect": [PLAN], "coder": [RISKY], "qa": [QA_PASS], "reviewer": [APPROVE]},
        github=gh,
        publish=True,
    )
    assert final["status"] == "done" and "risk label: label: HTTP 403" in final["ci_summary"]


def test_coderabbit_findings_after_approval_send_the_task_back_to_the_coder():
    from fake_github import FakeGitHub

    from claude_graph.github import BotReview

    gh = FakeGitHub(
        bot=[
            BotReview("actionable", "CodeRabbit posted 2 actionable comment(s) at T1"),
            BotReview("clean", "CodeRabbit: no actionable comments at T2"),
        ]
    )
    final, runner = run(
        {
            "architect": [PLAN],
            "coder": [CODED, CODED],
            "qa": [QA_PASS, QA_PASS],
            "reviewer": [APPROVE, APPROVE],
        },
        github=gh,
        publish=True,
    )
    assert runner.roles() == [
        "pm",
        "architect",
        "coder",
        "qa",
        "reviewer",
        "coder",
        "qa",
        "reviewer",
    ]
    assert final["status"] == "done" and final["bot_review"].startswith("CodeRabbit: no actionable")
    assert gh.calls.count("mark_ready") == 2 and gh.calls.count("wait_bot_review") == 2
    assert "After approval, CodeRabbit posted 2 actionable" in prompt_for(runner, "coder", 1)
    assert REPLY_RULES in prompt_for(runner, "coder", 1)
    assert SIGN in REPLY_RULES and "resolve" in REPLY_RULES
    assert f"<login>-dev {SIGN}" in REPLY_RULES, "the coder signs as <login>-dev"


def test_no_bot_or_no_bot_review_in_time_finishes_the_task():
    from fake_github import FakeGitHub

    from claude_graph.github import BotReview

    silent = FakeGitHub()
    final, runner = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]},
        github=silent,
        publish=True,
    )
    assert final["status"] == "done" and "wait_bot_review" not in silent.calls
    slow = FakeGitHub(bot=[BotReview("none", "no CodeRabbit review within 1 s")])
    final, _ = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]},
        github=slow,
        publish=True,
    )
    assert final["status"] == "done" and final["bot_review"] == "no CodeRabbit review within 1 s"


def test_coderabbit_findings_at_the_cap_exhaust_the_task():
    from fake_github import FakeGitHub

    from claude_graph.github import BotReview

    gh = FakeGitHub(bot=[BotReview("actionable", "CodeRabbit posted 1 actionable comment(s) at T")])
    final, _ = run(
        {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]},
        max_iterations=1,
        github=gh,
        publish=True,
    )
    assert final["status"] == "exhausted" and final["review_verdict"] == "changes"


# --- review bots after an approval (alteos-dave-ai) --------------------------------------

DAVE = ("alteos-dave-ai",)
WITH_DAVE = Settings(review_bots=DAVE, review_asks=2)
ONE_ROUND = {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]}
TWO_ROUNDS = {
    "architect": [PLAN],
    "coder": [CODED, CODED],
    "qa": [QA_PASS, QA_PASS],
    "reviewer": [APPROVE, APPROVE],
}


def _scan(
    head="h1", reviews=(), limits=(), findings=(), refusals=(), open_threads=(), unresolved=0
):
    from claude_graph.review import ReviewScan

    return ReviewScan(
        head=head,
        state="OPEN",
        draft=False,
        reviews=tuple(reviews),
        limits=tuple(limits),
        findings=tuple(findings),
        refusals=tuple(refusals),
        open_threads=tuple(open_threads),
        unresolved=unresolved,
    )


def _dave(state, at="2099-01-01T00:00:00Z"):
    from claude_graph.review import Review

    return Review("alteos-dave-ai", at, state, "bot")


def _thread():
    from claude_graph.review import Finding

    return Finding("thread PRRT_9", "u9", "src/a.ts:3", "alteos-dave-ai", "Null deref on retry")


def test_dave_is_asked_after_an_approval_and_his_approval_finishes_the_task():
    from fake_github import FakeGitHub

    gh = FakeGitHub(scans=[_scan(), _scan(reviews=[_dave("APPROVED")])])
    final, _ = run(ONE_ROUND, settings=WITH_DAVE, github=gh, publish=True)
    assert final["status"] == "done" and gh.asked == [(7, "alteos-dave-ai")]
    assert "alteos-dave-ai approved PR #7 at h1" in final["bot_review"]


def test_daves_findings_go_back_to_the_coder_and_the_new_head_is_asked_about():
    from fake_github import FakeGitHub

    gh = FakeGitHub(
        scans=[
            _scan(),
            _scan(reviews=[_dave("COMMENTED")], findings=[_thread()]),
            _scan(head="h2"),
            _scan(head="h2", reviews=[_dave("APPROVED")]),
        ]
    )
    final, runner = run(TWO_ROUNDS, settings=WITH_DAVE, github=gh, publish=True)
    assert [r for r in runner.roles() if r == "coder"] == ["coder", "coder"]
    assert final["status"] == "done" and len(gh.asked) == 2
    brief = prompt_for(runner, "coder", 1)
    assert "thread PRRT_9" in brief and "Null deref on retry" in brief and "Fixed in" in brief
    assert [a["head"] for a in final["review_asks"]] == ["h1", "h2"]


def test_an_answered_but_unapproved_head_is_asked_again_up_to_the_cap():
    from fake_github import FakeGitHub

    gh = FakeGitHub(scans=[_scan(), _scan(reviews=[_dave("COMMENTED")])])
    final, runner = run(ONE_ROUND, settings=WITH_DAVE, github=gh, publish=True)
    assert len(gh.asked) == 2, "asked, answered without approving, asked once more"
    assert final["status"] == "done" and runner.roles().count("coder") == 1
    assert "has not approved PR #7 at h1 after 2 asks" in final["bot_review"]
    assert "claude-graph run --resume t1 --review" in final["bot_review"]


def test_a_usage_limit_stops_the_asking_until_the_reset(tmp_path):
    from fake_github import FakeGitHub

    from claude_graph.review import LimitReply

    limit = LimitReply("alteos-dave-ai", "2099-01-01T14:39:12Z", "2099-01-01T15:40:00Z")
    gh = FakeGitHub(scans=[_scan(), _scan(limits=[limit])])
    final, _ = run(ONE_ROUND, settings=WITH_DAVE, github=gh, publish=True, review_dir=tmp_path)
    assert len(gh.asked) == 1 and final["status"] == "done"
    assert "usage limit until 2099-01-01T15:40:00Z" in final["bot_review"]
    assert "a human approval of the PR lets it through" in final["bot_review"]
    later = FakeGitHub()
    final, _ = run(ONE_ROUND, settings=WITH_DAVE, github=later, publish=True, review_dir=tmp_path)
    assert later.asked == [], "no task asks a limited bot before its reset"
    assert "usage limit until" in final["bot_review"]


def test_a_humans_approval_needs_no_bot():
    from fake_github import FakeGitHub

    from claude_graph.review import Review

    human = Review("alice", "2099-01-01T00:00:00Z", "APPROVED", "human")
    gh = FakeGitHub(scans=[_scan(reviews=[human])])
    final, _ = run(ONE_ROUND, settings=WITH_DAVE, github=gh, publish=True)
    assert gh.asked == [] and "a human approved PR #7" in final["bot_review"]


def test_a_silent_bot_ends_the_wait_and_the_task_is_done():
    from fake_github import FakeGitHub

    gh = FakeGitHub(scans=[_scan()])
    final, _ = run(ONE_ROUND, settings=WITH_DAVE, github=gh, publish=True)
    assert len(gh.asked) == 1 and final["status"] == "done"
    assert "no review from alteos-dave-ai within 0 s" in final["bot_review"]


def test_a_persons_open_thread_goes_back_even_with_no_bots_configured():
    from fake_github import FakeGitHub

    gh = FakeGitHub(scans=[_scan(findings=[_thread()]), _scan(head="h2")])
    final, runner = run(TWO_ROUNDS, github=gh, publish=True)
    assert runner.roles().count("coder") == 2 and final["status"] == "done" and gh.asked == []


def test_an_unreadable_pr_is_a_note_not_a_failure():
    from fake_github import FakeGitHub

    gh = FakeGitHub(fail_scan=True)
    final, _ = run(ONE_ROUND, settings=WITH_DAVE, github=gh, publish=True)
    assert final["status"] == "done" and "could not read the PR's reviews" in final["bot_review"]


ALL_DONE = {"architect": [PLAN], "coder": [CODED], "qa": [QA_PASS], "reviewer": [APPROVE]}


def test_pm_keeps_the_fixed_criteria_and_adds_its_own():
    final, _ = run(ALL_DONE, fixed_criteria=["FIXED-1", "AC-ONE"])
    assert final["acceptance_criteria"] == ["FIXED-1", "AC-ONE", "AC-TWO"]


def test_pm_without_a_report_keeps_the_fixed_criteria():
    final, _ = run({**ALL_DONE, "pm": [result("no json")]}, fixed_criteria=["FIXED-1"])
    assert final["acceptance_criteria"] == ["FIXED-1"]


def test_base_ref_reaches_every_box():
    _, runner = run(ALL_DONE, base_ref="feat/dep")
    assert {c["base"] for c in runner.calls} == {"feat/dep"}
    _, runner = run(ALL_DONE)
    assert {c["base"] for c in runner.calls} == {None}


def test_publish_appends_depends_on():
    from fake_github import FakeGitHub

    gh = FakeGitHub()
    run(
        ALL_DONE,
        github=gh,
        publish=True,
        depends_on_prs=["https://github.com/o/infra/pull/3"],
    )
    assert "## Depends on\n\n- https://github.com/o/infra/pull/3" in gh.bodies[0]


def test_initial_state_without_project_fields_is_unchanged():
    s = initial_state(task_id="t1", request="R", repo="/r")
    assert not {"base_ref", "fixed_criteria", "depends_on_prs", "project", "panel_task"} & s.keys()


# --- threads left open block alteos-dave-ai ----------------------------------------------


def _open_thread():
    from claude_graph.review import Finding

    return Finding("open thread PRRT_7", "u7", "src/a.ts:5", "coderabbitai", "Left as is")


def test_an_open_thread_goes_to_the_coder_once_and_then_waits_on_you():
    from fake_github import FakeGitHub

    refused = _dave("COMMENTED")
    gh = FakeGitHub(
        scans=[
            _scan(
                reviews=[refused], refusals=[refused], open_threads=[_open_thread()], unresolved=1
            )
        ]
    )
    final, runner = run(TWO_ROUNDS, settings=WITH_DAVE, github=gh, publish=True)
    assert runner.roles().count("coder") == 2, "handed over once"
    assert runner.roles().count("qa") == 1 and runner.roles().count("reviewer") == 1, (
        "resolving a thread changes no code: no second qa or review"
    )
    assert "open thread PRRT_7" in prompt_for(runner, "coder", 1)
    assert final["status"] == "done" and final["review_verdict"] == "approve"
    assert gh.asked == [], "no ask is spent while a thread is open"
    assert "wait on you" in final["bot_review"] and "u7" in final["bot_review"]


def test_a_coder_that_changes_code_for_an_open_thread_is_reviewed_again():
    from fake_github import FakeGitHub

    refused = _dave("COMMENTED")
    gh = FakeGitHub(
        scans=[
            _scan(
                reviews=[refused], refusals=[refused], open_threads=[_open_thread()], unresolved=1
            )
        ],
        pushed_heads=["h1", "h2"],
    )
    _, runner = run(TWO_ROUNDS, settings=WITH_DAVE, github=gh, publish=True)
    assert runner.roles().count("qa") == 2


def test_a_refusal_over_threads_since_resolved_gets_one_ask_past_the_cap():
    from fake_github import FakeGitHub

    refused = _dave("COMMENTED")
    gh = FakeGitHub(
        scans=[_scan()],
        on_ask=[
            _scan(reviews=[refused], refusals=[refused]),
            _scan(reviews=[_dave("APPROVED", at="2099-01-02T00:00:00Z")]),
        ],
    )
    once = Settings(review_bots=DAVE, review_asks=1)
    final, _ = run(ONE_ROUND, settings=once, github=gh, publish=True)
    assert len(gh.asked) == 2 and "alteos-dave-ai approved PR #7" in final["bot_review"]


def test_follow_ups_the_builders_report_are_kept():
    from fake_runner import report, result

    coded = result(report({"summary": "CODED-IT", "follow_ups": ["Guard the sweep (a.ts:3)"]}))
    passed = result(report({"passed": True, "report": "ok", "follow_ups": ["Log it (b.ts:9)"]}))
    final, _ = run({"architect": [PLAN], "coder": [coded], "qa": [passed], "reviewer": [APPROVE]})
    assert final["follow_ups"] == ["Guard the sweep (a.ts:3)", "Log it (b.ts:9)"]


def test_the_host_keeps_the_pr_bodys_criteria_and_blockers_current():
    from fake_github import FakeGitHub

    from fake_runner import report, result

    verified = result(
        report(
            {
                "passed": True,
                "report": "ok",
                "criteria": [
                    {"n": 1, "met": True, "evidence": "unit-tests (1)"},
                    {"n": 2, "met": True, "evidence": "README.md:12"},
                ],
            }
        )
    )
    gh = FakeGitHub(checks=("fail", "integration: fail https://ci/2"))
    run(
        {"architect": [PLAN], "coder": [CODED], "qa": [verified], "reviewer": [APPROVE]},
        github=gh,
        publish=True,
    )
    after_publish, after_qa = gh.bodies[-2], gh.bodies[-1]
    assert "- [ ] 1. AC-ONE" in after_publish and "CI `integration` failed" in after_publish
    assert (
        "- [x] 1. AC-ONE (unit-tests (1))" in after_qa
        and "- [x] 2. AC-TWO (README.md:12)" in after_qa
    )
    assert after_qa.startswith("## Blocked on"), "the CI failure still stands after qa"
