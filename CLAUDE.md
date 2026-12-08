# claude-graph — project instructions

A LangGraph harness: pm → architect → coder → qa → reviewer, each node a headless Claude
Code session in a sandbox box launched by the runner (`abox`, from the `sandbox/`
submodule). The orchestrator is Python; the engine side is bash in the sandbox repo.

## Invariants

- **Python never sees a container path and never talks to the container engine.** The
  runner owns worktrees, mounts and the engine; `claude_graph/boxes.py` owns the
  subprocess and the log. Anything engine-specific belongs in the sandbox repo.
- **A role is a `.md` under `claude_graph/roles/`.** Graph roles (pm, architect, coder, qa,
  reviewer) have a node in `graph.py`; project roles (planner, fold) run from
  `claude_graph/project/planner.py` with no worktree. Reports are the last fenced `json`
  block of the box's final `result` text, validated strictly (`reports.py`); an unparseable
  report takes the conservative branch (qa fail, reviewer `changes`).
- **The dashboard reads files, it never recomputes state.** `tasks/<id>.json` is rewritten
  atomically after every node; `logs/<id>/<nn>-<role>.meta.json` is the per-box record.
  A record left open by a dead orchestrator is stale, not running.
- **Boxes never push; the host does.** After each coder run the `publish` node (host side,
  `git push` + `gh`) pushes the task branch (named `<type>/<what>` by the pm; the task id
  until then), keeps one draft PR labelled `risk:<level>` from the coder's report (the
  reviewer may correct it; labels created on first use), waits for CI;
  the reviewer reviews that PR and, with `[slack] channel` set, announces its approval on
  Slack from inside its box; on `approve` the host marks the PR ready, then waits for the
  review bot (CodeRabbit reviews only a ready PR): actionable comments turn the approval
  into `changes` and the coder runs again. The host `bots` node then asks each `[review]
  bots` login (`@<bot> review`) until it approves the head; unanswered threads go back to
  the coder. Agents sign replies with `review.SIGN`, since they share a login with the
  owner: an unsigned comment from that login is the owner's. Nothing is ever merged by the
  graph.
  `--no-publish` keeps a task local.
- **Panel documents follow OKF v0.3**, read and written only through `claude_graph/okf.py` (a
  port of claude-box's `harness/okf.py`, same test cases): `status` is lifecycle, derived from the
  board column `x-workflow`; `generated` records who made the content.
- **The panel lives outside the runner's root, and only the host writes it** (atomically, OKF
  v0.3 through `okf.py`). The project record in the state dir is the truth; the panel mirrors
  it, and a panel edit is never read back as state.
- **Boxes carry the host's enabled plugins** (`CLAUDE_BOX_SEED_PLUGINS=host` in the runner
  env, overridable); plugin OAuth tokens stay on the host.
- Docs and commands say "sandbox" / "runner"; the engine-side project name stays in code
  identifiers only.

## Working here

- `make setup` bootstraps a clone (venv, pinned install, `claude-graph setup`).
- `make test` = ruff check + format check + pytest + `scripts/check_sandbox.py`. No
  containers, no tokens: the suite runs against `tests/fake_claude_box.sh` and
  `tests/fake_runner.py`. Verified on macOS and Linux, Python 3.12 or newer. The last step
  fails when `sandbox` points at a claude-box commit the published claude-box lacks (claude-box
  is pushed rarely, and such a pointer breaks every clone); it skips when that remote is
  unreachable.
- Dependencies are pinned in `requirements.lock` (pip constraints). After touching
  `pyproject.toml` dependencies run `make lock` and commit the result.
- The bash side of the headless seam is tested in the sandbox repo:
  `bash tests/headless.test.sh` there, against its fake engine.
- Design notes and plans live under `docs/superpowers/` and are gitignored on purpose.
