import pytest

from claude_graph.roles import PROJECT_ROLES, ROLE_NAMES, ROLES_DIR, system_prompt, user_prompt
from claude_graph.state import initial_state


def state(**overrides):
    s = initial_state(task_id="t1", request="add a /health route", repo="/r", max_iterations=3)
    s.update(overrides)
    return s


@pytest.mark.parametrize("role", ROLE_NAMES)
def test_system_prompt_is_persona_plus_shared_rules(role):
    text = system_prompt(role)
    assert "## Report" in text  # every persona ends with its json contract
    assert "## Shared rules" in text  # _rules.md
    assert "## Standards" in text  # _standards.md
    for rule in (
        "### Single responsibility",
        "### DRY",
        "### KISS",
        "### YAGNI",
        "### Modern practice (2026)",
        "### Security",
    ):
        assert rule in text
    assert text.index("## Report") < text.index("## Shared rules") < text.index("## Standards")


def test_unknown_role_is_an_error():
    with pytest.raises(KeyError):
        system_prompt("manager")
    with pytest.raises(KeyError):
        user_prompt("manager", state())


def test_every_prompt_names_task_branch_base_and_request():
    s = state(branch="t1", base_sha="abc123", iteration=2)
    for role in ROLE_NAMES:
        text = user_prompt(role, s)
        assert "# Task t1" in text
        assert "t1" in text
        assert "abc123" in text
        assert "add a /health route" in text
        assert "attempt 2 of 3" in text


def test_branch_is_predictable_before_the_first_box():
    assert "t1" in user_prompt("architect", state())


def test_first_coder_attempt_has_the_plan_and_no_history():
    text = user_prompt("coder", state(plan="PLAN-TEXT"))
    assert "PLAN-TEXT" in text
    assert "Previous QA report" not in text
    assert "Previous review notes" not in text


def test_coder_retry_sees_qa_and_review():
    text = user_prompt("coder", state(plan="P", qa_report="QA-FAIL", review_notes="REVIEW-NOTES"))
    assert "QA-FAIL" in text
    assert "REVIEW-NOTES" in text


def test_architect_redesign_sees_review_notes_only_on_redesign():
    assert "WHY" in user_prompt("architect", state(review_verdict="redesign", review_notes="WHY"))
    assert "WHY" not in user_prompt(
        "architect", state(review_verdict="changes", review_notes="WHY")
    )


def test_pm_sees_only_the_request_and_everyone_after_sees_the_spec():
    s = state(spec="SPEC-TEXT", acceptance_criteria=["first check", "second check"])
    assert "SPEC-TEXT" not in user_prompt("pm", s)
    for role in ("architect", "coder", "qa", "reviewer"):
        text = user_prompt(role, s)
        assert "SPEC-TEXT" in text
        assert "1. first check\n2. second check" in text


def test_qa_and_reviewer_see_the_coder_summary():
    s = state(plan="P", coder_summary="CODER-SAID", qa_report="QA-SAID")
    assert "CODER-SAID" in user_prompt("qa", s)
    assert "CODER-SAID" in user_prompt("reviewer", s)
    assert "QA-SAID" in user_prompt("reviewer", s)
    assert "QA-SAID" not in user_prompt("qa", s)


def test_qa_brief_hands_non_unit_tests_to_ci_when_there_is_a_pr():
    text = user_prompt(
        "qa",
        state(
            publish=True,
            pr_url="https://github.com/o/r/pull/7",
            pr_number=7,
            ci_status="fail",
            ci_summary="e2e: fail https://ci/9",
        ),
    )
    assert "unit tests" in text and "https://ci/9" in text and "pull/7" in text
    assert "ci_status" not in text  # prose, not a dump


def test_qa_brief_without_a_pr_runs_everything_locally():
    text = user_prompt("qa", state())
    assert "full test suite" in text.lower()


def test_reviewer_brief_points_at_the_pull_request():
    text = user_prompt("reviewer", state(pr_url="https://github.com/o/r/pull/7", pr_number=7))
    assert "gh pr diff 7" in text and "gh pr review 7" in text


def test_coder_brief_says_the_host_pushes():
    assert "Do not push" in user_prompt("coder", state(publish=True))


def test_coder_persona_asks_for_a_commit_style_title_and_a_checklist_body():
    text = system_prompt("coder")
    assert "pr_title" in text and "pr_body" in text
    assert "commitlint" in text and "PULL_REQUEST_TEMPLATE" in text
    assert "- [ ]" in text  # the checklist shape is given, not described


def test_pm_persona_asks_for_a_branch_slug():
    text = system_prompt("pm")
    assert '"slug"' in text and "kebab-case" in text


def test_coder_persona_knows_when_and_how_to_stack():
    text = system_prompt("coder")
    for needle in ("gh stack init", "gh stack add", "gh stack submit", "gh stack merge"):
        assert needle in text


def test_coder_brief_with_a_pr_starts_from_its_review_comments():
    text = user_prompt(
        "coder", state(publish=True, pr_url="https://github.com/o/r/pull/7", pr_number=7)
    )
    assert "gh pr view 7 --comments" in text and "pulls/7/comments" in text
    assert "CodeRabbit" in text


def test_reviewer_brief_weighs_existing_review_comments():
    text = user_prompt("reviewer", state(pr_url="https://github.com/o/r/pull/7", pr_number=7))
    assert "pulls/7/comments" in text and "CodeRabbit" in text


def test_pm_slug_instruction_asks_for_a_type_prefix_and_no_tool_name():
    text = system_prompt("pm")
    assert "refactor/" in text and "claude-graph/" not in text


@pytest.mark.parametrize("role", ROLE_NAMES)
def test_pr_text_holds_only_facts_about_the_change(role):
    text = system_prompt(role)
    assert "only facts about this change" in text and "commit trailers" in text


def test_reviewer_brief_names_the_slack_channel_only_with_a_pr_and_a_channel():
    with_pr = state(pr_url="https://github.com/o/r/pull/7", pr_number=7, pr_title="feat: x")
    text = user_prompt("reviewer", with_pr, slack_channel="pull-request-review")
    assert "`#pull-request-review`" in text and "<https://github.com/o/r/pull/7|feat: x>" in text
    assert "Only after an `approve` verdict" in text
    assert "Slack" not in user_prompt("reviewer", with_pr)
    assert "Slack" not in user_prompt("reviewer", state(), slack_channel="pull-request-review")


def test_coder_and_reviewer_personas_share_the_risk_scale():
    coder, reviewer = system_prompt("coder"), system_prompt("reviewer")
    assert "## Risk" in coder and '"risk": "<low|medium|high>"' in coder
    assert "`risk:<level>`" in coder and "`risk:<level>`" in reviewer
    assert "only to correct the label" in reviewer


@pytest.mark.parametrize(
    ("role", "agent"),
    [
        ("pm", "pm"),
        ("architect", "architect"),
        ("coder", "dev"),
        ("qa", "qa"),
        ("reviewer", "reviewer"),
    ],
)
def test_every_role_signs_what_it_posts_on_github_as_login_dash_agent(role, agent):
    from claude_graph.review import SIGN

    assert f"— <login>-{agent} {SIGN}" in system_prompt(role)


def test_pm_prompt_marks_fixed_criteria():
    text = user_prompt("pm", state(fixed_criteria=["A one", "B two"]))
    assert "## Acceptance criteria fixed by the project plan\n1. A one\n2. B two" in text
    assert "never drop" in text


def test_coder_prompt_lists_depends_on():
    url = "https://github.com/o/infra/pull/3"
    text = user_prompt("coder", state(depends_on_prs=[url]))
    assert url in text.split("## Depends on (other repos, not merged yet)")[1]
    assert "do not copy their code" in text


@pytest.mark.parametrize("role", PROJECT_ROLES)
def test_system_prompt_for_project_roles_is_the_persona_only(role):
    text = system_prompt(role)
    assert text == (ROLES_DIR / f"{role}.md").read_text(encoding="utf-8")
    assert "## Report" in text and "read-only" in text
    assert "Shared rules" not in text and "## Standards" not in text


def test_user_prompt_stays_graph_only():
    for role in PROJECT_ROLES:
        with pytest.raises(KeyError):
            user_prompt(role, state())


def test_project_roles_have_model_defaults():
    from claude_graph.config import Settings

    assert [Settings().model(r) for r in PROJECT_ROLES] == ["opus"] * len(PROJECT_ROLES)


def test_the_followups_role_is_a_project_role_and_builders_learn_where_follow_ups_go():
    assert "followups" in PROJECT_ROLES
    assert "decisions" in system_prompt("followups")
    for role in ("coder", "qa", "reviewer"):
        assert "follow_ups" in system_prompt(role)
