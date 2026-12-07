"""Run helpers shared by `claude-graph run` and the project driver."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langgraph.graph import START

from claude_graph.review import REPLY_RULES
from claude_graph.state import MAX_TASK_ID, TaskState


class RunError(Exception):
    pass


_STOP_WORDS = frozenset(
    "a an the and or of to for in on at by with is are be can which that this it me my i we "
    "you please into from as".split()
)


def make_slug(text: str) -> str:
    """A task id from the request: ASCII, lowercase, up to five non-filler words that fit
    MAX_TASK_ID; a URL counts as its last path segment (a ticket key, a PR number)."""
    text = re.sub(r"https?://\S+", lambda m: m.group(0).rstrip("/").rsplit("/", 1)[-1], text)
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    words = [w for w in re.split(r"[^a-z0-9]+", ascii_text.lower()) if w and w not in _STOP_WORDS]
    if not words:
        return "task"
    slug = words[0][:MAX_TASK_ID]
    for word in words[1:5]:
        if len(slug) + 1 + len(word) > MAX_TASK_ID:
            break
        slug += f"-{word}"
    return slug


def free_id(base: str, taken: Callable[[str], bool]) -> str:
    """`base`, or `base-2`, `base-3`, … for a request that ran before."""
    candidate, n = base, 2
    while taken(candidate):
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def branch_exists(repo: Path, name: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "-q", f"refs/heads/{name}"],
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def thread_config(task_id: str) -> dict:
    return {"configurable": {"thread_id": task_id}}


def last_node(values: TaskState) -> str:
    """Node whose edge leads to what runs next: the last finished step's role, or START."""
    steps = values.get("steps", [])
    return steps[-1]["role"] if steps else START


def reopen(
    graph: Any,
    config: dict,
    values: TaskState,
    new_cap: int | None,
    extra: dict[str, Any] | None = None,
    review: bool = False,
) -> None:
    """Put a finished task back on the graph: failed replays from the node before the failed
    one; exhausted takes a higher cap and re-routes from the exhausting node; done sends the
    coder back to the pull request's review comments, or with `review` asks the review bots
    again, no box spent unless they find something."""
    steps = values.get("steps", [])
    update: dict[str, Any] = {"status": "running", **(extra or {})}
    if values["status"] == "done" and review:
        update.update(force_review=True, review_verdict="approve")
        if new_cap:
            update["max_iterations"] = new_cap
        as_node = "reviewer"
    elif values["status"] == "done":
        cap = values["max_iterations"]
        if values.get("iteration", 0) >= cap and (not new_cap or new_cap <= cap):
            raise RunError(f"task used its {cap} coder runs; resume with --max-iterations > {cap}")
        if new_cap:
            update["max_iterations"] = new_cap
        update["review_verdict"] = "changes"
        update["review_notes"] = (
            "Resumed after completion: read every review comment on the pull request "
            f"(CodeRabbit and human).\n\n{REPLY_RULES}"
        )
        as_node = "reviewer"
    elif values["status"] == "exhausted":
        cap = values["max_iterations"]
        if not new_cap or new_cap <= cap:
            raise RunError(
                f"task exhausted its {cap} coder runs; resume with --max-iterations > {cap}"
            )
        update["max_iterations"] = new_cap
        as_node = last_node(values)
    else:
        as_node = steps[-2]["role"] if len(steps) >= 2 else START
        if new_cap:
            update["max_iterations"] = new_cap
    graph.update_state(config, update, as_node=as_node)


def drive(
    graph: Any,
    state: TaskState | None,
    config: dict,
    root: Path,
    on_values: Callable[[TaskState], None] | None = None,
) -> TaskState:
    """Run the graph, writing the task snapshot after every node so the UI can follow."""
    final: TaskState = state or {}
    task_id = (state or graph.get_state(config).values)["task_id"]
    pid_file = root / "tasks" / f"{task_id}.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), encoding="utf-8")  # the dashboard's liveness check
    # an interrupt outside the box wait is safe: snapshots atomic, checkpoints transactional
    previous = interrupt_on_signals()
    try:
        # first snapshot: the task shows as running at once
        first = state or graph.get_state(config).values
        write_snapshot(root, first)
        if on_values:
            on_values(first)
        for values in graph.stream(state, config, stream_mode="values"):
            final = values
            write_snapshot(root, values)
            if on_values:
                on_values(values)
    finally:
        release_pid(pid_file)
        restore_signals(previous)
    return final


def release_pid(pid_file: Path) -> None:
    """Drop the pid file only if it is still ours; a run that died on a name collision must
    not erase the orchestrator that owns the task."""
    try:
        if pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
            pid_file.unlink()
    except OSError:
        pass


def interrupt_on_signals() -> dict[int, Any]:
    """SIGTERM and SIGHUP take the Ctrl-C path, so the box is stopped and its record closed.
    A SIGHUP already ignored (nohup) stays ignored. Returns what `restore_signals` needs.
    """
    if threading.current_thread() is not threading.main_thread():
        return {}

    def interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    previous = {}
    for signum in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(signum) is signal.SIG_IGN:
            continue
        previous[signum] = signal.signal(signum, interrupt)
    return previous


def restore_signals(previous: dict[int, Any]) -> None:
    for signum, handler in previous.items():
        if handler is not None:  # None: installed outside Python; nothing to put back
            signal.signal(signum, handler)


def write_snapshot(root: Path, state: TaskState) -> None:
    tasks = root / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    body = {**state, "updated_at": datetime.now(UTC).isoformat(timespec="seconds")}
    tmp = tasks / f".{state['task_id']}.json.tmp"
    tmp.write_text(json.dumps(body, indent=2, default=str), encoding="utf-8")
    tmp.replace(tasks / f"{state['task_id']}.json")  # atomic: the UI never reads a half file


def is_orchestrator(pid: int) -> bool:
    """A pid file outlives a SIGKILLed orchestrator and pids get reused: only a process whose
    command line names this package counts. Unanswerable (no /proc, no ps) → trusted.
    """
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:  # Linux
            argv = f.read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        try:  # macOS
            argv = subprocess.run(
                ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5
            ).stdout
        except (OSError, subprocess.TimeoutExpired):
            return True
    return "claude_graph" in argv or "claude-graph" in argv


def live_pid(path: Path) -> int | None:
    """The pid in `path` if that process is alive and is one of ours, else None."""
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    return pid if is_orchestrator(pid) else None
