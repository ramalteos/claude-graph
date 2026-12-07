import json
import subprocess
import sys

from langgraph.checkpoint.memory import InMemorySaver

from claude_graph.graph import Settings, build_graph
from claude_graph.running import drive, live_pid, thread_config
from claude_graph.state import initial_state
from fake_runner import APPROVE, CODED, PLAN, QA_PASS, SPEC, FakeRunner


def test_drive_reports_every_node_to_on_values(tmp_path):
    runner = FakeRunner(
        {
            "pm": [SPEC],
            "architect": [PLAN],
            "coder": [CODED],
            "qa": [QA_PASS],
            "reviewer": [APPROVE],
        }
    )
    graph = build_graph(runner, Settings(), checkpointer=InMemorySaver())
    seen = []
    final = drive(
        graph,
        initial_state(task_id="t1", request="R", repo="/r"),
        thread_config("t1"),
        tmp_path,
        on_values=seen.append,
    )
    assert [v["steps"][-1]["role"] for v in seen if v.get("steps")] == [
        "pm",
        "architect",
        "coder",
        "qa",
        "reviewer",
    ]
    assert final["status"] == "done" and seen[-1]["status"] == "done"
    assert json.loads((tmp_path / "tasks" / "t1.json").read_text())["status"] == "done"
    assert not (tmp_path / "tasks" / "t1.pid").exists()


def test_live_pid_ignores_missing_dead_and_foreign_pids(tmp_path):
    pid_file = tmp_path / "x.pid"
    assert live_pid(pid_file) is None
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    pid_file.write_text(str(dead.pid))
    assert live_pid(pid_file) is None
    foreign = subprocess.Popen(["sleep", "30"])
    try:
        pid_file.write_text(str(foreign.pid))
        assert live_pid(pid_file) is None
    finally:
        foreign.kill()
        foreign.wait()
    ours = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "claude_graph"])
    try:
        pid_file.write_text(str(ours.pid))
        assert live_pid(pid_file) == ours.pid
    finally:
        ours.kill()
        ours.wait()
