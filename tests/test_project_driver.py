import copy
import fcntl
import os
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fake_github import FakeGitHub
from langgraph.checkpoint.memory import InMemorySaver

from claude_graph import okf
from claude_graph.config import Settings
from claude_graph.github import PublishError
from claude_graph.project.driver import (
    EXIT_ANSWERS,
    EXIT_BLOCKED,
    EXIT_DONE,
    EXIT_GATED,
    Driver,
    DriverBusy,
    blocked_reason,
    graph_id,
    merge_sweep,
)
from claude_graph.project.panel import answer_question, promote_task, task_doc_path, update_project
from claude_graph.project.planner import PlanError
from claude_graph.project.record import (
    load_record,
    pid_path,
    project_lock,
    projects_dir,
    save_record,
)
from claude_graph.state import MAX_TASK_ID, TASK_ID
from fake_runner import APPROVE, CODED, PLAN, QA_PASS, FakeRunner, report, result

NO_BOTS = Settings(review_bots=())
QA_FAIL = result(report({"passed": False, "report": "QA-FAILED-X\nmore detail"}))
PM_FAIL = result("crashed", exit_code=1)


def make_repo(path: Path) -> None:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)


def task(id, repo="api", deps=(), q=()):
    return {
        "id": id,
        "title": f"Task {id}",
        "description": f"Do {id}",
        "target_repo": repo,
        "context": f"Context of {id}",
        "acceptance_criteria": [f"{id} works"],
        "depends_on": list(deps),
        "open_questions": list(q),
    }


def entry(id, repo="api", deps=(), q=(), **kw):
    """A fold report's new state of a task: as `task` planned it, plus `kw`."""
    return {**task(id, repo, deps, q), **kw}


def folded(*entries):
    return result(report({"tasks": list(entries)}))


def planned(*tasks, slug="health"):
    return result(
        report(
            {
                "project": {"slug": slug, "title": "Health", "description": "Add a health route"},
                "objective": {"goal": "a health route", "done_when": ["GET /health answers"]},
                "tasks": list(tasks),
            }
        )
    )


def happy(slug):
    """One full task, its pm naming the branch `feat/<slug>`."""
    spec = {"spec": f"SPEC-{slug}", "acceptance_criteria": ["AC"], "slug": f"feat/{slug}"}
    return {
        "pm": [result(report(spec))],
        "architect": [PLAN],
        "coder": [CODED],
        "qa": [QA_PASS],
        "reviewer": [APPROVE],
    }


def scripts(*per_task):
    merged: dict[str, list] = {}
    for script in per_task:
        for role, results in script.items():
            merged.setdefault(role, []).extend(results)
    return merged


@dataclass
class World:
    root: Path
    panel: Path
    state: Path
    limits: Path
    said: list[str] = field(default_factory=list)

    def driver(self, planner, runner, github=None):
        return Driver(
            state=self.state,
            planner_runner=planner,
            task_runner=runner,
            github=github or FakeGitHub(),
            checkpointer=InMemorySaver(),
            settings_for=lambda _: NO_BOTS,
            repos_root=self.root,
            bot_timeout_s=0,
            say=self.said.append,
            review_dir=self.limits,
            review_poll_s=0,
        )

    def make(
        self,
        *tasks,
        task_scripts=None,
        gated=False,
        max_iterations=None,
        slug="health",
        runner_cls=FakeRunner,
        github=None,
    ):
        runner = runner_cls(task_scripts or {})
        d = self.driver(FakeRunner({"planner": [planned(*tasks, slug=slug)]}), runner, github)
        rec = d.create("add a health route", self.panel, gated, max_iterations)
        return d, rec, runner, d.github

    def load(self, slug):
        return load_record(self.state, slug)


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "root"
    make_repo(root / "api")
    make_repo(root / "infra")
    monkeypatch.setenv("CLAUDE_BOX_ROOT", str(root))
    return World(
        root=root, panel=tmp_path / "panel", state=tmp_path / "state", limits=tmp_path / "limits"
    )


def lock_free(state, slug):
    """Whether nobody holds the project lock. A hook that answered while the driver held it
    would block forever (the lock is not reentrant), so hooks assert this first."""
    with (projects_dir(state) / f"{slug}.lock").open("w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fh, fcntl.LOCK_UN)
        return True


def in_thread(fn):
    """Start `fn` on a daemon thread; `joined` fails the test where a deadlock would hang it."""
    out: list = []

    def call():
        try:
            out.append((fn(), None))
        except Exception as e:
            out.append((None, e))

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    return thread, out


def joined(thread, out):
    thread.join(10)
    assert not thread.is_alive(), "deadlocked"
    [(value, error)] = out
    if error is not None:
        raise error
    return value


def bounded(d, monkeypatch, passes=20):
    """Fail, rather than hang, a run loop that never ends: every pass promotes once."""
    real, count = d._promote, []

    def counted(slug):
        count.append(slug)
        assert len(count) <= passes, "the run loop does not end"
        return real(slug)

    monkeypatch.setattr(d, "_promote", counted)


class InterruptAt(FakeRunner):
    """Ctrl-C when `stop_at`'s box would start, once."""

    stop_at = ""

    def run(self, **kw):
        if kw["role"] == self.stop_at:
            self.stop_at = ""
            raise KeyboardInterrupt
        return super().run(**kw)


class StopAtBots(FakeGitHub):
    """Ctrl-C as the host's bots step starts, once."""

    stop = True

    def mark_ready(self, repo, number):
        if self.stop:
            self.stop = False
            raise KeyboardInterrupt
        super().mark_ready(repo, number)


def test_create_writes_a_draft_project_under_a_free_slug(world):
    planner = FakeRunner({"planner": [planned(task("t1")), planned(task("t1"))]})
    d = world.driver(planner, FakeRunner({}))
    first = d.create("add a health route", world.panel, False, None)
    second = d.create("add a health route", world.panel, True, 4)
    assert (first.slug, second.slug) == ("health", "health-2")
    assert planner.calls[0]["task_id"].startswith("add-health-route-")
    again = world.load("health-2")
    assert (again.gated, again.max_iterations, again.request) == (True, 4, "add a health route")
    assert [t.status for t in again.tasks] == ["draft"]
    doc = str(task_doc_path(Path(second.panel), "health-2", "t1"))
    assert okf.get(doc, "x-workflow") == "draft"


def test_a_failed_plan_writes_nothing(world):
    bad = planned(task("t1", repo="nope"))
    d = world.driver(FakeRunner({"planner": [bad, bad]}), FakeRunner({}))
    with pytest.raises(PlanError):
        d.create("add a health route", world.panel, False, None)
    assert not projects_dir(world.state).exists()
    assert not world.panel.exists()


def test_straight_through_builds_in_dependency_order(world):
    d, rec, runner, _ = world.make(
        task("t1"),
        task("t2", deps=["t1"]),
        task("t3", "infra"),
        task_scripts=scripts(happy("one"), happy("two"), happy("three")),
    )
    code = d.run(rec.slug)
    assert code == EXIT_DONE
    assert [c["task_id"] for c in runner.calls if c["role"] == "pm"] == [
        f"{rec.slug}-t1",
        f"{rec.slug}-t2",
        f"{rec.slug}-t3",
    ]
    after = world.load(rec.slug)
    assert {t.status for t in after.tasks} == {"in-review"}
    t1 = after.task("t1")
    assert (t1.branch, t1.pr_number, t1.graph_status) == ("feat/one", 7, "done")
    assert t1.result == "PR https://github.com/o/r/pull/7, approved by the reviewer"
    assert not pid_path(world.state, rec.slug).exists()


def test_same_repo_dependency_stacks_on_its_branch(world):
    d, rec, runner, gh = world.make(
        task("t1"), task("t2", deps=["t1"]), task_scripts=scripts(happy("one"), happy("two"))
    )
    d.run(rec.slug)
    t2_calls = [c for c in runner.calls if c["task_id"].endswith("-t2")]
    assert {c["base"] for c in t2_calls} == {"feat/one"}
    assert gh.bases == ["main", "feat/one"]


def test_a_merged_ancestor_is_not_stacked_on(world):
    d, rec, runner, gh = world.make(
        task("t1"),
        task("t2", deps=["t1"]),
        task_scripts=scripts(happy("one"), happy("two")),
        gated=True,
    )
    promote_task(world.state, rec.slug, "t1")
    assert d.run(rec.slug) == EXIT_GATED
    gh.states = {7: "MERGED"}
    promote_task(world.state, rec.slug, "t2")
    assert d.run(rec.slug) == EXIT_DONE
    after = world.load(rec.slug)
    assert (after.task("t1").status, after.task("t2").status) == ("done", "in-review")
    t2_calls = [c for c in runner.calls if c["task_id"].endswith("-t2")]
    assert {c["base"] for c in t2_calls} == {"origin/main"}
    assert gh.fetched == [world.root / "api", world.root / "api"]
    assert gh.bases == ["main", "main"]


def test_a_first_task_starts_from_origin_default(world):
    d, rec, runner, gh = world.make(
        task("t1"), task("t2", deps=["t1"]), task_scripts=scripts(happy("one"), happy("two"))
    )
    d.run(rec.slug)
    t1_calls = [c for c in runner.calls if c["task_id"].endswith("-t1")]
    assert {c["base"] for c in t1_calls} == {"origin/main"} and gh.fetched == [world.root / "api"]


def test_cross_repo_dependency_links_the_pr(world):
    d, rec, runner, gh = world.make(
        task("t1"),
        task("t2", "infra", deps=["t1"]),
        task_scripts=scripts(happy("one"), happy("two")),
    )
    assert d.run(rec.slug) == EXIT_DONE
    assert "## Depends on\n\n- https://github.com/o/r/pull/7" in gh.bodies[-1]
    assert "## Depends on" not in gh.bodies[0]
    assert gh.fetched == [world.root / "api", world.root / "infra"]


def test_gated_waits_for_promotion(world):
    d, rec, runner, _ = world.make(task("t1"), task_scripts=happy("one"), gated=True)
    assert d.run(rec.slug) == EXIT_GATED
    assert not [c for c in runner.calls if c["role"] == "pm"]
    assert world.load(rec.slug).task("t1").status == "draft"
    promote_task(world.state, rec.slug, "t1")
    assert d.run(rec.slug) == EXIT_DONE
    assert world.load(rec.slug).task("t1").status == "in-review"


def test_an_open_question_holds_its_task_and_dependents_only(world, capsys):
    d, rec, runner, _ = world.make(
        task("t1", q=["Q1: which queue?"]),
        task("t2", deps=["t1"]),
        task("t3", "infra"),
        task_scripts=happy("three"),
    )
    assert d.run(rec.slug) == EXIT_ANSWERS
    assert {c["task_id"] for c in runner.calls} == {f"{rec.slug}-t3"}
    after = world.load(rec.slug)
    assert [after.task(i).status for i in ("t1", "t2", "t3")] == ["draft", "draft", "in-review"]
    out = capsys.readouterr().out
    assert "Q1: which queue?" in out and "t2 draft: waiting on t1" in out
    assert f"claude-graph answer --project {rec.slug}" in out
    assert "claude-graph ui --actions" in out


def test_a_blocked_dependency_holds_its_dependents_while_others_run(world, capsys):
    d, rec, runner, _ = world.make(
        task("t1"),
        task("t2", deps=["t1"]),
        task("t3", "infra"),
        task_scripts=scripts({"pm": [PM_FAIL]}, happy("three")),
    )
    assert d.run(rec.slug) == EXIT_BLOCKED
    after = world.load(rec.slug)
    t1 = after.task("t1")
    assert t1.status == "blocked" and t1.blocked_reason.startswith("pm box failed (exit 1)")
    assert t1.blocked_reason.endswith(f"see: claude-graph logs {rec.slug}-t1 pm")
    assert after.task("t2").status == "ready"
    assert after.task("t3").status == "in-review"
    out = capsys.readouterr().out
    assert "t2 ready: waiting on t1" in out and "t1 blocked: pm box failed (exit 1)" in out


def test_a_failed_task_is_retried_once_per_run(world):
    d, rec, runner, _ = world.make(task("t1"), task_scripts={"pm": [PM_FAIL]})
    assert d.run(rec.slug) == EXIT_BLOCKED
    assert runner.roles() == ["pm"]
    runner.scripts.update(happy("one"))
    assert d.run(rec.slug) == EXIT_DONE
    assert runner.roles() == ["pm", "pm", "architect", "coder", "qa", "reviewer"]
    t1 = world.load(rec.slug).task("t1")
    assert (t1.status, t1.blocked_reason) == ("in-review", "")


def test_an_exhausted_task_needs_max_iterations(world):
    d, rec, runner, _ = world.make(
        task("t1"), task_scripts={**happy("one"), "qa": [QA_FAIL]}, max_iterations=1
    )
    assert d.run(rec.slug) == EXIT_BLOCKED
    t1 = world.load(rec.slug).task("t1")
    assert (t1.status, t1.graph_status) == ("blocked", "exhausted")
    assert t1.blocked_reason.startswith("used its 1 coder runs; last qa: QA-FAILED-X")
    assert "--max-iterations > 1" in t1.blocked_reason
    calls = len(runner.calls)
    assert d.run(rec.slug) == EXIT_BLOCKED
    assert len(runner.calls) == calls
    assert world.load(rec.slug).task("t1").blocked_reason == t1.blocked_reason  # not picked
    runner.scripts.update(coder=[CODED], qa=[QA_PASS], reviewer=[APPROVE])
    assert d.run(rec.slug, max_iterations=2) == EXIT_DONE
    assert runner.roles()[calls:] == ["coder", "qa", "reviewer"]
    after = world.load(rec.slug)
    assert after.task("t1").status == "in-review" and after.max_iterations == 2


def test_merged_pr_marks_done_and_the_project_done(world):
    d, rec, _, gh = world.make(task("t1"), task_scripts=happy("one"))
    d.run(rec.slug)
    gh.states = {7: "MERGED"}
    d.check_merged(rec.slug)
    after = world.load(rec.slug)
    assert after.task("t1").status == "done" and after.status == "done"
    project_doc = Path(rec.panel) / "projects" / rec.slug / "project.md"
    assert okf.get(str(project_doc), "x-workflow") == "done"


def test_a_pr_closed_without_merging_blocks_its_task_until_reopened(world, monkeypatch, capsys):
    d, rec, runner, gh = world.make(task("t1"), task_scripts=happy("one"))
    d.run(rec.slug)
    gh.states = {7: "CLOSED"}
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_BLOCKED
    after = world.load(rec.slug)
    t1 = after.task("t1")
    assert (t1.status, after.status) == ("blocked", "active")
    assert t1.blocked_reason == "PR closed without merging; reopen it or cancel the task"
    assert "t1 blocked: PR closed without merging; reopen it or cancel the task" in (
        capsys.readouterr().out
    )
    assert len(runner.calls) == 5  # never rebuilt
    gh.states = {}  # reopened
    assert d.run(rec.slug) == EXIT_DONE
    t1 = world.load(rec.slug).task("t1")
    assert (t1.status, t1.blocked_reason, len(runner.calls)) == ("in-review", "", 5)


def test_a_second_driver_is_refused(world):
    d, rec, runner, _ = world.make(task("t1"), task_scripts=happy("one"))
    pid_file = pid_path(world.state, rec.slug)
    alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "claude_graph"])
    try:
        pid_file.write_text(str(alive.pid))
        with pytest.raises(DriverBusy, match=str(alive.pid)):
            d.run(rec.slug)
        assert pid_file.read_text() == str(alive.pid)
    finally:
        alive.kill()
        alive.wait()
    assert runner.calls == []
    assert d.run(rec.slug) == EXIT_DONE  # a dead driver's pid file is taken over
    assert not pid_file.exists()


def test_a_task_another_orchestrator_is_running_is_skipped(world, monkeypatch):
    d, rec, runner, _ = world.make(task("t1"), task_scripts={"pm": [PM_FAIL]})
    assert d.run(rec.slug) == EXIT_BLOCKED
    gid = world.load(rec.slug).task("t1").graph_task
    runner.scripts.update(happy("one"))
    pid_file = world.state / "tasks" / f"{gid}.pid"
    bounded(d, monkeypatch)
    # a dashboard `run --resume` driving the same graph
    alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "claude_graph"])
    try:
        pid_file.write_text(str(alive.pid))
        assert d.run(rec.slug) == EXIT_BLOCKED
        assert pid_file.read_text() == str(alive.pid)
    finally:
        alive.kill()
        alive.wait()
    assert runner.roles() == ["pm"]
    assert any(f"t1 {gid}" in line and f"pid {alive.pid}" in line for line in world.said)
    assert d.run(rec.slug) == EXIT_DONE  # the other orchestrator is gone
    assert runner.roles()[1:] == ["pm", "architect", "coder", "qa", "reviewer"]
    assert not pid_file.exists()


def test_the_driver_holds_the_task_pid_file_so_run_resume_is_refused(world, monkeypatch):
    from claude_graph import running
    from claude_graph.ui.data import Store

    monkeypatch.setattr(running, "is_orchestrator", lambda pid: True)
    holders: list = []

    class Watch(FakeGitHub):
        def fetch(self, repo):  # before the task's first box: `git fetch` can take a while
            holders.append(Store(world.state, None, "fake").pid(f"{rec.slug}-t1"))
            super().fetch(repo)

    class WatchBoxes(FakeRunner):
        def run(self, **kw):
            holders.append(Store(world.state, None, "fake").pid(kw["task_id"]))
            return super().run(**kw)

    d, rec, runner, _ = world.make(
        task("t1"), task_scripts=happy("one"), runner_cls=WatchBoxes, github=Watch()
    )
    assert d.run(rec.slug) == EXIT_DONE
    # `claude-graph run --resume` refuses while Store.pid names a live orchestrator
    assert holders == [os.getpid()] * 6
    assert not (world.state / "tasks" / f"{rec.slug}-t1.pid").exists()


def test_resume_continues_an_interrupted_task(world):
    d, rec, runner, _ = world.make(task("t1"), task_scripts=happy("one"), runner_cls=InterruptAt)
    runner.stop_at = "qa"
    with pytest.raises(KeyboardInterrupt):
        d.run(rec.slug)
    assert world.load(rec.slug).task("t1").status == "in-progress"
    assert not pid_path(world.state, rec.slug).exists()
    done = len(runner.calls)
    assert d.run(rec.slug) == EXIT_DONE
    assert runner.roles()[done:] == ["qa", "reviewer"]
    assert world.load(rec.slug).task("t1").status == "in-review"


def test_an_interrupt_at_the_bots_step_keeps_the_task_in_progress(world):
    d, rec, runner, _ = world.make(
        task("t1"),
        task("t2", deps=["t1"]),
        task_scripts=scripts(happy("one"), happy("two")),
        github=StopAtBots(),
    )
    with pytest.raises(KeyboardInterrupt):
        d.run(rec.slug)
    mid = world.load(rec.slug)
    t1, t2 = mid.task("t1"), mid.task("t2")
    assert (t1.status, t1.graph_status) == ("in-progress", "done")
    assert (t2.status, t2.graph_task) == ("ready", "")
    assert not [c for c in runner.calls if c["task_id"].endswith("-t2")]
    done = len(runner.calls)
    assert d.run(rec.slug) == EXIT_DONE
    assert world.load(rec.slug).task("t1").status == "in-review"
    assert {c["task_id"] for c in runner.calls[done:]} == {f"{rec.slug}-t2"}


def test_graph_ids_fit_max_task_id_even_with_a_suffix(world):
    slug = "x" * 26 + "-" + "y" * 13
    assert len(slug) == 40
    first = graph_id(slug, "t1", lambda _: False)
    subprocess.run(["git", "-C", str(world.root / "api"), "branch", first], check=True)
    d, rec, runner, _ = world.make(task("t1"), task_scripts=happy("one"), slug=slug)
    assert rec.slug == slug
    d.run(rec.slug)
    gid = world.load(rec.slug).task("t1").graph_task
    assert len(gid) <= MAX_TASK_ID and gid.endswith("-t1-2") and TASK_ID.match(gid)
    assert {c["task_id"] for c in runner.calls} == {gid}


def test_panel_mirrors_status_after_each_node(world):
    class Peek(FakeRunner):
        doc = ""
        seen: list = []

        def run(self, **kw):
            if kw["role"] == "coder":
                self.seen.append((okf.get(self.doc, "x-workflow"), okf.get(self.doc, "graph_task")))
            return super().run(**kw)

    d, rec, runner, _ = world.make(task("t1"), task_scripts=happy("one"), runner_cls=Peek)
    runner.doc, runner.seen = str(task_doc_path(Path(rec.panel), rec.slug, "t1")), []
    d.run(rec.slug)
    assert runner.seen == [("in-progress", f"{rec.slug}-t1")]


def test_blocked_reason_is_one_short_line():
    steps = [{"role": "coder", "exit_code": 0}]
    publish = {"task_id": "x-t1", "status": "failed", "steps": steps, "ci_status": "error"}
    publish["ci_summary"] = "push rejected: no remote\nhint: add one"
    assert blocked_reason(publish) == "publish failed: push rejected: no remote"
    long = {"task_id": "x-t1", "status": "exhausted", "steps": steps, "max_iterations": 3}
    long["review_notes"] = "n" * 500
    reason = blocked_reason(long)
    assert len(reason) <= 200 and "\n" not in reason
    assert reason.startswith("used its 3 coder runs; last coder: nnn")
    assert reason.endswith("resume with --max-iterations > 3")


# --- answers mid-run, the fold, and the finish -------------------------------------------


class AnsweringRunner(FakeRunner):
    """Saves `answer` (answer_question's arguments) from the "UI" while t1's coder box runs."""

    answer: tuple = ()

    def run(self, **kw):
        if kw["role"] == "coder" and kw["task_id"].endswith("-t1"):
            state, slug = self.answer[:2]
            assert lock_free(state, slug)
            answer_question(*self.answer)
        return super().run(**kw)


def test_an_answer_saved_mid_run_is_folded_at_the_next_task_boundary(world, monkeypatch):
    d, rec, runner, _ = world.make(
        task("t1"),
        task("t2", "infra", q=["Q1: which queue?"]),
        task_scripts=scripts(happy("one"), happy("two")),
        runner_cls=AnsweringRunner,
    )
    slug = rec.slug
    runner.answer = (world.state, slug, "t2", 1, "Q1: which queue?", "dlq-main")
    d.planner_runner = planner_runner = FakeRunner({"fold": [folded(entry("t2", "infra"))]})
    bounded(d, monkeypatch)
    code = d.run(slug)
    after = world.load(slug)
    assert code == EXIT_DONE and after.task("t2").status == "in-review"
    assert "answered: Q1: which queue? --- dlq-main" in after.task("t2").notes  # survived t1
    assert after.task("t2").open_questions == [] and after.fold_runs == 1
    assert [c["role"] for c in planner_runner.calls] == ["fold"]
    assert not pid_path(world.state, slug).exists()


def test_a_fold_failure_stops_the_run_and_keeps_the_answers(world, monkeypatch):
    d, rec, runner, _ = world.make(
        task("t1"),
        task("t2", "infra", q=["Q1: which queue?"]),
        task_scripts=scripts(happy("one"), happy("two")),
        runner_cls=AnsweringRunner,
    )
    slug = rec.slug
    runner.answer = (world.state, slug, "t2", 1, "Q1: which queue?", "dlq-main")
    bad = folded(entry("t2", "nope"))
    d.planner_runner = FakeRunner({"fold": [bad, bad]})
    bounded(d, monkeypatch)
    assert d.run(slug) == EXIT_BLOCKED
    t2 = world.load(slug).task("t2")
    assert t2.status == "draft" and t2.open_questions[0].endswith("--- dlq-main")
    assert not [c for c in runner.calls if c["task_id"].endswith("-t2")]
    assert world.said[-1].startswith("fold failed: ") and "unknown repo 'nope'" in world.said[-1]
    assert world.said[-1].endswith(
        f"; the answers are kept — claude-graph do --resume --project {slug} folds again"
    )
    assert not pid_path(world.state, slug).exists()


def test_an_answer_reaching_a_built_task_only_adds_a_note(world, monkeypatch):
    d, rec, _, _ = world.make(
        task("t1"),
        task("t3", "infra", q=["Q1: log every probe?"]),
        task_scripts=scripts(happy("one"), happy("three")),
    )
    assert d.run(rec.slug) == EXIT_ANSWERS
    built = world.load(rec.slug).task("t1")
    answer_question(world.state, rec.slug, "t3", 1, "Q1: log every probe?", "yes")
    report_ = folded(entry("t1", context="log every probe"), entry("t3", "infra"))
    d.planner_runner = FakeRunner({"fold": [report_]})
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_DONE
    t1 = world.load(rec.slug).task("t1")
    assert (t1.status, t1.context, t1.pr_url) == ("in-review", built.context, built.pr_url)
    assert [n for n in t1.notes if n.startswith("after build:")] == [
        "after build: the plan changed: context"
    ]
    assert "an answer changed t1 after it was built — check its PR" in world.said


def test_finish_keeps_going_when_an_answer_arrived(world):
    d, rec, _, _ = world.make(task("t1", q=["Q1: which queue?"]))
    pid_file = pid_path(world.state, rec.slug)
    pid_file.write_text(str(os.getpid()))
    with project_lock(world.state, rec.slug):  # the UI saving an answer as the driver finishes
        finisher, out = in_thread(lambda: d.finish_or_continue(rec.slug, set()))
        finisher.join(0.2)
        assert finisher.is_alive()  # it decides only under the lock
        answered = world.load(rec.slug)
        answered.task("t1").open_questions = ["Q1: which queue? --- dlq-main"]
        save_record(world.state, answered)
    assert joined(finisher, out) is False and pid_file.exists()
    d.planner_runner = FakeRunner({"fold": [folded(entry("t1"))]})
    assert d.fold_if_answered(rec.slug) is True
    assert world.load(rec.slug).task("t1").open_questions == []
    assert joined(*in_thread(lambda: d.finish_or_continue(rec.slug, set()))) is True
    assert not pid_file.exists()


def test_finish_leaves_another_drivers_pid_file(world):
    d, rec, _, _ = world.make(task("t1", q=["Q1: which queue?"]))
    pid_file = pid_path(world.state, rec.slug)
    pid_file.write_text("1")
    assert joined(*in_thread(lambda: d.finish_or_continue(rec.slug, set()))) is True
    assert pid_file.read_text() == "1"


def test_a_task_that_failed_in_this_run_does_not_hold_the_finish(world, monkeypatch):
    d, rec, runner, _ = world.make(task("t1"), task_scripts={"pm": [PM_FAIL]})
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_BLOCKED
    assert runner.roles() == ["pm"]
    pid_file = pid_path(world.state, rec.slug)
    pid_file.write_text(str(os.getpid()))
    assert joined(*in_thread(lambda: d.finish_or_continue(rec.slug, set()))) is False  # a retry
    assert pid_file.exists()
    assert joined(*in_thread(lambda: d.finish_or_continue(rec.slug, {"t1"}))) is True
    assert not pid_file.exists()


def test_an_answer_during_a_fold_is_folded_again(world, monkeypatch):
    # t1 has no question of its own: only the fold, from t2's and t3's answers, rewrites it
    d, rec, _, _ = world.make(
        task("t1"),
        task("t2", "infra", q=["Q1: which queue?"]),
        task("t3", "infra", q=["Q1: which region?"]),
        task_scripts=scripts(happy("one"), happy("two"), happy("three")),
    )
    slug = rec.slug
    answer_question(world.state, slug, "t2", 1, "Q1: which queue?", "dlq-main")

    class AnswerDuringFold(FakeRunner):
        t1_at_refold = ""

        def run(self, **kw):
            if kw["role"] == "fold" and not self.calls:
                assert lock_free(world.state, slug)
                answer_question(world.state, slug, "t3", 1, "Q1: which region?", "eu-central-1")
            elif kw["role"] == "fold":
                self.t1_at_refold = world.load(slug).task("t1").status
            return super().run(**kw)

    first = folded(entry("t2", "infra"), entry("t3", "infra", q=["Q1: which region?"]))
    rewrite = entry("t1", context="send failures to dlq-main in eu-central-1")
    second = folded(rewrite, entry("t2", "infra"), entry("t3", "infra"))
    d.planner_runner = planner_runner = AnswerDuringFold({"fold": [first, second]})
    bounded(d, monkeypatch)
    assert d.run(slug) == EXIT_DONE
    assert [(c["role"], c["attempt"]) for c in planner_runner.calls] == [("fold", 1), ("fold", 2)]
    assert planner_runner.t1_at_refold == "draft"  # nothing was built after the dropped fold
    after = world.load(slug)
    assert after.fold_runs == 2
    t1 = after.task("t1")
    assert t1.context == "send failures to dlq-main in eu-central-1"
    assert not [n for n in t1.notes if n.startswith("after build:")]
    assert "answered: Q1: which queue? --- dlq-main" in after.task("t2").notes
    assert "answered: Q1: which region? --- eu-central-1" in after.task("t3").notes
    assert {t.status for t in after.tasks} == {"in-review"}


def answer_after_the_fold_check(world, d, monkeypatch, promote=False):
    """The UI saves t1's answer (and promotes t1) once, just after a pass's fold check."""
    real, saved = d.fold_if_answered, []

    def fold_then_answer(slug):
        folding = real(slug)
        if not saved:
            saved.append(answer_question(world.state, slug, "t1", 1, "Q1: which queue?", "dlq"))
            if promote:
                promote_task(world.state, slug, "t1")
        return folding

    monkeypatch.setattr(d, "fold_if_answered", fold_then_answer)


@pytest.mark.parametrize("gated", [False, True])
def test_an_answer_saved_after_the_fold_check_is_folded_before_its_task_starts(
    world, monkeypatch, gated
):
    d, rec, runner, _ = world.make(
        task("t1", q=["Q1: which queue?"]), task_scripts=happy("one"), gated=gated
    )
    answer_after_the_fold_check(world, d, monkeypatch, promote=gated)
    d.planner_runner = FakeRunner({"fold": [folded(entry("t1", context="send to dlq"))]})
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_DONE
    t1 = world.load(rec.slug).task("t1")
    assert (t1.status, t1.context) == ("in-review", "send to dlq")
    assert "answered: Q1: which queue? --- dlq" in t1.notes
    assert not [n for n in t1.notes if n.startswith("after build:")]
    pm = [c for c in runner.calls if c["role"] == "pm"]
    assert len(pm) == 1 and "send to dlq" in pm[0]["prompt"]


def test_the_users_answers_reach_the_builders_even_when_the_fold_keeps_the_context(
    world, monkeypatch
):
    d, rec, runner, _ = world.make(
        task("t1", q=["Q1: which queue?", "Q2: how many retries?"]), task_scripts=happy("one")
    )
    answer_question(world.state, rec.slug, "t1", 1, "Q1: which queue?", "dlq-main")
    answer_question(world.state, rec.slug, "t1", 2, "Q2: how many retries?", "3")
    d.planner_runner = FakeRunner({"fold": [folded(entry("t1"))]})  # context unchanged
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_DONE
    [pm] = [c for c in runner.calls if c["role"] == "pm"]
    assert (
        "## Answers from the user\n\n- Q1: which queue? --- dlq-main\n- Q2: how many retries? --- 3"
    ) in pm["prompt"]


def test_a_task_without_answers_gets_no_answers_section(world):
    d, rec, runner, _ = world.make(task("t1"), task_scripts=happy("one"))
    assert d.run(rec.slug) == EXIT_DONE
    assert all("Answers from the user" not in c["prompt"] for c in runner.calls)


def test_a_draft_with_an_unfolded_answer_is_not_promoted(world, monkeypatch):
    d, rec, runner, _ = world.make(task("t1", q=["Q1: which queue?"]))
    answer_after_the_fold_check(world, d, monkeypatch)
    follow_up = entry("t1", q=["Q2: how many retries?"])
    d.planner_runner = FakeRunner({"fold": [folded(follow_up)]})
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_ANSWERS
    t1 = world.load(rec.slug).task("t1")
    assert (t1.status, t1.open_questions) == ("draft", ["Q2: how many retries?"])
    assert runner.calls == []


def test_a_promotion_during_a_fold_survives_the_refold(world, monkeypatch):
    d, rec, _, _ = world.make(
        task("t1", q=["Q1: which queue?"]), task("t2", deps=["t1"]), gated=True
    )
    slug = rec.slug
    answer_question(world.state, slug, "t1", 1, "Q1: which queue?", "dlq-main")

    class PromoteDuringFold(FakeRunner):
        def run(self, **kw):
            if kw["role"] == "fold" and not self.calls:
                assert lock_free(world.state, slug)
                promote_task(world.state, slug, "t2")
            return super().run(**kw)

    d.planner_runner = planner_runner = PromoteDuringFold(
        {"fold": [folded(entry("t1")), folded(entry("t1"))]}
    )
    bounded(d, monkeypatch)
    assert d.run(slug) == EXIT_GATED
    assert len(planner_runner.calls) == 2
    after = world.load(slug)
    assert after.fold_runs == 2
    assert (after.task("t1").status, after.task("t2").status) == ("draft", "ready")
    assert "answered: Q1: which queue? --- dlq-main" in after.task("t1").notes


@pytest.mark.parametrize(
    "fold_t1",
    [
        {"q": ["Q1: which port?"]},
        {"repo": "", "q": ["Q1: which repo?"]},
    ],
    ids=["new-question", "emptied-repo"],
)
def test_a_fold_that_reopens_a_ready_task_puts_it_back_to_draft(world, monkeypatch, fold_t1):
    d, rec, runner, _ = world.make(
        task("t1"),
        task("t2", "infra", q=["Q1: which queue?"]),
        task_scripts=happy("one"),
        gated=True,
    )
    promote_task(world.state, rec.slug, "t1")
    answer_question(world.state, rec.slug, "t2", 1, "Q1: which queue?", "dlq-main")
    d.planner_runner = FakeRunner({"fold": [folded(entry("t1", **fold_t1), entry("t2", "infra"))]})
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_GATED
    assert runner.calls == []
    t1 = world.load(rec.slug).task("t1")
    assert (t1.status, t1.open_questions) == ("draft", fold_t1["q"])


@pytest.mark.parametrize(
    "repo, questions",
    [("api", ["Q1: which port?"]), ("", [])],
    ids=["open-question", "no-repo"],
)
def test_a_ready_task_with_an_open_question_or_no_repo_is_never_built(
    world, monkeypatch, repo, questions
):
    d, rec, runner, _ = world.make(task("t1"), task_scripts=happy("one"))
    edited = world.load(rec.slug)
    t1 = edited.task("t1")
    t1.status, t1.target_repo, t1.open_questions = "ready", repo, questions
    save_record(world.state, edited)
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_ANSWERS
    assert runner.calls == []
    assert world.load(rec.slug).task("t1").graph_task == ""


def test_a_cancelled_tasks_questions_never_hold_the_run(world, monkeypatch, capsys):
    d, rec, _, _ = world.make(task("t1"), task("t2", "infra"), task_scripts=happy("two"))
    cancelled = world.load(rec.slug)
    t1 = cancelled.task("t1")
    t1.status, t1.result = "cancelled", "the user declined it"
    t1.open_questions = ["Q1: which queue? --- dlq-main", "Q2: which region?"]
    save_record(world.state, cancelled)
    d.planner_runner = FakeRunner({})  # a fold box would fail: none is scripted
    pid_file = pid_path(world.state, rec.slug)
    pid_file.write_text(str(os.getpid()))
    assert d.fold_if_answered(rec.slug) is False
    assert joined(*in_thread(lambda: d.finish_or_continue(rec.slug, set()))) is True
    assert not pid_file.exists()
    bounded(d, monkeypatch)
    assert d.run(rec.slug) == EXIT_DONE
    assert world.load(rec.slug).task("t2").status == "in-review"
    out = capsys.readouterr().out
    assert "t1 cancelled" in out and "Q2: which region?" not in out


def test_the_merge_sweep_checks_only_projects_a_merge_can_move(world):
    d, rec, _, gh = world.make(task("t1"), task_scripts=happy("one"))
    d.run(rec.slug)
    gh.states = {7: "MERGED"}
    asked = gh.calls.count("pr_state")
    assert merge_sweep(world.state, d.check_merged) == [rec.slug]
    assert world.load(rec.slug).task("t1").status == "done"
    assert merge_sweep(world.state, d.check_merged) == []  # done: no PR left to watch
    assert gh.calls.count("pr_state") == asked + 1


def test_a_failed_check_does_not_stop_the_merge_sweep(world):
    d, rec, _, _ = world.make(task("t1"), task_scripts=happy("one"))
    d.run(rec.slug)

    def limited(slug):
        raise PublishError("GraphQL: API rate limit already exceeded")

    assert merge_sweep(world.state, limited) == []
    assert world.load(rec.slug).task("t1").status == "in-review"


def test_follow_ups_the_builders_list_are_collected_at_the_end_of_the_run(world):
    s = happy("one")
    s["coder"] = [
        result(report({"summary": "CODED-IT", "follow_ups": ["Guard the sweep (a.ts:3)"]}))
    ]
    s["qa"] = [result(report({"passed": True, "report": "ok", "follow_ups": ["Log it (b.ts:9)"]}))]
    d, rec, _, _ = world.make(task("t1"), task_scripts=s, gated=True)
    promote_task(world.state, rec.slug, "t1")
    d.planner_runner.scripts["followups"] = [
        result(
            report(
                {
                    "decisions": [
                        {
                            "task": "t1",
                            "entry": 1,
                            "action": "draft",
                            "new_task": {
                                "id": "t2",
                                "title": "Guard",
                                "description": "d",
                                "target_repo": "api",
                                "context": "c",
                                "acceptance_criteria": ["a"],
                            },
                        },
                        {"task": "t1", "entry": 2, "action": "skip", "why": "logged on main"},
                    ]
                }
            )
        )
    ]
    d.run(rec.slug)
    after = world.load(rec.slug)
    assert after.task("t1").follow_ups == [
        "Guard the sweep (a.ts:3) --- drafted t2",
        "Log it (b.ts:9) --- skipped: logged on main",
    ]
    assert (after.task("t2").status, after.task("t2").follow_up_of) == ("draft", "t1")
    doc = task_doc_path(Path(rec.panel), rec.slug, "t1")
    assert "drafted t2" in str(okf.get(str(doc), "follow_ups"))
    boxes = d.planner_runner.roles().count("followups")
    d.run(rec.slug)
    assert d.planner_runner.roles().count("followups") == boxes == 1, "nothing left to collect"


def test_a_straight_project_promotes_a_few_follow_ups_per_run(world, monkeypatch):
    d, rec, _, _ = world.make(task("t1"), task_scripts=happy("one"))
    d.run(rec.slug)

    def drafts(r):
        for n in (2, 3, 4):
            t = copy.deepcopy(r.task("t1"))
            t.id, t.status, t.follow_up_of, t.pr_url, t.pr_number = f"t{n}", "draft", "t1", "", 0
            t.graph_task, t.graph_status, t.branch, t.depends_on, t.follow_ups = "", "", "", [], []
            r.tasks.append(t)

    update_project(world.state, rec.slug, drafts)
    monkeypatch.setattr(Driver, "_run_task", lambda self, slug, task_id, cap: None)
    d.run(rec.slug)
    statuses = [world.load(rec.slug).task(f"t{n}").status for n in (2, 3, 4)]
    assert sorted(statuses) == ["draft", "ready", "ready"], statuses
