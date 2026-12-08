import os
import stat
from pathlib import Path

from claude_graph.config import find_claude_box, load_settings


def executable(path: Path) -> Path:
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_GRAPH_RUNNER", str(tmp_path / "mine"))
    assert find_claude_box() == tmp_path / "mine"


def test_abox_beats_claude_box_on_path(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_GRAPH_RUNNER", raising=False)
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    plain = executable(first / "claude-box")
    apple = executable(second / "abox")
    monkeypatch.setenv("PATH", os.pathsep.join([str(first), str(second)]))
    assert find_claude_box() == apple
    apple.unlink()
    assert find_claude_box() == plain


def test_every_role_defaults_to_opus():
    from claude_graph.config import Settings
    from claude_graph.roles import ROLE_NAMES

    assert {Settings().model(r) for r in ROLE_NAMES} == {"opus"}


def test_slack_channel_comes_from_the_repo_toml(tmp_path):
    from claude_graph.config import load_settings

    (tmp_path / "claude-graph.toml").write_text('[slack]\nchannel = "#pull-request-review"\n')
    assert load_settings(tmp_path).slack_channel == "pull-request-review"
    assert load_settings(tmp_path / "nowhere").slack_channel == ""


def test_review_bots_and_asks_come_from_the_repo_toml(tmp_path):
    from claude_graph.config import Settings, load_settings

    (tmp_path / "claude-graph.toml").write_text(
        '[review]\nbots = ["alteos-dave-ai", "bad login!", 7, "other-bot"]\nasks = 5\n'
    )
    s = load_settings(tmp_path)
    assert s.review_bots == ("alteos-dave-ai", "other-bot"), "only logins reach a PR comment"
    assert s.review_asks == 5
    (tmp_path / "claude-graph.toml").write_text("[review]\nbots = []\nasks = 99\n")
    s = load_settings(tmp_path)
    assert s.review_bots == () and s.review_asks == Settings.review_asks
    assert load_settings(tmp_path / "nowhere").review_bots == ("alteos-dave-ai",)


def test_project_start_setting(tmp_path):
    (tmp_path / "claude-graph.toml").write_text('[project]\nstart = "gated"\n')
    assert load_settings(tmp_path).project_start == "gated"
    (tmp_path / "claude-graph.toml").write_text('[project]\nstart = "whenever"\n')
    assert load_settings(tmp_path).project_start == "straight"
    (tmp_path / "claude-graph.toml").write_text("")
    assert load_settings(tmp_path).project_start == "straight"


def test_follow_ups_per_run_setting(tmp_path):
    from claude_graph.config import load_settings

    assert load_settings(tmp_path).follow_ups_per_run == 2
    (tmp_path / "claude-graph.toml").write_text("[project]\nfollow_ups_per_run = 0\n")
    assert load_settings(tmp_path).follow_ups_per_run == 0
    (tmp_path / "claude-graph.toml").write_text('[project]\nfollow_ups_per_run = "lots"\n')
    assert load_settings(tmp_path).follow_ups_per_run == 2
