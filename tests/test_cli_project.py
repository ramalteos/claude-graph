import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from fake_github import FakeGitHub
from test_project_driver import entry, folded, happy, make_repo, planned, task

from claude_graph import cli
from claude_graph.boxes import supports_base as real_supports_base
from claude_graph.github import PublishError
from claude_graph.project.record import load_record
from fake_runner import FakeRunner

FAKE_BOX = Path(__file__).parent / "fake_claude_box.sh"
STATE_DIR = "state"


@dataclass
class W:
    root: Path
    state: Path
    planner: FakeRunner
    runner: FakeRunner
    github: FakeGitHub

    def do(self, *args: str) -> int:
        return cli.main(["do", "--runner", str(FAKE_BOX), "--bot-timeout", "0", *args])

    def load(self, slug: str = "health"):
        return load_record(self.state, slug)


@pytest.fixture
def w(tmp_path, monkeypatch):
    root = tmp_path / "root"
    make_repo(root / "api")
    make_repo(root / "infra")
    home = tmp_path / "home"
    (home / ".config/claude-graph").mkdir(parents=True)
    (home / ".config/claude-graph/config.toml").write_text("[review]\nbots = []\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_GRAPH_STATE", str(tmp_path / STATE_DIR))
    monkeypatch.setenv("CLAUDE_GRAPH_ROOT", str(root))
    monkeypatch.setenv("CLAUDE_BOX_ROOT", str(root))
    monkeypatch.setenv("CLAUDE_GRAPH_PANEL", str(tmp_path / "panel"))
    world = W(root, tmp_path / STATE_DIR, FakeRunner({}), FakeRunner({}), FakeGitHub())

    def factory(**kw):
        return world.planner if kw["log_dir"].parts[-2:] == ("projects", "logs") else world.runner

    monkeypatch.setattr(cli, "ClaudeBoxRunner", factory)
    monkeypatch.setattr(cli, "GhGitHub", lambda: world.github)
    monkeypatch.setattr(cli, "supports_base", lambda *a: True)
    return world


def plan(w, *tasks, slug="health"):
    w.planner.scripts.setdefault("planner", []).append(planned(*tasks, slug=slug))


def test_do_plans_builds_and_exits_zero(w, capsys):
    plan(w, task("t1"))
    w.runner.scripts.update(happy("one"))
    assert w.do("add a health route") == 0
    out = capsys.readouterr()
    assert "project health" in out.out and "t1 in-review" in out.out
    assert "panel" in out.out
    assert w.load().task("t1").status == "in-review"
    assert w.planner.roles() == ["planner"]


def test_do_refuses_a_panel_inside_the_box_root(w, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_GRAPH_PANEL", str(w.root / "panel"))
    plan(w, task("t1"))
    assert w.do("add a health route") == 2
    assert str(w.root) in capsys.readouterr().err
    assert w.planner.calls == []


def test_do_refuses_a_runner_without_base(w, monkeypatch, tmp_path, capsys):
    old = tmp_path / "old-box"
    old.write_text("#!/bin/sh\necho \"unknown flag for 'headless': --base\"\n")
    old.chmod(0o755)
    monkeypatch.setattr(cli, "supports_base", real_supports_base)
    assert cli.main(["do", "--runner", str(old), "add a health route"]) == 2
    assert "headless --base" in capsys.readouterr().err
    assert w.planner.calls == []


def test_do_resume_reuses_saved_options(w):
    plan(w, task("t1"))
    assert w.do("--gated", "add a health route") == 3
    assert w.load().gated is True
    assert w.do("--resume") == 3
    assert w.planner.roles() == ["planner"] and w.runner.calls == []


def test_do_resume_no_gated_turns_a_gated_project_straight(w):
    plan(w, task("t1"))
    w.runner.scripts.update(happy("one"))
    assert w.do("--gated", "add a health route") == 3
    assert w.do("--resume", "--no-gated") == 0
    assert w.load().gated is False


def test_do_resume_picks_the_only_active_project(w):
    plan(w, task("t1"))
    w.runner.scripts.update(happy("one"))
    assert w.do("--gated", "add a health route") == 3
    cli.main(["promote", "health/t1"])
    assert w.do("--resume") == 0
    assert w.load().task("t1").status == "in-review"


def test_do_resume_needs_project_when_several(w, capsys):
    plan(w, task("t1"), slug="health")
    plan(w, task("t1"), slug="health")
    assert w.do("--gated", "one") == 3
    assert w.do("--gated", "two") == 3
    capsys.readouterr()
    assert w.do("--resume") == 2
    err = capsys.readouterr().err
    assert "health" in err and "health-2" in err


def test_answer_prompts_each_question(w, monkeypatch, capsys):
    plan(w, task("t1", q=["Q1: which queue?"]))
    assert w.do("add a health route") == 2
    capsys.readouterr()
    monkeypatch.setattr("builtins.input", _inputs(["dlq-main"]))
    assert cli.main(["answer"]) == 0
    out = capsys.readouterr().out
    assert "t1 Task t1: Q1: which queue?" in out
    assert "claude-graph do --resume --project health" in out
    assert w.load().task("t1").open_questions == ["Q1: which queue? --- dlq-main"]


def test_answer_with_nothing_to_answer(w, capsys):
    plan(w, task("t1"))
    assert w.do("--gated", "add a health route") == 3
    capsys.readouterr()
    assert cli.main(["answer"]) == 0
    assert "nothing to answer" in capsys.readouterr().out


def test_promote_then_resume_builds(w, capsys):
    plan(w, task("t1"))
    w.runner.scripts.update(happy("one"))
    assert w.do("--gated", "add a health route") == 3
    capsys.readouterr()
    assert cli.main(["promote", "health/t1"]) == 0
    assert "claude-graph do --resume --project health" in capsys.readouterr().out
    assert w.do("--resume", "--project", "health") == 0
    assert w.load().task("t1").status == "in-review"


def test_promote_error_is_a_usage_error(w, capsys):
    plan(w, task("t1"))
    w.runner.scripts.update(happy("one"))
    assert w.do("add a health route") == 0
    assert cli.main(["promote", "health/t1"]) == 2
    assert "not gated" in capsys.readouterr().err


def test_status_of_a_project_marks_merged_prs_done(w, capsys):
    plan(w, task("t1"))
    w.runner.scripts.update(happy("one"))
    assert w.do("add a health route") == 0
    number = w.load().task("t1").pr_number
    w.github.states[number] = "MERGED"
    capsys.readouterr()
    assert cli.main(["status", "health"]) == 0
    assert "t1 done" in capsys.readouterr().out
    assert w.load().status == "done"


def test_status_of_a_task_is_unchanged_and_unknown_ids_error(w, capsys):
    assert cli.main(["status", "nothing-here"]) == 2
    assert "no finished task nothing-here" in capsys.readouterr().err


def test_do_offers_to_answer_in_a_terminal(w, monkeypatch, capsys):
    plan(w, task("t1", q=["Q1: which queue?"]))
    w.planner.scripts["fold"] = [folded(entry("t1", context="send to dlq-main"))]
    w.runner.scripts.update(happy("one"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _inputs(["", "dlq-main"]))
    assert w.do("add a health route") == 0
    assert "Answer the open questions now? [Y/n]" in capsys.readouterr().out
    t1 = w.load().task("t1")
    assert t1.status == "in-review" and "dlq-main" in t1.context


def test_interactive_answer_skips_an_empty_line_and_retries_a_refused_one(w, capsys):
    plan(w, task("t1", q=["Q1: which queue?"]))
    assert w.do("add a health route") == 2
    assert cli._answer_interactively(w.state, "health", ask=_inputs([""])) == 0
    assert cli._answer_interactively(w.state, "health", ask=_inputs(["a --- b", "ok"])) == 1
    assert "must not contain" in capsys.readouterr().out
    assert w.load().task("t1").open_questions == ["Q1: which queue? --- ok"]


def test_a_publish_error_at_task_start_is_one_line_and_exit_one(w, capsys):
    class NoFetch(FakeGitHub):
        def fetch(self, repo):
            raise PublishError("no network")

    w.github = NoFetch()
    plan(w, task("t1"))
    assert w.do("add a health route") == 1
    err = capsys.readouterr().err
    assert "no network" in err and "claude-graph do --resume --project health" in err
    assert w.load().task("t1").status == "ready"


def test_do_needs_words_or_resume(w, capsys):
    assert w.do() == 2
    assert "request" in capsys.readouterr().err


def _inputs(lines):
    it = iter(lines)
    return lambda *a: next(it)
