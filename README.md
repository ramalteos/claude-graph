# claude-graph

A LangGraph harness for coding tasks. One request goes through five role agents —
**pm → architect → coder → qa → reviewer** — with bounded loops back on failure, and
comes out as a reviewed draft pull request. The product manager writes the spec and
acceptance criteria first; every later role works against them; the coder is a lead
developer who owns the implementation, its PR and its review comments. Every agent is a headless
Claude Code session running inside a sandbox, launched with Apple `container` by `abox`,
the runner from the [sandbox repo](https://github.com/ramalteos/claude-box), vendored
here as the `sandbox/` git submodule.

```
START → pm → architect → coder → publish → qa ──pass──→ reviewer ──approve──→ END  (done)
                          ▲                  │ fail           │ changes
                          └──────────────────┘                │
                          └───────────────────────────────────┘
               architect ◄────────────────────────────────────┘ redesign
               any loop past --max-iterations → END  (exhausted)
```

`publish` runs on the host, not in a box: it pushes the task branch, opens one draft pull
request on `origin` (the first time), and waits for the PR's checks. QA then runs the unit
tests locally and takes integration, end-to-end and build results from CI; the reviewer
reviews the pull request on GitHub and posts its findings there; on `approve` the PR is
marked ready for review. Nothing is ever merged by the graph. `--no-publish` keeps a task
local: no push, no PR, QA runs everything itself.

No Anthropic API key is involved: the boxes use the Claude Code login that the sandbox
already keeps. The orchestrator never talks to the container engine itself.

## Getting started

Six steps, in order. Each says what to run and what you should see.

### 1. Install the prerequisites

You need macOS 26 or newer on Apple Silicon, Homebrew, a Claude account that Claude Code can
log in with (no Anthropic API key), and a GitHub account that can push to the repos you will
work on.

```sh
brew install --cask container      # Apple's container engine; a signed pkg, asks for your password
brew install python@3.14           # 3.12 or newer; macOS's own python3 is too old
brew install gh                    # GitHub CLI, unless you have it
```

### 2. Clone and set up

```sh
git clone --recurse-submodules https://github.com/ramalteos/claude-graph.git
cd claude-graph
make setup
```

Cloning a private copy instead? Run `gh auth login` and `gh auth setup-git` first, so git can
read it and its submodule.

`make setup` prints one line per item: `ok`, `fixed`, or `TODO` followed by the exact command
that fixes it. Run each TODO command, then `make setup` again, until the last line reads
`everything is in place`. The one TODO it cannot fix for you is the Claude login: that is
step 3.

### 3. Log in to Claude, once, inside a box

Every agent is a Claude Code session inside a sandbox box, and a box that runs on its own
cannot answer a login prompt. So you log in once, in a box you open yourself, with `abox`:

```sh
abox .        # from inside the claude-graph folder; any repo path works, and setup's TODO line prints one
```

A Claude Code session opens inside the box. Type `/login`, finish in the browser, then type
`/exit`. Run `make setup` again: it now shows `sandbox login (ok)`.

What `abox` is: the sandbox runner from the claude-box repo (this repo's `sandbox/`
submodule), with its engine pinned to Apple `container`. `make setup` linked it into
`~/.local/bin`. `claude-box` is the same runner on Docker by default, and both keep one
login in `~/Library/Application Support/claude-box`, so a login through either counts for
every box afterwards. Log in again only when `make setup`, a run or the dashboard header says
`expired`, `refresh-expired` or `missing`.

### 4. Log in to GitHub

```sh
gh auth login
```

The host pushes each task's branch and opens its pull request with this login, and passes
the token into the boxes so QA can read CI and the reviewer can post its review. Use an
account that can push to the repos you will work on. Only tasks run with `--no-publish` work
without it.

### 5. Start the dashboard

In a terminal of its own, and leave it running:

```sh
claude-graph ui --actions
```

Open http://127.0.0.1:8765/. The header shows the Claude login state, which should read `ok`.
`--actions` lets the page start, resume and stop tasks and save your answers; without it the
page only shows what is happening.

### 6. Start a task

From a second terminal, in the repo you want changed:

```sh
cd ~/Documents/GitHub/<repo>
claude-graph run "add a /health endpoint that reports DB status"
```

Or press **new task** on the dashboard and give the repo's absolute path and the request.

What you see: the task appears on the dashboard's board, and its boxes run one after another
(pm, architect, coder, then qa and the reviewer), each under **In flight** with a live log.
After the coder, the host opens a draft pull request, linked on the task's card; it is marked
ready for review once the reviewer approves. The terminal prints a summary when the task ends.

- To stop, press Ctrl-C: the box stops and the task can continue later with
  `claude-graph run --resume <task-id>`, or the dashboard's **resume**.
- For a bigger request across several repos, `claude-graph do "<request>"` plans it into
  tasks and builds them one by one (see [Projects](#projects)).

## Setup details

`make setup` creates `.venv` with the newest `python3.1x` on your PATH (override with
`make setup PY=/path/to/python`), installs the exact versions in `requirements.lock`, then
runs `claude-graph setup`: it starts the `container` daemon, builds the sandbox image (a few
minutes, once), links `claude-graph` and `abox` into `~/.local/bin` (and says so when that
folder is not on your PATH), and checks the Claude login. It exits 1 while anything is left.

The submodule URL is relative (`../claude-box`): cloned from GitHub, the sandbox comes from
the claude-box under the same account. For a private copy, run `gh auth setup-git` once first,
so git and its submodule fetch use your `gh` login (otherwise: `Repository not found`). Without
the submodule, `setup` tells you to run `git submodule update --init`, or you point `--runner`
at any current `abox`.

A checkout whose submodule URL is a local path (`/…/claude-box`, not a GitHub URL) cannot
update it with `git submodule update`: git refuses the file transport inside submodule
commands since 2.38.1 (`fatal: transport 'file' not allowed`). For your own repo, allow it once:
`git -C sandbox config protocol.file.allow always`.

Where the sandbox runner comes from, first match wins: `CLAUDE_GRAPH_RUNNER`; `abox` on
PATH; the `sandbox/` submodule of this repo; a clone next to this repo.
`--runner <path>` overrides per command. The engine is passed explicitly on every call, so
a Docker-flavoured runner you already have stays as it is; `setup` refuses a runner too
old to have the `headless` command.

Repos anywhere on disk work. Those under `CLAUDE_BOX_ROOT` (default `~/Documents/GitHub`)
are mounted with their siblings at the same path inside the box; a repo elsewhere is
mounted alone, and its task worktrees land in `<repo>/.claude-box-runs/` (git-excluded).

## What persists after setup

Nothing in the setup list repeats. On every later `claude-graph run`:

- the Apple `container` daemon is started by `abox` if it is down;
- the image is reused from the engine's store;
- the Claude login is read from the sandbox's own login file (separate from the host's
  Keychain), and a refreshed token is
  written back there so every box shares it; re-login is only needed after weeks of
  not running anything, when the refresh token itself expires;
- Claude Code updates itself: a box's first start after 6 hours (`CLAUDE_BOX_UPDATE_TTL`)
  installs `@anthropic-ai/claude-code@latest` into a host-persisted pnpm dir, later boxes
  reuse it, and a failed update falls back to the version baked into the image;
- the host's `gh auth token`, SSH agent socket, git user name and email, and timezone
  are forwarded into each box automatically, and every box starts with the host's enabled
  Claude Code plugins (`CLAUDE_BOX_SEED_PLUGINS=host`, claude-graph's default; `0` keeps
  boxes bare). Plugin OAuth tokens stay on the host.

Do not export `ANTHROPIC_API_KEY` in the shell you run claude-graph from: `abox`
forwards it, and Claude Code then bills the key instead of using the login.

## Running tasks

`claude-graph run <repo> "<request>"` works from anywhere; without a path the current
directory is the repo, as with the sandbox CLI. The first word is the repo when it is a
git checkout (so `claude-graph run myrepo "…"` works from its parent folder) or is spelled
as a path (`./x`, `../x`, `/x`) to a directory; a bare word that merely matches a plain
folder name is part of the request.

What happens: a worktree on a branch named after the task id is cut from the repo's HEAD
inside a box (the task id defaults to a slug of the request, at most 33 characters, a URL
counting as its last path segment; `-2` when that id or branch already exists; `--task-id`
names it); the pm then names the change and the branch is
renamed to its `<type>/<what>` (for example `refactor/partnership-product-read`). One box
per role runs in the worktree — pm, architect, coder, qa, reviewer —
looping back on a QA fail or a reviewer's `changes` (to the coder) or `redesign` (to the
architect), at most `--max-iterations` coder runs (default 10). After every coder run the
host pushes the branch, opens the draft PR against the branch that was checked out when
the task started (once), and waits up to `--ci-timeout` seconds (default 900) for the PR's
checks; the result goes into QA's and the reviewer's briefs. The terminal prints a summary
at the end; the dashboard shows every step, its live log, the PR and its CI state.

```sh
claude-graph run <repo> "<request>" --task-id health-route --max-iterations 2
claude-graph run <repo> --resume health-route        # continue after a crash or Ctrl-C
claude-graph status health-route
claude-graph logs health-route                        # every box log for the task
claude-graph logs health-route qa                     # the latest QA log
```

`run` exits 0 on `done`, 1 on `exhausted`/`failed`, 2 on a usage error, 130 on Ctrl-C,
SIGTERM or a hangup from a closed terminal (the box is stopped and its record closed;
`--resume` continues from the last finished node). Under `nohup` a hangup stays ignored.
`--resume` also reopens a finished task: a `failed` one runs the role that failed again; an
`exhausted` one needs `--max-iterations` above its old cap and continues the loop; a `done`
one sends the coder back to the pull request's review comments (CodeRabbit or human), then
QA and the reviewer run again. A task
started before the pull-request flow existed gets it on resume (`--no-publish` to keep it
local); `--resume … --publish` turns it on for a task started with `--no-publish`. Either
way the resumed task goes through the publish step before QA runs again.

## Projects

`claude-graph do "<request>"` plans a request into tasks across the repos under
`$CLAUDE_GRAPH_ROOT` (default `~/Documents/GitHub`), then builds them one at a time, each
through the same graph as `run`, always publishing a draft pull request. Nothing is merged.

```sh
claude-graph do "add a health route to the api and a probe to infra"
claude-graph do --resume --project health      # continue; --max-iterations N, --gated/--no-gated
claude-graph answer --project health           # answer the open questions
claude-graph promote health/t1                 # let a draft task of a gated project start
claude-graph status health                     # one line per task; merged pull requests count as done
```

`--project` may be omitted when exactly one project is active. A gated project (`--gated`, or
`[project] start = "gated"` in the config) leaves every task a draft until `promote`; a straight
project promotes a task as soon as its questions are answered. `--resume` keeps the saved
choice unless `--gated` or `--no-gated` is given.

**Exit codes.** `do` returns 0 when every task is in review or done, 1 when a task is blocked
or a plan fails, 2 when a task waits for an answer, 3 when a gated task waits for promotion,
130 on Ctrl-C. A usage error also returns 2, so read the message.

**Panel.** The project record in the state directory is the truth; the panel mirrors it as OKF
v0.3 documents (`projects/<slug>/`, one per task, plus `objectives/`) in `--panel`
(`$CLAUDE_GRAPH_PANEL`, default `~/Documents/claude-graph-panel`). It lives outside
`~/Documents/GitHub` because the sandbox mounts that root; only the host writes the panel, and
`do` refuses a panel inside the sandbox root.

**Questions.** The planner gives a task questions it cannot settle. Each is answered on its own
task, with `claude-graph answer`, in the dashboard (`claude-graph ui --actions`), or right after
planning when `do` runs in a terminal. A fold step takes the answers into the plan before the
task starts.

**Stacking and `## Depends on`.** A task that depends on another task in the same repo is
built on that task's branch and its pull request targets that branch. A dependency in another
repo only orders the tasks, and its pull request is linked from the dependent's.

**Known limit.** When a stacked dependency gets new commits after its dependent started,
nothing rebases the dependent. That stays manual, for example with `gh stack`.

## Panel documents

Project, task and objective documents follow [OKF v0.3](https://github.com/open-knowledge-format/open-knowledge-format),
the same format as claude-box panels. `status` is OKF lifecycle (`draft` | `stable` | `deprecated`),
derived from the board column `x-workflow`. `generated` records who made a document's content.
`claude_graph/okf.py` is the one reader and writer.

## Take the result

The deliverable is the pull request from the pm-named branch, a draft until the reviewer
approves, with the reviewer's findings as a review comment and CI run on it. It carries a
`risk:low`, `risk:medium` or `risk:high` label: the lead developer's rating by the worst
thing the change touches, corrected by the reviewer when wrong; the three labels are
created in the repo on first use. CodeRabbit reviews a PR only once it is ready, so after
the reviewer's approval the host marks the PR ready and waits up to `--bot-timeout`
seconds (default 900) for CodeRabbit's verdict: actionable comments send the task back
to the coder, who fixes or answers each one, and the loop runs again; "no actionable
comments" or no CodeRabbit on the PR goes on to the review bots.

**Review bots.** Each bot in `[review] bots` (default `["alteos-dave-ai"]`) is asked with
a PR comment, `@<bot> review`, and asked again until it approves the head: at most
`[review] asks` times per head (default 3).

- **Findings go back to the coder.** These are unanswered threads; a person's review, on any
  commit, that requests changes or lists points (a plain approval does not, and their later
  approval or change request settles their earlier reviews); a bot's `CHANGES_REQUESTED`
  review of the head; or an alteos-dave-ai review of the head with bugs or misaligned
  points. A review's points count as answered only by a later PR comment from the login:
  yours answers any review before it; an agent's (other than qa's) only when it names the
  review's link (the coder starts it with `Re <the review's link>:`). A qa verdict or a command to a bot is no answer. The coder fixes
  a valid point, replies `Fixed in <sha>: …` and resolves the thread. A point it declines
  gets the evidence in a reply, and the coder resolves that thread too. Only a question for
  the repository owner stays open, and nothing waits on it.
- **Follow-ups become work.** The coder, qa and reviewer list work they find outside their
  task in their report's `follow_ups`; the task keeps the list. At the end of a `do` run that
  leaves an entry undecided, one `followups` box drafts a task for each, adds it to a task not
  started yet, or skips it, and the entry is marked ` --- drafted t5`, ` --- added to t3` or
  ` --- skipped: <why>`. A drafted task carries `follow_up_of`; a straight project promotes
  at most `[project] follow_ups_per_run` of them per run (default 2).
- **Threads left open.** alteos-dave-ai approves nothing while a thread is unresolved. When
  its latest review of the head says so, each open thread an agent already answered (or
  that is outdated) goes to the coder once, as `open thread <id>`: it resolves what its
  reply settled and leaves what waits on you. A round that changes no code goes from publish
  straight back to the bots, with qa and the review standing. A thread still open after that
  is yours: the task's notes name it and no ask is spent on it. Once nothing is open, the
  bot gets one more ask, even past the per-head cap.
- **Signed replies.** The agents and you post as the same GitHub login. Every agent reply
  ends with `— <login>-<agent> <!-- claude-graph:agent -->`, the agent being `dev` (the
  coder), `qa`, `reviewer`, `architect` or `pm`, for example `— ramalteos-dev`. A comment from that login
  without the marker counts as yours and reopens the thread. A bot's follow-up to an agent's
  reply does not, for example CodeRabbit's "Understood, I'll leave this for human review".
- **Usage limits.** A bot that hits its usage limit is not asked again until the reset it
  names (five hours when it names none). Until then a human approval of the PR lets the
  task through.
- **Asking again.** `claude-graph run --resume <id> --review`, or the dashboard's
  **review again**, asks once more.

The coder
reads every review comment on it (CodeRabbit or human) before each run and fixes what is
valid; a change too large for one review becomes a stack of PRs via `gh stack`. Merge it
on GitHub, or close it; the graph never merges. With `--no-publish` the deliverable is the
local branch instead:

```sh
cd <repo>
git log main..refactor/partnership-product-read
git diff main...refactor/partnership-product-read
git merge refactor/partnership-product-read          # or cherry-pick, or branch -D to discard
abox headless . --worktree <task-id> --remove        # drop the worktree; the branch stays
```

**Slack.** With `[slack] channel = "pull-request-review"` in `claude-graph.toml`, the
reviewer posts the approved PR there itself: `<link|title>`, then the body's `## What`
bullets. It uses whatever Slack tool the box has: boxes start with the host's enabled
plugins (`CLAUDE_BOX_SEED_PLUGINS=host`, claude-graph's default for the runner), and the
claude.ai Slack connector arrives with the login like the Atlassian one. Plugin OAuth
tokens never leave the host, so a Slack plugin must be authorised in the sandbox login;
the connector needs nothing. A missing tool is noted in the review, never a failure.

Flags for `run`: `--engine container|docker|fake|auto` (default `container`),
`--runner <path>`, `--timeout <seconds per box>` (default 3600), `--no-publish`,
`--publish` (with `--resume`), `--ci-timeout <seconds>` (default 900), `--bot-timeout
<seconds>` (default 900, the wait for CodeRabbit after an approval). Environment:
`CLAUDE_BOX_SEED_PLUGINS` (default `host`: the host's enabled plugins go into every box;
`0` keeps boxes bare), `CLAUDE_GRAPH_STATE`, `CLAUDE_GRAPH_RUNNER`.

### Dashboard (`ui`)

`claude-graph ui` serves a read-only page; `claude-graph ui --actions` also lets the page
act, with a token minted per start (same model as the sandbox project's own dashboard).
Localhost only: any other `Host` header is refused, and a POST without the page's token
is refused.

Data, polled every 3 s from one `/api/state` call while the tab is visible (a hidden tab
does not poll). The page itself never calls GitHub. With `--actions`, the server checks every
5 minutes whether a task in review has had its PR merged (done) or closed (blocked), the same
check `do` and `status` run, so a merged task leaves review without waiting for a run:

- **header** — engine, login state (`ok`, `expired`, `refresh-expired`, `missing`,
  `unreadable`, `no-expiry`, `api-key`), boxes in flight, spend total and today;
- **In flight** — one card per box: role, task, model, effort, elapsed, box name;
- **Needs you** — expired login, failed / exhausted / stopped tasks (orchestrator died
  mid-run), boxes silent for over 20 minutes;
- **Waiting on you** — every unanswered question of an active project, grouped by project
  (hidden when there are none). With `--actions`, type a one-line answer and Save: a running
  project driver reads it at its next task boundary, otherwise `claude-graph do --resume
  --project <slug>` is started. Without `--actions` the row shows `claude-graph answer`;
- **Tasks** — a board by status (`running`, `stopped`, `failed`, `exhausted`, `done`);
  each card shows the pipeline strip with the live node, iteration, cost, branch, the PR
  with its CI state, commits ahead of base with a diffstat, QA and review verdicts, the
  next action;
- **Pull requests** — every task's PR: link, CI state, review verdict, task status;
- **Activity** — every box run across tasks, newest first; **Logs** — every log file;
- **Roles and spend** — per role: model, runs, share of reports that parsed, average
  duration, cost; **Engine** — `abox ps`; **Config** — defaults and state dir.

The drawer opens a task document (request, spec, acceptance criteria, plan, coder
summary, QA report, review notes, step table), a live log tail (rendered or raw,
following), or the branch diff (`git log` + `git diff base...branch` on the host).
Browser notifications on task completion once you click "notify me".

Actions (`--actions` only; destructive ones ask you to type the task id):

| action | what it runs |
| --- | --- |
| new task | `claude-graph run <repo> "<request>" [--task-id] [--max-iterations]` as a detached process |
| resume | `claude-graph run <repo> --resume <task-id>` |
| review again | `claude-graph run <repo> --resume <task-id> --review`: asks the review bots about the PR's head again |
| answer | saves an answer to a project question; a running driver reads it, else `claude-graph do --resume --project <slug>` starts |
| cancel | SIGTERM to the orchestrator (it stops its box and closes the record, exit 130) |
| stop box | `abox stop <box>` (the graph records a failed step and continues) |
| drop worktree | `abox headless <repo> --worktree <id> --remove` (branch stays) |
| delete | removes the task's snapshot, logs and checkpoints; branch and worktree stay. Refused while the orchestrator is alive; a box record left open by a dead one gets `abox stop` (best effort, failures reported) before it is cleared |
| purge finished | delete for every task that is not running; reports any box it could not stop |

`claude-graph ui --port 9000` picks another port.

### Per-role model and effort

`<repo>/claude-graph.toml` (or `~/.config/claude-graph/config.toml`):

```toml
[models]
coder = "sonnet"      # override per role
[efforts]
qa = "low"            # default for every role: xhigh
[slack]
channel = "pull-request-review"   # the reviewer announces an approved PR here
[review]
bots = ["alteos-dave-ai"]   # asked `@<bot> review` after an approval; [] asks nobody
asks = 3                    # asks per PR head
[project]
start = "gated"       # `do` projects wait for `promote`; default: straight
follow_ups_per_run = 2   # drafted follow-ups a straight project promotes per run
```

Defaults: every role on `opus` at effort `xhigh`. Values are Claude Code `--model` /
`--effort` arguments.

## How a step works

1. The graph node asks the runner for a box: role, task id, attempt number, repo.
2. The orchestrator writes the role's system prompt (`claude_graph/roles/<role>.md` +
   `_rules.md` + `_standards.md`: SRP, DRY, KISS, YAGNI, 2026 practice, security, checkable
   by rule name) and the brief built from state (request, plan, prior QA/review notes) to
   files, then runs `abox headless <repo> --worktree <task-id> --name graph-<task>-<role>-<n> …`.
   `abox` creates the worktree in-container on the first call and reuses it after.
3. The box's stream-json goes to `<state>/logs/<task-id>/<nn>-<role>.log`. The final
   `result` event's text is the role's answer; its last fenced `json` block is the report.
4. The node parses the report and updates state. Unparseable reports take the conservative
   value: QA → fail, reviewer → changes, architect → raw text as the plan.
5. After the coder, `publish` (host side, `git push` and `gh`) pushes the branch, keeps one
   draft PR per task, and records the PR's checks as `ci_status` (`pass`, `fail`, `none`,
   `timeout`) plus a per-check summary that QA and the reviewer read. The PR's title and
   body come from the coder's report: a commit-style subject in the repo's commitlint
   convention and a short checklist body (the repo's PR template when it has one); both
   are updated after every coder run. The host adds the rest of the body from state and
   rewrites it after every publish and every qa verdict, so it never goes stale: a
   `## Blocked on` section first (failing or pending checks, criteria qa found unmet, gone
   when nothing is), and the acceptance criteria as a checklist, ticked where qa's report
   gives evidence (`criteria: [{"n", "met", "evidence"}]`).

Report contract:

| role | block |
| --- | --- |
| pm | `{"spec": "…", "acceptance_criteria": ["…"], "slug": "…"}` |
| architect | `{"plan": "…"}` |
| coder | `{"summary": "…", "pr_title": "…", "pr_body": "…", "risk": "low\|medium\|high", "follow_ups": ["…"]}` |
| qa | `{"passed": true \| false, "report": "…", "criteria": [{"n": 1, "met": true, "evidence": "…"}], "follow_ups": ["…"]}` |
| reviewer | `{"verdict": "approve" \| "changes" \| "redesign", "notes": "…", "risk": "…", "follow_ups": ["…"]}` |

Project roles run without a worktree: `planner` reports `{"project", "objective", "tasks"}`,
`fold` `{"tasks"}` (the plan with the answers folded in), `followups` `{"decisions"}`. `risk`,
`follow_ups` and `criteria` are optional.

State lives in `~/Library/Application Support/claude-graph/` (override with
`CLAUDE_GRAPH_STATE`): `checkpoints.sqlite` (LangGraph checkpoints, one thread per task),
`logs/<task-id>/`, `tasks/<task-id>.json` (final state).

## Tests

```sh
make test                   # ruff check + format check + pytest + sandbox pointer is published
.venv/bin/pytest -q         # the suite alone: a scripted fake runner + a fake abox
```

The suite passes on macOS and Linux, Python 3.12 or newer. Dependencies are pinned in `requirements.lock` (a pip constraints file); after changing
them in `pyproject.toml`, run `make lock` and commit the result.

The bash side of the seam is tested in the sandbox repo: `bash tests/headless.test.sh` there,
against its `fake` engine. With the submodule checked out, `tests/test_boxes.py` also drives
the real runner under that fake engine and checks the Python side reads its output (skipped
without the submodule).

## Troubleshooting

- **Boxes hang at "Checking connectivity" / endless API retries** on Apple `container`:
  the host's IP forwarding was switched off (a VPN client does this on connect and does
  not restore it). `abox` re-enables it and may ask for `sudo` once.
- **`CLAUDE_BOX_ENGINE=container but the 'container' CLI is not on PATH`**: `brew install --cask container`.
- **Image build fails with `corepack: not found`**: an old sandbox Dockerfile; update the
  submodule (`git submodule update --remote sandbox`) and build again.
- **`runner not found`**: `git submodule update --init`, or pass `--runner <path to abox>`.
- **`Repository not found` cloning a private copy**: git asks the macOS Keychain, which may hold
  another GitHub login. `gh auth switch -u <owner>` and `gh auth setup-git`, then clone again.
- **A task's first box fails with an auth error**: log in once in a box ([Getting started, step 3](#3-log-in-to-claude-once-inside-a-box)).
- **Stale box name already running**: `abox ps`, then `abox stop <box>`;
  a crashed orchestrator can leave a box behind, and `--resume` reuses the next attempt
  number, not the same name.
- **`sandbox runner … is too old`**: the runner found first (see the lookup order above)
  predates the `headless` command. Pull it, or pass `--runner sandbox/abox`.
- **Task fails right after the coder with `ci: error`**: the push or `gh pr create` failed;
  the summary holds git's or gh's message. Usual causes: no `origin`, no push rights, `gh`
  not logged in. `--no-publish` runs the task without GitHub.
- **The reviewer could not approve on GitHub**: expected. The forwarded token is the PR
  author's, and GitHub refuses approving your own PR, so the review is a comment and the
  verdict lives in the graph.
