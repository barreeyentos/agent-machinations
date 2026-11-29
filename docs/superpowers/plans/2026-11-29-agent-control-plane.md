# Agent Control Plane Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A launchd daemon (`machd`) and CLI (`mach`) that dispatch scoped tasks to `claude`, `codex` and `agy` headlessly, verify each result by script, get a cross-vendor review, and stop at a PR for the human.

**Architecture:** One Python process owns a SQLite queue. Each task phase (work, verify, review) runs as a blocking job in a thread pool; the main loop only reaps finished jobs and writes state transitions. Vendors sit behind one adapter interface, so tests drive the whole pipeline with fake CLI executables.

**Tech Stack:** Python 3.14 (`/opt/homebrew/bin/python3`), standard library only (`sqlite3`, `tomllib`, `subprocess`, `concurrent.futures`, `unittest`), git, `gh`, launchd.

**Spec:** `docs/superpowers/specs/2026-11-29-agent-control-plane-design.md`

## Global Constraints

- Standard library only. No third-party imports, no `pip install`.
- Every subprocess is started with an argv list. The only shell string allowed is the human-authored verify command, run as `["/bin/sh", "-c", cmd]`.
- Every subprocess gets the scrubbed environment from `scrubbed_env()`, never `os.environ` directly.
- Never pass `--dangerously-skip-permissions`, `--dangerously-bypass-approvals-and-sandbox`, or any equivalent.
- Never `--continue`, `--resume` or `-c` a prior agent session.
- Nothing in this codebase runs `git merge`, `git rebase`, or pushes to a default branch.
- State lives under `cfg.home` (default `~/.machinations/`); tests use a temp dir.
- Tests: `python3 -m unittest discover -s tests -v`. Tests never call a real agent CLI or the network.
- Do not run `git commit`. The coordinator commits after each wave.
- Attempt limit 3. Review wait limit 86400 s. These are config defaults, not literals scattered in code.

## Review Focus

1. A verify command or agent that prints megabytes: output is captured to a file and only the last `failure_cap_chars` are kept in the database. (Task 4)
2. A worker that exits 0 but changed nothing, or wrote no `HANDOFF.md`: counted as a failed attempt with reason `no changes produced`; a missing handoff is tolerated. (Tasks 4, 6)
3. A reviewer whose output is not a parseable verdict: not an attempt; the review is re-run up to 2 times, then the task escalates with reason `reviewer output unparseable`. (Tasks 4, 6)
4. A registered repo whose path is missing or whose default branch does not exist: that task escalates with the git error as the reason and the daemon keeps running. (Tasks 4, 6)
5. A vendor binary that is missing or crashes without a rate-limit signal: a failed attempt, never an unhandled exception in the loop. A second `machd` started against the same home exits with a clear message. (Tasks 3, 6)

## Waves

Tasks in a wave touch disjoint files and run in parallel. Every interface a later task needs is pinned below, so no task reads another task's code.

| Wave | Tasks |
|------|-------|
| 1 | Task 1 |
| 2 | Tasks 2, 3, 4, 5 |
| 3 | Task 6, Task 7 |
| 4 | Task 8 |

---

### Task 1: Model, store and config

**Files:**
- Create: `machinations/__init__.py`, `machinations/model.py`, `machinations/store.py`, `machinations/config.py`, `config.example.toml`, `.gitignore`
- Test: `tests/__init__.py`, `tests/test_store.py`, `tests/test_config.py`

**Interfaces — Produces:**

```python
# model.py
class State(StrEnum):
    AWAITING_APPROVAL; QUEUED; RUNNING; VERIFYING; REVIEWING
    AWAITING_HUMAN; DONE; ESCALATED; CANCELLED      # values are the lowercase names

TRANSITIONS: dict[State, frozenset[State]] = {
    AWAITING_APPROVAL: {QUEUED, CANCELLED},
    QUEUED:            {RUNNING, ESCALATED, CANCELLED},
    RUNNING:           {VERIFYING, REVIEWING, QUEUED, ESCALATED, CANCELLED},
    VERIFYING:         {REVIEWING, QUEUED, ESCALATED, CANCELLED},
    REVIEWING:         {AWAITING_HUMAN, QUEUED, ESCALATED, CANCELLED},
    AWAITING_HUMAN:    {DONE, QUEUED, CANCELLED},
    ESCALATED:         {QUEUED, CANCELLED},
    DONE: {}, CANCELLED: {},
}
class InvalidTransition(Exception): ...

@dataclass(frozen=True)
class Task:
    id: int; repo: str; cls: str; title: str; statement: str; acceptance: str
    verify_cmd: str | None; state: State; attempts: int; ladder_step: int
    review_retries: int; pinned_vendor: str | None; author_vendor: str | None
    branch: str | None; worktree: str | None; summary: str; last_failure: str
    pr_url: str | None; state_since: float; created: float

@dataclass(frozen=True)
class Run:
    id: int; task_id: int; kind: str      # 'work' | 'review' | 'compress'
    attempt: int; vendor: str; model: str; effort: str; pid: int | None
    started: float; ended: float | None; exit_code: int | None
    outcome: str | None; tokens: int | None
```

A retry returns a task to `QUEUED` rather than straight to `RUNNING`, so the router picks again.

```python
# store.py
class Store:
    def __init__(self, path: Path)                      # WAL mode, creates schema
    def add_task(self, *, repo, cls, title, statement, acceptance,
                 verify_cmd, pinned_vendor=None, needs_approval=False) -> Task
    def get(self, task_id: int) -> Task                 # KeyError if absent
    def list(self, states: Iterable[State] | None = None) -> list[Task]   # oldest first
    def transition(self, task_id: int, to: State, *, reason: str, **fields) -> Task
    def update(self, task_id: int, **fields) -> Task    # no state change
    def start_run(self, task_id, kind, attempt, vendor, model, effort) -> int
    def set_run_pid(self, run_id: int, pid: int) -> None
    def finish_run(self, run_id, *, exit_code, outcome, tokens=None) -> None
    def open_runs(self) -> list[Run]                    # ended IS NULL
    def runs_since(self, vendor: str, since: float) -> int
    def set_cooldown(self, vendor: str, until: float, reason: str) -> None
    def cooldown_until(self, vendor: str) -> float | None
    def ledger(self, *, since: float | None = None, task_id: int | None = None) -> list[dict]
```

`transition` validates against `TRANSITIONS`, updates `state`, `state_since` and any `fields`, and inserts a ledger row (`ts, task_id, from_state, to_state, reason`) in the same transaction. `finish_run` and `set_cooldown` also write ledger rows. A `Store` is used from several threads: open one connection per call or guard one connection with a lock.

```python
# config.py
@dataclass(frozen=True)
class Rung: vendor: str; model: str; effort: str
@dataclass(frozen=True)
class RepoCfg: name: str; path: Path; default_branch: str; verify: dict[str, str]
               writable_caches: list[Path]; notes: str
@dataclass(frozen=True)
class VendorCfg: bin: str; max_concurrent: int; max_runs_per_window: int
                 window_seconds: int; reserve_fraction: float
@dataclass(frozen=True)
class Config:
    home: Path; repos: dict[str, RepoCfg]; vendors: dict[str, VendorCfg]
    routing: dict[str, list[Rung]]          # must contain 'review' and 'compress'
    risky_classes: frozenset[str]; review_only_classes: frozenset[str]
    env_allow: list[str]
    max_attempts: int = 3; max_review_retries: int = 2; max_workers: int = 3
    review_wait_limit_s: int = 86400; worker_timeout_s: int = 3600
    verify_timeout_s: int = 900; summary_cap_chars: int = 4000
    failure_cap_chars: int = 6000; tick_seconds: int = 30
def load_config(path: Path) -> Config       # ConfigError on a missing 'review'/'compress'
                                            # route or a rung naming an unknown vendor
def default_config_path() -> Path           # $MACH_CONFIG or ~/.machinations/config.toml
```

`config.example.toml` has all three vendors, classes `feature`, `bugfix`, `docs`, `research`, `reflect`, `review`, `compress`, `risky_classes = ["infra"]`, `review_only_classes = ["docs", "research"]`, and `env_allow = ["PATH", "HOME", "USER", "LANG", "TMPDIR", "SHELL"]`. Routing lists are cheapest first; leave model names as the builder of Task 3 confirms them.

- [ ] **Step 1: Write failing tests** in `tests/test_store.py`:

```python
def test_risky_task_starts_awaiting_approval(self):
    t = self.store.add_task(**ARGS, needs_approval=True)
    self.assertEqual(t.state, State.AWAITING_APPROVAL)

def test_invalid_transition_raises_and_changes_nothing(self):
    t = self.store.add_task(**ARGS)
    with self.assertRaises(InvalidTransition):
        self.store.transition(t.id, State.DONE, reason="x")
    self.assertEqual(self.store.get(t.id).state, State.QUEUED)
    self.assertEqual(len(self.store.ledger(task_id=t.id)), 1)   # the add only

def test_transition_writes_ledger_and_fields(self):
    t = self.store.add_task(**ARGS)
    t = self.store.transition(t.id, State.RUNNING, reason="dispatch", attempts=1, author_vendor="codex")
    self.assertEqual((t.attempts, t.author_vendor), (1, "codex"))
    self.assertEqual(self.store.ledger(task_id=t.id)[-1]["to_state"], "running")

def test_every_state_has_a_transitions_entry(self): ...
def test_runs_since_counts_only_that_vendor_in_window(self): ...
def test_cooldown_roundtrip(self): ...
def test_reopen_same_file_keeps_tasks(self): ...
def test_concurrent_transitions_from_threads_do_not_corrupt(self): ...   # 8 threads, 50 tasks
```

and `tests/test_config.py`: example file loads; missing `review` route raises `ConfigError`; a rung with an unknown vendor raises `ConfigError`.

- [ ] **Step 2: Run** `python3 -m unittest discover -s tests -v` — expect import failures.
- [ ] **Step 3: Implement** the three modules and the example config.
- [ ] **Step 4: Run** the tests — expect all pass.

---

### Task 2: Router and quota

**Files:**
- Create: `machinations/router.py`
- Test: `tests/test_router.py`

**Interfaces — Consumes:** `Task`, `Store.runs_since`, `Store.cooldown_until`, `Config`, `Rung`, `VendorCfg` (Task 1).

**Produces:**

```python
def available(vendor: str, store: Store, cfg: Config, now: float, running: Counter[str]) -> bool
def pick_worker(task: Task, store, cfg, now, running) -> Rung | None
def pick_reviewer(task: Task, store, cfg, now, running) -> Rung | None
def pick_compressor(store, cfg, now, running) -> Rung | None
```

Rules:
- `available` is false when the vendor is in cooldown (`cooldown_until > now`), when `running[vendor] >= max_concurrent`, or when `runs_since(vendor, now - window_seconds) >= floor(max_runs_per_window * (1 - reserve_fraction))`.
- `pick_worker`: ladder is `cfg.routing[task.cls]`. Start at index `min(task.ladder_step, len(ladder) - 1)`. Return the first available rung at or after that index, then the first available before it; `None` if none. If `task.pinned_vendor` is set and `task.attempts == 0`, consider only rungs of that vendor.
- `pick_reviewer`: first available rung in `cfg.routing['review']` whose vendor differs from `task.author_vendor`. Never returns the author's vendor.
- `pick_compressor`: first available rung in `cfg.routing['compress']`.

- [ ] **Step 1: Write failing tests:** cooldown blocks; concurrency cap blocks; reserve fraction (`max_runs_per_window=10, reserve_fraction=0.2` blocks at 8 runs); ladder step past the end clamps to the last rung; an unavailable rung falls through to the next and then wraps to an earlier one; pinned vendor honoured only at `attempts == 0`; reviewer never equals `author_vendor` even when it is the only available vendor (returns `None`); unknown class raises `KeyError`.
- [ ] **Step 2: Run** — expect failures.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** — expect pass.

---

### Task 3: Vendor adapters and fake CLIs

**Files:**
- Create: `machinations/adapters/__init__.py`, `base.py`, `claude.py`, `codex.py`, `agy.py`
- Create: `tests/fakes/fake_agent.py` (one executable script used as all three vendors)
- Create: `docs/adapters.md` (what was confirmed about each CLI, and how)
- Test: `tests/test_adapters.py`

**Interfaces — Consumes:** `Config.env_allow`, `VendorCfg.bin`.

**Produces:**

```python
# adapters/base.py
@dataclass(frozen=True)
class RunSpec:
    vendor: str; model: str; effort: str; prompt: str; cwd: Path
    writable: list[Path]; read_only: bool; timeout_s: int
    schema: dict | None; log_path: Path          # stdout -> log_path + '.out', stderr -> '.err'
@dataclass(frozen=True)
class RunResult:
    exit_code: int; final_message: str; tokens: int | None
    rate_limited: bool; reset_at: float | None; timed_out: bool
class Adapter(Protocol):
    name: str
    def argv(self, spec: RunSpec, bin: str) -> list[str]
    def parse(self, exit_code: int, stdout: str, stderr: str) -> RunResult
def get_adapter(vendor: str) -> Adapter                      # KeyError if unknown
def scrubbed_env(allow: list[str], base: Mapping[str, str] | None = None) -> dict[str, str]
def run(spec: RunSpec, bin: str, env: dict[str, str],
        on_start: Callable[[int], None] | None = None) -> RunResult
def kill(pid: int) -> None                                   # SIGTERM to the process group
```

`run` blocks. It starts the process with `start_new_session=True`, the prompt on stdin where the CLI accepts it (otherwise as one argv element), calls `on_start(pid)`, enforces `timeout_s` by killing the process group, and never raises for a failing child: a missing binary returns `RunResult(exit_code=127, ...)`.

Per-vendor requirements, each confirmed from the tool's `--help` and recorded in `docs/adapters.md`:
- Work runs may write only `spec.cwd` and `spec.writable`, with network allowed. Starting points: `claude -p --output-format json --permission-mode acceptEdits` plus an `--allowedTools` list; `codex exec --json -s workspace-write -C <cwd> --add-dir <p> -c sandbox_workspace_write.network_access=true`; `agy -p --output-format json --sandbox --mode auto --add-dir <p> --print-timeout <s>`.
- Review runs (`read_only=True`) must not be able to write: `--permission-mode plan`, `-s read-only`, `--mode plan`.
- `spec.schema` is passed through each CLI's structured-output flag where one exists.
- `parse` sets `rate_limited` from the vendor's quota/rate-limit wording in stdout or stderr and `reset_at` when a reset time is given.

`fake_agent.py` reads a behaviour from `$FAKE_AGENT_SCRIPT` (a JSON file: a list consumed one entry per invocation, each `{"exit": int, "stdout": str, "stderr": str, "write": {relpath: content}, "sleep": float}`), applies `write` under its cwd, and persists its position beside the script file. Because the fake needs that variable, tests add `FAKE_AGENT_SCRIPT` to `env_allow`.

- [ ] **Step 1: Write failing tests:**

```python
def test_scrubbed_env_drops_unlisted(self):
    env = scrubbed_env(["PATH"], {"PATH": "/bin", "ANTHROPIC_API_KEY": "s", "GH_TOKEN": "t"})
    self.assertEqual(env, {"PATH": "/bin"})

def test_no_adapter_emits_a_bypass_flag(self):
    for v in ("claude", "codex", "agy"):
        for ro in (False, True):
            argv = get_adapter(v).argv(spec(vendor=v, read_only=ro), v)
            self.assertFalse([a for a in argv if "dangerously" in a or a in ("--continue", "--resume", "-c", "-r")])

def test_prompt_is_one_argv_element_or_stdin(self): ...     # prompt "x; rm -rf ~ $(id)" never split
def test_missing_binary_returns_127(self): ...
def test_timeout_kills_process_group_and_sets_timed_out(self): ...
def test_rate_limit_output_sets_flag(self): ...             # one recorded sample per vendor
def test_on_start_receives_pid(self): ...
def test_fake_agent_writes_files_and_advances(self): ...
```

- [ ] **Step 2: Run** — expect failures.
- [ ] **Step 3: Implement.** Read each CLI's `--help` (and subcommand help) first. Do not run a real agent prompt.
- [ ] **Step 4: Run** — expect pass.

---

### Task 4: Briefs, verifier and git operations

**Files:**
- Create: `machinations/briefs.py`, `machinations/verifier.py`, `machinations/gitops.py`, `templates/work_brief.md`, `templates/review_brief.md`, `templates/practices.md`
- Test: `tests/test_briefs.py`, `tests/test_verifier.py`, `tests/test_gitops.py`

**Interfaces — Consumes:** `Task`, `RepoCfg`, `Config` (Task 1).

**Produces:**

```python
# briefs.py
VERDICT_SCHEMA: dict      # {"verdict": "approve" | "changes", "reasons": [str]}
def truncate_tail(text: str, cap: int) -> str                 # keeps the last `cap` chars, marks the cut
def build_work_brief(task: Task, repo: RepoCfg, cfg: Config) -> str
def build_review_brief(task: Task, diff: str, verify_output: str, cfg: Config) -> str
def build_compress_brief(summary: str, cap: int) -> str
def parse_verdict(text: str) -> tuple[bool, list[str]]        # ValueError if unparseable
def read_handoff(worktree: Path) -> str                       # '' if missing
def fold_summary(summary: str, handoff: str, attempt: int) -> str
def resolve_verify(task: Task, repo: RepoCfg) -> str | None   # '@name' -> repo.verify[name]

# verifier.py
@dataclass(frozen=True)
class VerifyResult: passed: bool; output: str; timed_out: bool
def run_verify(cmd: str, cwd: Path, env: dict[str, str], timeout_s: int,
               cap: int, log_path: Path) -> VerifyResult

# gitops.py
class GitError(Exception): ...
def create_worktree(repo: RepoCfg, task_id: int, attempt: int, home: Path) -> tuple[Path, str]
def has_changes(worktree: Path, base: str) -> bool
def diff(worktree: Path, base: str) -> str
def commit_all(worktree: Path, message: str) -> None
def push_and_pr(worktree: Path, branch: str, title: str, body: str) -> str | None
def pr_merged(repo_path: Path, pr_url: str) -> bool
def remove_worktree(repo_path: Path, worktree: Path) -> None
```

Rules:
- The work brief contains, in order: task statement, acceptance criteria, verify command, `templates/practices.md`, repo notes, rolling summary, and (when `task.last_failure` is non-empty) the last failure under a heading. It ends with the handoff contract: write `HANDOFF.md` at the worktree root with exactly three headings, `## Changed`, `## Verified`, `## Unresolved`, each under 10 lines.
- `templates/practices.md` is a vendor-neutral rendering, under 40 lines, of these pstack rules: write the failing test first; prove the change with a command and paste its output; fix root causes, not symptoms; work in small verifiable units; do not weaken or delete a test to make it pass; do not edit the verify command or CI config.
- `parse_verdict` accepts a bare JSON object or one inside a fenced block or a vendor JSON envelope's result string.
- `fold_summary` appends `### Attempt N` plus the handoff. It does not truncate; the daemon decides when to compress.
- `run_verify` runs `["/bin/sh", "-c", cmd]`, streams output to `log_path`, returns only the last `cap` characters, and kills the process group on timeout.
- `create_worktree` puts the worktree at `home/worktrees/<repo>/<task_id>-a<attempt>` on branch `mach/<task_id>-a<attempt>`, based on `origin/<default_branch>` after a fetch when a remote named `origin` exists, else on the local default branch. Any git failure raises `GitError` with git's stderr.
- `commit_all` stages everything except `HANDOFF.md` and commits with a fixed author identity `machinations <machinations@localhost>`; it is a no-op when nothing is staged.
- `push_and_pr` returns `None` when the repo has no `origin`. It pushes only `branch`, and refuses (raises `GitError`) if `branch` equals the default branch.

- [ ] **Step 1: Write failing tests.** Briefs: brief contains statement, verify command and practices; failure section only when `last_failure` is set; `truncate_tail("a"*10_000, 100)` ends with the last 100 chars; `parse_verdict` on bare JSON, fenced JSON, and envelope; `parse_verdict("looks good")` raises `ValueError`; `read_handoff` on a missing file returns `''`; `resolve_verify` maps `@test` and returns `None` for `None`. Verifier: pass, fail, timeout kills a `sleep 60`, and a command printing 5 MB returns `len(output) <= cap + 100` with the full output in the log file. Gitops (against a temp repo created in `setUp`): worktree is created on the expected branch; a missing repo path raises `GitError`; a missing default branch raises `GitError`; `has_changes` false on a fresh worktree and true after an uncommitted edit and after a commit; `commit_all` leaves `HANDOFF.md` out; `push_and_pr` returns `None` with no remote and raises when asked to push the default branch.
- [ ] **Step 2: Run** — expect failures.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** — expect pass.

---

### Task 5: The `mach` CLI

**Files:**
- Create: `machinations/cli.py`, `bin/mach`
- Test: `tests/test_cli.py`

**Interfaces — Consumes:** `Store`, `State`, `load_config`, `default_config_path` (Task 1).

**Produces:** `def main(argv: list[str] | None = None) -> int`, and `bin/mach`, a three-line launcher that puts the repo root on `sys.path` and calls `main`. Also `def wake(cfg: Config) -> None`, which touches `cfg.home / "wake"`, and `PAUSE_FILE = "PAUSE"`, `KILL_FILE = "KILL"`.

Commands:

| Command | Effect |
|---------|--------|
| `mach add --repo R --class C --title T [--statement S \| --file F] [--accept A] [--verify CMD] [--vendor V]` | Rejects an unknown repo, class or vendor. Rejects a missing `--verify` unless `C` is in `review_only_classes`. Sets `needs_approval` when `C` is in `risky_classes`. Prints the task id. Calls `wake`. |
| `mach list [--state S] [--all]` | One line per task: id, state, class, repo, attempts, title. Hides `done` and `cancelled` without `--all`. |
| `mach show ID` | Task fields, its runs and its ledger. |
| `mach approve ID` | `awaiting_approval -> queued`. |
| `mach reject ID` / `mach cancel ID` | `-> cancelled`. |
| `mach retry ID [--rebase]` | `escalated -> queued`, resetting `attempts` and `review_retries` to 0. With `--rebase`, also from `awaiting_human`, appending the note `previous branch <branch> went stale; redo on the current base` to `last_failure`. |
| `mach done ID` | `awaiting_human -> done`, for repos with no remote. |
| `mach pause [--kill]` / `mach resume` | Creates or removes the `PAUSE` file; `--kill` also creates `KILL`. |
| `mach status` | Counts by state, cooldowns, runs in the current window per vendor, paused or not. |

An invalid transition prints the current state and returns exit code 2; it never shows a traceback.

- [ ] **Step 1: Write failing tests** calling `main([...])` with `MACH_CONFIG` pointing at a temp config: add without `--verify` for class `feature` returns 2 and adds nothing; add for class `docs` without `--verify` succeeds; add for class `infra` lands in `awaiting_approval`; unknown repo returns 2; `approve` then `list` shows `queued`; `retry` on a `queued` task returns 2; `retry` on an escalated task resets attempts; `pause --kill` creates both files and `resume` removes both; `add` touches the wake file.
- [ ] **Step 2: Run** — expect failures.
- [ ] **Step 3: Implement** with `argparse`.
- [ ] **Step 4: Run** — expect pass.

---

### Task 6: The daemon

**Files:**
- Create: `machinations/daemon.py`, `bin/machd`
- Test: `tests/test_daemon.py`, `tests/helpers.py`

**Interfaces — Consumes:** everything produced by Tasks 1 to 5, with the exact signatures above.

**Produces:**

```python
class Daemon:
    def __init__(self, cfg: Config, store: Store, clock: Callable[[], float] = time.time)
    def tick(self) -> None            # one pass; never raises for a single task's failure
    def drain(self, timeout: float = 30) -> None   # wait for in-flight jobs, then tick; for tests
    def run_forever(self) -> None     # lock, recover, loop: tick, sleep until tick_seconds or wake file changes
def main() -> int
```

Behaviour:
- **Lock.** `run_forever` takes an exclusive `fcntl.flock` on `home/machd.lock`; if it is held, print `machd is already running` and return 1.
- **Recovery, once at start.** Every open run is finished with outcome `orphaned`. A task in `running` or `verifying` goes to `queued` with `last_failure="daemon restarted mid-run"`; its attempt already counted. A task in `reviewing` stays there and gets a new review.
- **Pause and kill.** If `PAUSE` exists, do not start new jobs; keep reaping. If `KILL` exists, call `adapters.kill` on the pid of every open run, then delete `KILL`.
- **Dispatch** (`queued`, oldest first, while in-flight jobs < `max_workers`): `pick_worker`; if `None`, leave it queued. Otherwise transition to `running` with `attempts + 1` and `author_vendor`, then submit the work job.
- **Work job** (in a thread): `create_worktree`, `build_work_brief`, `adapters.run`. Then, on the main thread when reaped:
  - `rate_limited`: `set_cooldown(vendor, reset_at or now + 900)`; back to `queued` with `attempts - 1`; ladder unchanged.
  - Non-zero exit, timeout, or `has_changes` false: failed attempt (see below) with the reason and the tail of the output.
  - Otherwise: `commit_all`, fold the handoff into the summary (compress with `pick_compressor` if over `summary_cap_chars`, falling back to `truncate_tail` when no compressor is available or it fails), then go to `verifying`, or straight to `reviewing` when the class is review-only.
- **Verify job:** `run_verify(resolve_verify(...))` in the worktree. Pass goes to `reviewing`; fail is a failed attempt with the output tail.
- **Review job** (for each `reviewing` task with no review in flight): `pick_reviewer`; if `None`, wait, and escalate with reason `no reviewer available for 24h` once `now - state_since > review_wait_limit_s`. The run is `read_only` with `schema=VERDICT_SCHEMA`.
  - Rate-limited: cooldown, stay in `reviewing`.
  - Unparseable verdict or non-zero exit: `review_retries + 1`; past `max_review_retries`, escalate with reason `reviewer output unparseable`.
  - `changes`: failed attempt with the reasons as `last_failure`.
  - `approve`: `push_and_pr`; go to `awaiting_human` with `pr_url` (may be `None`).
- **Failed attempt:** if `attempts >= max_attempts`, go to `escalated`; else go to `queued` with `ladder_step + 1` and `last_failure` set to `truncate_tail(reason, failure_cap_chars)`.
- **Merge check:** at most once every 10 minutes per task, `pr_merged` for `awaiting_human` tasks with a `pr_url`; merged goes to `done` and `remove_worktree`.
- **Isolation:** a `GitError` or any exception while handling one task escalates that task with the error text and the loop continues.
- Every run is recorded with `start_run` / `set_run_pid` / `finish_run`. The `running` counter passed to the router is built from in-flight jobs.

`tests/helpers.py` provides `make_env(tmp) -> (cfg, store, repo_path)`: a temp git repo with one commit, a config whose three vendors all point at `tests/fakes/fake_agent.py` with per-vendor script files, and `script(vendor, entries)` to set a vendor's behaviour. A work entry writes a file plus `HANDOFF.md`; a review entry prints a verdict JSON.

- [ ] **Step 1: Write failing tests,** each driving `tick()`/`drain()` and asserting on `store.get(id)` and the ledger:

```python
def test_happy_path_reaches_awaiting_human(self): ...        # states seen in order; reviewer vendor != author
def test_verify_failure_retries_one_rung_up_with_failure_in_brief(self): ...
def test_three_failures_escalate(self): ...
def test_changes_requested_counts_as_attempt(self): ...
def test_rate_limit_sets_cooldown_and_is_not_an_attempt(self): ...   # attempts unchanged, other vendor used next
def test_reviewer_never_same_vendor_waits_then_escalates_after_limit(self): ...  # advance fake clock 86401 s
def test_unparseable_verdict_retries_twice_then_escalates(self): ...
def test_no_changes_is_a_failed_attempt(self): ...
def test_missing_handoff_is_tolerated(self): ...
def test_review_only_class_skips_verify(self): ...
def test_awaiting_approval_is_not_dispatched(self): ...
def test_pause_file_stops_dispatch(self): ...
def test_kill_file_terminates_running_worker(self): ...      # fake sleeps 30 s
def test_restart_mid_run_requeues_and_marks_run_orphaned(self): ...  # new Daemon on same store
def test_missing_repo_path_escalates_and_other_tasks_proceed(self): ...
def test_missing_vendor_binary_is_a_failed_attempt(self): ...
def test_second_daemon_refuses_lock(self): ...
def test_worker_env_has_no_unlisted_variables(self): ...     # fake dumps os.environ to a file
def test_summary_over_cap_is_compressed_or_truncated(self): ...
```

- [ ] **Step 2: Run** — expect failures.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the whole suite — expect pass, and the daemon tests finish in under 60 s.

---

### Task 7: Digest, reflect and launchd

**Files:**
- Create: `machinations/digest.py`, `machinations/reflect.py`, `launchd/com.machinations.machd.plist.tmpl`, `launchd/com.machinations.digest.plist.tmpl`, `launchd/com.machinations.reflect.plist.tmpl`, `launchd/install.sh`, `launchd/uninstall.sh`, `README.md`
- Test: `tests/test_digest.py`, `tests/test_reflect.py`, `tests/test_launchd.py`

**Interfaces — Consumes:** `Store`, `Config`, `State` (Task 1); `wake` (Task 5).

**Produces:**

```python
# digest.py
def build_digest(store: Store, cfg: Config, since: float, now: float) -> str
def main(argv=None) -> int     # writes home/digests/YYYY-MM-DD.md, then notifies
# reflect.py
def build_failure_report(store: Store, since: float) -> str
def main(argv=None) -> int     # enqueues one task; makes no model call itself
```

Rules:
- The digest has four sections: finished since `since`; waiting on the human (`awaiting_human` with PR URL or branch, and `awaiting_approval`); escalated, each with its last reason; quota per vendor (runs in window, cap, cooldown). It is built only from the store.
- The notification is `["osascript", "-e", ...]` with the digest path passed as an `on run argv` argument, never interpolated into the script text. A failing `osascript` is logged and ignored; the file is still written.
- The failure report is computed by SQL and Python only: retry rate by class and by vendor, counts of each `last_failure` first line, escalations with reasons, rate-limit events per vendor. Capped at 6000 characters.
- `reflect.main` adds one task: repo `self`, class `reflect`, statement = the report plus the instruction to propose changes to `config.example.toml` routing, `templates/`, or per-repo verify config, with evidence; verify `@test`. If no repo named `self` is registered, or the report shows no failures, it prints why and exits 0 without adding a task.
- Plists use the absolute interpreter `/opt/homebrew/bin/python3`, set `MACH_CONFIG`, and log to `~/.machinations/logs/`. `machd`: `KeepAlive` true, `RunAtLoad` true. Digest: daily at 08:00. Reflect: Mondays at 09:00.
- `install.sh` renders the templates into `~/Library/LaunchAgents/`, creates `~/.machinations/` with a copy of the example config if none exists, and runs `launchctl bootstrap gui/$UID`. It is idempotent. It does not run during tests or the build.
- `README.md`: install, register a repo, add a task, read the digest, pause and kill, and the safety model in ten lines.

- [ ] **Step 1: Write failing tests:** digest lists an escalated task with its reason and an `awaiting_human` task with its branch when `pr_url` is `None`; digest is written even when the notifier raises; failure report counts retries by vendor from a seeded ledger; `reflect.main` adds exactly one `reflect` task when failures exist and none when there are none or when `self` is unregistered; each plist template renders to a file `plistlib.loads` accepts, with no `{{` left.
- [ ] **Step 2: Run** — expect failures.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** — expect pass. Also run `sh -n launchd/install.sh launchd/uninstall.sh`.

---

### Task 8: Whole-branch review and real smoke runs

**Files:** none planned; fixes land where the defects are.

- [ ] **Step 1:** Run `python3 -m unittest discover -s tests -v` and confirm zero failures.
- [ ] **Step 2:** Review the whole tree against the spec and the Global Constraints. Grep for `shell=True`, `os.environ` outside `scrubbed_env`, `dangerously`, `--continue`, `--resume`, `git merge`, `git rebase`, and any non-stdlib import. Report each finding with file and line; fix confirmed ones with a test.
- [ ] **Step 3 (coordinator, with real CLIs):** in a scratch repo under the scratchpad, register it, add one trivial task per vendor (`--vendor`), run `Daemon.tick()` until each settles, and confirm each ends at `awaiting_human` with a branch whose verify command passes. Record the real flags and any rate-limit wording in `docs/adapters.md`.

---

## Addendum after Task 1 (binding for Tasks 2 to 8)

- Open the database as `Store(cfg.db_path)` (`cfg.home / "mach.db"`). Never invent another path.
- `Store(path, *, clock=time.time)`: the store stamps times with its own clock. Tests that use a fake clock must give the same clock to the `Store` and the `Daemon`.
- `Store.close()` exists; tests call it in teardown.
- `transition`/`update` accept only these fields: `repo, cls, title, statement, acceptance, verify_cmd, attempts, ladder_step, review_retries, pinned_vendor, author_vendor, branch, worktree, summary, last_failure, pr_url`. Anything else raises `TypeError`.
- `cooldown_until` returns the stored time even when it has passed; compare with `now`.
- `runs_since` counts runs of every kind.
- Ledger rows are dicts with keys `id, ts, kind, task_id, run_id, vendor, from_state, to_state, reason`; `kind` is `transition`, `run` or `cooldown`.
- `InvalidTransition` message: `task N: <from> -> <to> not allowed`. A missing task raises `KeyError`.
- Config TOML: `[vendors.<name>]` (`bin`, `max_concurrent`, `max_runs_per_window`, `window_seconds`, `reserve_fraction`), `[repos.<name>]` (`path`, `default_branch`, `writable_caches`, `notes`) with `[repos.<name>.verify]`, and `[routing]` with `<class> = [{ vendor, model, effort }, ...]`. See `config.example.toml` and `machinations/config.py`.

## Addendum after wave 2 (binding for Tasks 6 to 8)

- Router: `pick_worker` raises `KeyError` for an unknown class; a pinned vendor that is unavailable yields `None` (no fallback). The caller owns the `running` counter.
- Adapters: `run()` decides stdin versus argv from the adapter's `prompt_on_stdin`; `CodexAdapter.prepare(spec)` is called by `run()`. `RunResult.exit_code` is negative when the child was killed by a signal. Rate-limit detection only fires on a failed exit. `tests/fakes/fake_agent.py` appends each call's argv, stdin and cwd to `<script>.calls`.
- Briefs: `resolve_verify` raises `KeyError` for an unknown `@name` (escalate). `read_handoff` caps at 8000 chars. `parse_verdict` accepts vendor envelopes.
- Verifier: `run_verify` never raises; a command that cannot start returns `passed=False`.
- Gitops: `pr_merged` raises `GitError` when `gh` fails (treat as "not merged yet", log, try again later). `has_changes`/`diff` take any ref as `base` and ignore `HANDOFF.md`. `remove_worktree` is safe to call twice. `gh` authenticates from `HOME`; `GH_TOKEN` is not passed.
- CLI: control files `PAUSE`, `KILL` and `wake` live in `cfg.home`. `mach add` stores `@name` unresolved. `cmd_show` reads runs through the private `store._read`; Task 6 adds a public `Store.runs(task_id: int) -> list[Run]` and switches `cmd_show` to it.
- Known gap for Task 8: the claude work argv allows only read-style Bash commands, so a claude worker cannot run tests itself. The daemon's verify step still gates the result.
