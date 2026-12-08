"""claude-graph: run one task through the graph, or look at one that ran."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver

from claude_graph.boxes import ClaudeBoxRunner, supports_base
from claude_graph.config import DEFAULT_ENGINE, find_claude_box, load_settings, state_dir
from claude_graph.github import GhGitHub, PublishError
from claude_graph.graph import build_graph
from claude_graph.project.driver import Driver, DriverBusy, merge_sweep
from claude_graph.project.driver import summary as project_summary
from claude_graph.project.panel import (
    AnswerError,
    PanelError,
    PromoteError,
    answer_question,
    default_panel,
    ensure_panel,
    promote_task,
    repos_root,
)
from claude_graph.project.plan import PROJECT_SLUG
from claude_graph.project.planner import PlanError, list_repos
from claude_graph.project.record import list_records, load_record, pid_path, unanswered
from claude_graph.running import RunError as CliError
from claude_graph.running import branch_exists as _branch_exists
from claude_graph.running import drive as _drive
from claude_graph.running import free_id as _free_id
from claude_graph.running import interrupt_on_signals as _interrupt_on_signals  # noqa: F401
from claude_graph.running import last_node as _last_node
from claude_graph.running import live_pid
from claude_graph.running import make_slug as _slug
from claude_graph.running import release_pid as _release_pid  # noqa: F401
from claude_graph.running import reopen as _reopen
from claude_graph.running import restore_signals as _restore_signals  # noqa: F401
from claude_graph.running import thread_config as _cfg
from claude_graph.state import (
    DEFAULT_MAX_ITERATIONS,
    TASK_ID,
    TaskState,
    initial_state,
)
from claude_graph.ui.data import Store
from claude_graph.ui.server import UiContext, serve, watch_merges


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except CliError as e:
        print(f"claude-graph: {e}", file=sys.stderr)
        return 2


ENGINES = ("container", "docker", "fake", "auto")  # what the runner's CLAUDE_BOX_ENGINE accepts


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="claude-graph")
    sub = p.add_subparsers(required=True)

    run = sub.add_parser("run", help="run a request through pm → architect → coder → qa → reviewer")
    run.add_argument(
        "words",
        nargs="*",
        metavar="[repo] request",
        help="the repo (a git checkout; default: the current directory) and what you want; "
        "omit with --resume",
    )
    run.add_argument(
        "--task-id", help="[A-Za-z0-9._-]{1,40}; default: a slug of the request, -2 on repeats"
    )
    run.add_argument("--resume", metavar="TASK_ID", help="continue a task from its last checkpoint")
    run.add_argument(
        "--max-iterations",
        type=_cap,
        help=f"coder runs before giving up, 1-20 (default {DEFAULT_MAX_ITERATIONS}); "
        "with --resume, a new, higher cap for an exhausted task",
    )
    run.add_argument("--engine", default=DEFAULT_ENGINE, choices=ENGINES, help="default: container")
    run.add_argument(
        "--runner",
        type=Path,
        help="path to the box runner (abox); default: abox or claude-box on PATH",
    )
    run.add_argument("--timeout", type=int, default=3600, help="seconds per box")
    pub = run.add_mutually_exclusive_group()
    pub.add_argument(
        "--no-publish",
        action="store_true",
        help="no push, no pull request, no CI: QA runs everything locally",
    )
    pub.add_argument(
        "--publish",
        action="store_true",
        help="with --resume: turn the pull-request flow on for a task started with --no-publish",
    )
    run.add_argument(
        "--ci-timeout", type=int, default=900, help="seconds to wait for the PR's checks"
    )
    run.add_argument(
        "--bot-timeout",
        type=int,
        default=900,
        help="seconds to wait for the review bot (CodeRabbit) after an approval",
    )
    run.add_argument(
        "--review",
        action="store_true",
        help="with --resume: ask the review bots (alteos-dave-ai) about the PR again; "
        "what they find goes back to the coder",
    )
    run.set_defaults(func=cmd_run)

    do = sub.add_parser("do", help="plan a request into tasks and build them, one by one")
    do.add_argument("words", nargs="*", metavar="request", help="what you want; omit with --resume")
    do.add_argument("--resume", action="store_true", help="continue a project")
    do.add_argument("--project", metavar="SLUG", help="with --resume: which project")
    do.add_argument("--panel", type=Path, help="where the panel lives (default: ~/Documents/...)")
    do.add_argument(
        "--gated",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="tasks wait for `claude-graph promote`; with --resume, overrides the saved choice",
    )
    do.add_argument(
        "--max-iterations",
        type=_cap,
        help=f"coder runs per task, 1-20 (default {DEFAULT_MAX_ITERATIONS})",
    )
    do.add_argument("--engine", default=DEFAULT_ENGINE, choices=ENGINES, help="default: container")
    do.add_argument("--runner", type=Path, help="path to the box runner (abox)")
    do.add_argument("--timeout", type=int, default=3600, help="seconds per box")
    do.add_argument("--ci-timeout", type=int, default=900, help="seconds to wait for checks")
    do.add_argument("--bot-timeout", type=int, default=900, help="seconds to wait for review bots")
    do.set_defaults(func=cmd_do)

    answer = sub.add_parser("answer", help="answer a project's open questions")
    answer.add_argument("--project", metavar="SLUG")
    answer.set_defaults(func=cmd_answer)

    promote = sub.add_parser("promote", help="let a gated project's draft task be built")
    promote.add_argument("task", metavar="SLUG/TASK")
    promote.set_defaults(func=cmd_promote)

    status = sub.add_parser("status", help="final/last state of a task or a project")
    status.add_argument("task_id", metavar="task_or_project")
    status.set_defaults(func=cmd_status)

    ui = sub.add_parser("ui", help="dashboard on localhost: tasks, steps, live box logs")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--engine", default=DEFAULT_ENGINE, choices=ENGINES)
    ui.add_argument("--runner", type=Path)
    ui.add_argument(
        "--actions",
        action="store_true",
        help="let the page start, resume, cancel and delete tasks (token minted per start)",
    )
    ui.set_defaults(func=cmd_ui)

    su = sub.add_parser("setup", help="check prerequisites, fix what a script can, list the rest")
    su.add_argument("--skip-build", action="store_true", help="do not build the image if missing")
    su.set_defaults(func=cmd_setup)

    logs = sub.add_parser("logs", help="list a task's box logs, or print one role's")
    logs.add_argument("task_id")
    logs.add_argument("role", nargs="?")
    logs.set_defaults(func=cmd_logs)
    return p


def _cap(text: str) -> int:
    """`--max-iterations`: 1 to 20, the same bounds the dashboard enforces."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not 1 <= value <= 20:
        raise argparse.ArgumentTypeError("must be between 1 and 20")
    return value


def _split_target(words: list[str]) -> tuple[Path, str]:
    """`run <repo> <request…>` or `run <request…>` from inside the repo.

    The first word is the repo only if it is a git checkout or a path (`./x`, `/x`) to a dir.
    """
    if words:
        try:
            first = Path(words[0]).expanduser()
        except RuntimeError:  # `~nosuchuser…`: prose, not a path
            first = None
        spelled_as_path = "/" in words[0] or words[0].startswith((".", "~"))
        if first and ((first / ".git").exists() or (spelled_as_path and first.is_dir())):
            return first.resolve(), " ".join(words[1:])
    return Path.cwd().resolve(), " ".join(words)


def cmd_run(args: argparse.Namespace) -> int:
    repo, request = _split_target(args.words)
    if not (repo / ".git").exists():
        raise CliError(f"not a git repo: {repo}")
    claude_box = args.runner or find_claude_box()
    if claude_box is None or not claude_box.is_file():
        raise CliError("runner not found; put abox on PATH or pass --runner <path>")
    if not os.access(claude_box, os.X_OK):
        raise CliError(f"runner is not executable: {claude_box}   (chmod +x it)")
    if not args.resume and not request:
        raise CliError("a request is required (or --resume <task-id>)")
    if args.review and not args.resume:
        raise CliError("--review goes with --resume <task-id>")
    task_id = args.resume or args.task_id or _slug(request)
    if not TASK_ID.match(task_id):
        raise CliError(f"task id must match {TASK_ID.pattern}: {task_id!r}")

    root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    runner = ClaudeBoxRunner(
        claude_box=claude_box.resolve(),
        engine=args.engine,
        log_dir=root / "logs",
        timeout_s=args.timeout,
    )
    with SqliteSaver.from_conn_string(str(root / "checkpoints.sqlite")) as saver:
        probe = build_graph(runner, load_settings(repo), checkpointer=saver)
        if not args.resume and not args.task_id:
            task_id = _free_id(
                task_id,
                lambda t: bool(probe.get_state(_cfg(t)).values) or _branch_exists(repo, t),
            )
        config = _cfg(task_id)
        holder = Store(root, None, args.engine).pid(task_id)
        if holder:
            raise CliError(f"task {task_id} is already running (pid {holder}); cancel it first")
        if args.resume:
            snapshot = probe.get_state(config)
            if not snapshot.values:
                raise CliError(f"no such task: {task_id}")
            publish = _resume_publish(
                snapshot.values, force_on=args.publish, force_off=args.no_publish
            )
        else:
            publish = not args.no_publish
        graph = build_graph(
            runner,
            load_settings(repo),
            checkpointer=saver,
            github=GhGitHub() if publish else None,
            ci_timeout_s=args.ci_timeout,
            bot_timeout_s=args.bot_timeout,
        )
        if args.resume:
            snapshot = graph.get_state(config)
            values = snapshot.values
            # Turning publish on for a task that never had it: the branch needs its PR, so
            # resume at the publish step unless a coder run is the pending node anyway.
            turning_on = publish and not values.get("publish")
            extra: dict[str, Any] = {}
            if turning_on:
                extra = {
                    "publish": True,
                    "base_branch": values.get("base_branch") or _current_branch(repo),
                }
            if args.review and not (publish and values.get("pr_number")):
                raise CliError(f"task {task_id} has no pull request for the review bots to read")
            if not snapshot.next:  # failed or exhausted: the graph ended, put it back on
                _reopen(graph, config, values, args.max_iterations, extra, review=args.review)
            elif args.max_iterations or turning_on or args.review:
                if args.review:
                    extra["force_review"] = True
                coded = any(s["role"] == "coder" for s in values.get("steps", []))
                at = "coder" if turning_on and coded and "coder" not in snapshot.next else None
                if args.max_iterations:
                    extra["max_iterations"] = args.max_iterations
                graph.update_state(config, extra, as_node=at or _last_node(values))
            print(
                f"resuming {task_id} at {', '.join(graph.get_state(config).next)}", file=sys.stderr
            )
            state = None
        else:
            if graph.get_state(config).values:
                raise CliError(f"task {task_id} already exists; --resume it or pick another id")
            state = initial_state(
                task_id=task_id,
                request=request,
                repo=str(repo),
                max_iterations=args.max_iterations or DEFAULT_MAX_ITERATIONS,
                publish=publish,
                base_branch=_current_branch(repo),
            )
            print(f"task {task_id} on {repo} (engine {args.engine})", file=sys.stderr)
        try:
            final = _drive(graph, state, config, root)
        except KeyboardInterrupt:
            _say(f"\ninterrupted; continue later with: claude-graph run --resume {task_id}")
            return 130
    print(summary(final))
    return 0 if final["status"] == "done" else 1


def _current_branch(repo: Path) -> str:
    """The checked-out branch, which the pull request targets; `main` when detached."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "--short", "-q", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() or "main"


def _resume_publish(values: TaskState, *, force_on: bool, force_off: bool) -> bool:
    """`--publish` / `--no-publish` win; a task from before the publish step existed (no
    `publish` key) gets it; otherwise the task keeps what it was started with."""
    if force_off:
        return False
    if force_on or "publish" not in values:
        return True
    return bool(values["publish"])


def _say(text: str) -> None:
    try:
        print(text, file=sys.stderr)
    except OSError:  # the terminal that sent SIGHUP is gone
        pass


# --- projects ----------------------------------------------------------------------------


def _resume_hint(slug: str) -> str:
    return f"claude-graph do --resume --project {slug}"


def _pick_project(args: argparse.Namespace) -> str:
    """`--project`, else the only active project."""
    root = state_dir()
    if args.project:
        if not PROJECT_SLUG.match(args.project) or load_record(root, args.project) is None:
            raise CliError(f"no such project: {args.project}")
        return args.project
    active = [r.slug for r in list_records(root) if r.status == "active"]
    if len(active) == 1:
        return active[0]
    if not active:
        raise CliError("no active project; start one with: claude-graph do <request>")
    raise CliError(f"several active projects ({', '.join(active)}); pick one with --project")


def _drafts_with_questions(slug: str) -> bool:
    record = load_record(state_dir(), slug)
    return bool(record) and any(
        t.status == "draft" and unanswered(t)
        for t in record.tasks  # type: ignore[union-attr]
    )


def _answer_interactively(state: Path, slug: str, ask: Callable[[str], str] | None = None) -> int:
    """Ask each open question of a draft task; an empty line skips it. Returns how many were
    answered."""
    ask = ask or input  # looked up per call, so a replaced `input` is honoured
    record = load_record(state, slug)
    answered = 0
    for task in record.tasks if record else []:
        if task.status != "draft":
            continue
        for n, question in unanswered(task):
            while True:
                print(f"{task.id} {task.title}: {question}")
                try:
                    text = ask("> ").strip()
                except EOFError:
                    return answered
                if not text:
                    break
                try:
                    answer_question(state, slug, task.id, n, question, text)
                except AnswerError as e:
                    print(e)
                    continue
                answered += 1
                break
    return answered


def _find_runner(args: argparse.Namespace) -> Path:
    claude_box = args.runner or find_claude_box()
    if claude_box is None or not claude_box.is_file():
        raise CliError("runner not found; put abox on PATH or pass --runner <path>")
    if not os.access(claude_box, os.X_OK):
        raise CliError(f"runner is not executable: {claude_box}   (chmod +x it)")
    return claude_box.resolve()


def cmd_do(args: argparse.Namespace) -> int:
    request = " ".join(args.words)
    if args.resume and request:
        raise CliError("--resume takes no request; use --project to pick the project")
    if not args.resume and not request:
        raise CliError("a request is required (or --resume)")
    if args.project and not args.resume:
        raise CliError("--project goes with --resume")
    claude_box = _find_runner(args)
    if not supports_base(claude_box, args.engine):
        raise CliError(
            "the runner lacks headless --base; update the sandbox (claude-box) and try again"
        )
    repos = repos_root()
    if not repos.is_dir() or not list_repos(repos):
        raise CliError(f"no git repos under {repos}")
    panel = None
    if not args.resume:
        try:
            panel = ensure_panel(args.panel or default_panel())
        except PanelError as e:
            raise CliError(str(e)) from None
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True)
    slug = _pick_project(args) if args.resume else None

    def runner(log_dir: Path) -> ClaudeBoxRunner:
        return ClaudeBoxRunner(
            claude_box=claude_box, engine=args.engine, log_dir=log_dir, timeout_s=args.timeout
        )

    with SqliteSaver.from_conn_string(str(root / "checkpoints.sqlite")) as saver:
        driver = Driver(
            state=root,
            planner_runner=runner(root / "projects" / "logs"),
            task_runner=runner(root / "logs"),
            github=GhGitHub(),
            checkpointer=saver,
            settings_for=load_settings,
            repos_root=repos,
            ci_timeout_s=args.ci_timeout,
            bot_timeout_s=args.bot_timeout,
        )
        try:
            if slug is None:
                gated = (
                    args.gated
                    if args.gated is not None
                    else load_settings(repos).project_start == "gated"
                )
                record = driver.create(request, panel, gated, args.max_iterations)  # type: ignore[arg-type]
                slug = record.slug
                print(f"project {slug}; panel: {record.panel}")
                if sys.stdin.isatty() and _drafts_with_questions(slug):
                    print("Answer the open questions now? [Y/n]", end=" ", flush=True)
                    if input().strip().lower() in ("", "y", "yes"):
                        _answer_interactively(root, slug)
                return driver.run(slug)
            return driver.run(slug, max_iterations=args.max_iterations, gated=args.gated)
        except PlanError as e:
            print(f"claude-graph: {e}", file=sys.stderr)
            return 1
        except PublishError as e:
            print(
                f"claude-graph: {e}; fix the cause and run: {_resume_hint(slug or '<project>')}",
                file=sys.stderr,
            )
            return 1
        except DriverBusy as e:
            raise CliError(str(e)) from None
        except KeyboardInterrupt:
            _say(
                f"\ninterrupted; continue later with: {_resume_hint(slug)}"
                if slug
                else "\ninterrupted; nothing was saved"
            )
            return 130


def cmd_answer(args: argparse.Namespace) -> int:
    slug = _pick_project(args)
    if not _drafts_with_questions(slug):
        print("nothing to answer")
        return 0
    if _answer_interactively(state_dir(), slug) and not live_pid(pid_path(state_dir(), slug)):
        print(f"fold and continue: {_resume_hint(slug)}")
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    slug, _, task_id = args.task.partition("/")
    if not slug or not task_id:
        raise CliError("promote takes <project>/<task>, for example: health/t1")
    try:
        promote_task(state_dir(), slug, task_id)
    except PromoteError as e:
        raise CliError(str(e)) from None
    print(f"{slug}/{task_id} is ready; continue: {_resume_hint(slug)}")
    return 0


def _merge_reader(root: Path) -> Driver:
    """A driver that only reads the record and the PR states: no runner, no checkpoints."""
    return Driver(
        state=root,
        planner_runner=None,  # type: ignore[arg-type]
        task_runner=None,  # type: ignore[arg-type]
        github=GhGitHub(),
        checkpointer=None,
        settings_for=load_settings,
        repos_root=repos_root(),
    )


def start_merge_watch(root: Path, actions: bool) -> threading.Event | None:
    """With actions on, the dashboard records merged PRs every few minutes. The driver checks
    only when a run starts, so a merged task sat in review until the next one."""
    if not actions:
        return None
    reader, stop = _merge_reader(root), threading.Event()
    threading.Thread(
        target=watch_merges,
        args=(lambda: merge_sweep(root, reader.check_merged), stop),
        daemon=True,
    ).start()
    return stop


def cmd_ui(args: argparse.Namespace) -> int:
    claude_box = args.runner or find_claude_box()
    ctx = UiContext(
        state_dir=state_dir(), claude_box=claude_box, engine=args.engine, actions=args.actions
    )
    server = serve(ctx, port=args.port)
    stop = start_merge_watch(state_dir(), args.actions)
    print(f"claude-graph ui: http://127.0.0.1:{server.server_port}/  (Ctrl-C to stop)")
    if args.actions:
        print(
            "claude-graph ui: ACTIONS ENABLED — the page can start, cancel and delete tasks",
            file=sys.stderr,
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if stop:
            stop.set()
        server.server_close()
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    from claude_graph.setup import setup

    report = setup(skip_build=args.skip_build)
    print(report.text())
    return 0 if not report.todo else 1


def cmd_status(args: argparse.Namespace) -> int:
    root = state_dir()
    path = root / "tasks" / f"{args.task_id}.json"
    if path.is_file():
        print(summary(json.loads(path.read_text(encoding="utf-8"))))
        return 0
    if PROJECT_SLUG.match(args.task_id) and load_record(root, args.task_id):
        try:
            _merge_reader(root).check_merged(args.task_id)
        except PublishError:
            pass
        record = load_record(root, args.task_id)
        if record:
            print(project_summary(record))
            return 0
    raise CliError(f"no finished task {args.task_id} (still running? see `logs`)")


def cmd_logs(args: argparse.Namespace) -> int:
    task_dir = state_dir() / "logs" / args.task_id
    if not task_dir.is_dir():
        raise CliError(f"no logs for task {args.task_id}")
    logs = sorted(task_dir.glob("*.log"))
    if args.role:
        logs = [p for p in logs if p.stem.endswith(f"-{args.role}")]
        if not logs:
            raise CliError(f"no {args.role} log for task {args.task_id}")
        sys.stdout.write(logs[-1].read_text(encoding="utf-8", errors="replace"))
        return 0
    for p in logs:
        print(p)
    return 0


def summary(state: TaskState) -> str:
    steps = state.get("steps", [])
    cost = sum(s["cost_usd"] or 0 for s in steps)
    lines = [
        f"task {state['task_id']}: {state['status']}",
        f"  branch:     {state.get('branch', '-')}",
        f"  base:       {state.get('base_sha', '-')}",
        *([f"  pr:         {state['pr_url']}"] if state.get("pr_url") else []),
        *([f"  ci:         {state['ci_status']}"] if state.get("ci_status") else []),
        *([f"  bot:        {state['bot_review']}"] if state.get("bot_review") else []),
        f"  iterations: {state.get('iteration', 0)}/{state.get('max_iterations', '?')}",
        f"  boxes:      {len(steps)}  (${cost:.2f})",
    ]
    for s in steps:
        mark = "" if s["parsed_ok"] else "  (no report)"
        lines.append(
            f"    {s['attempt']}. {s['role']:<9} exit {s['exit_code']} {s['duration_s']:.0f}s{mark}"
        )
    if state.get("review_notes"):
        lines += ["  review:", _indent(state["review_notes"])]
    elif state.get("qa_report") and not state.get("qa_passed"):
        lines += ["  qa:", _indent(state["qa_report"])]
    return "\n".join(lines)


def _indent(text: str, limit: int = 1500) -> str:
    return "\n".join("    " + line for line in text[:limit].splitlines())


if __name__ == "__main__":  # `python -m claude_graph.cli`: how the dashboard spawns a run
    sys.exit(main())
