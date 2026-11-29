# Agent control plane: design

Date: 2026-11-29. Status: approved by the human on 2026-11-29.

## Intent

A control plane that assigns software work to three coding agents (Claude Code, Codex, Antigravity), runs unattended for long stretches, spends tokens only when an agent is doing real work, verifies its own output, and leaves the human supervising rather than approving each step.

The human is over the loop: they set policy, read a digest, approve merges and approve changes to the system itself. They are not asked to approve individual steps.

## Goals

- Dispatch tasks to `claude`, `codex` and `agy` through their headless modes from one scripted dispatcher.
- Zero tokens while idle. Scheduling, retries, timeouts, quota tracking and verification gates are plain code.
- Small context per run. No session is ever resumed; each run starts from a brief and a rolling summary.
- Every task is verified by a scripted command before any model reviews it, and reviewed by a different vendor than the one that wrote it.
- The system improves itself from its own failure record, through changes the human approves.
- Work on any repo the human registers.

## Non-goals

- No web UI. The interface is a CLI, files, and a digest.
- No dollar accounting. All three tools are on flat subscriptions.
- No multi-machine or multi-user operation. One Mac, one user.
- No task decomposition by the daemon in the first version. A task arrives already scoped; a planning task class can produce child tasks later.

## Anti-goals

These make the system a failure even if it works:

- An agent merges to a default branch, or pushes to it, without the human.
- An LLM is used to poll, wait, or decide whether there is work.
- A run resumes a prior transcript to "save" re-explaining, growing context without bound.
- A task is marked done on the worker's say-so, without the verify command passing.
- The self-improvement job changes routing, briefs or verify commands without a human-approved PR.

## Constraints

- Python 3, standard library only. No third-party packages. (The human chose Python over Rust; zero dependencies is the supply-chain argument.)
- macOS, launchd for the service and for scheduled jobs.
- SQLite (stdlib `sqlite3`) for state, in WAL mode.
- Subscriptions: the scarce resource is each vendor's rate-limit window, not money.
- Installed and confirmed: `claude`, `codex` 0.169.0, `agy`, `git`, `gh`, `tmux`, `jq`. pstack 0.15.42 is installed for Claude Code.

## Approaches considered

1. **Scripted daemon with disposable headless runs (chosen).** A launchd service owns a SQLite queue and shells out to the three CLIs. Idle is free, state lives on disk, and context is small by construction. Cost: the daemon cannot make judgment calls, so tasks need a scoped brief and a verify command up front.
2. **A long-lived orchestrator agent session** that delegates to the other CLIs and compacts itself. Flexible, but it pays tokens to wait and to decide, and its context is the thing being managed. This works against the cost goal.
3. **Vendor-native scheduling** (Claude routines, Codex cloud tasks, Antigravity remote agents), stitched together. Little to build, but three separate control surfaces, no shared queue or ledger, and no cross-vendor verification gate.

The human approved approach 1.

## Design

### Components

- `machd` — the daemon. One process, one loop: claim runnable tasks, start workers up to the concurrency limit, reap finished workers, run verification, advance state. It sleeps on a timer and wakes on a queue-change signal (a touched file or `SIGUSR1` from the CLI), so enqueueing does not wait for the next tick.
- `mach` — the human's CLI: `add`, `list`, `show`, `approve`, `reject`, `retry`, `cancel`, `pause`, `resume`, `digest`, `repo add`.
- Adapters — one module per vendor behind a common interface: build the argv, run the process, parse the result into a common shape (exit status, final message, token usage where reported, rate-limit signal).
- Verifier — runs the task's verify command in the worktree with a timeout and captures output.
- Router — picks vendor, model and effort for a run.
- Ledger — an append-only table of every run and every state transition.
- Scheduled jobs — digest (daily) and reflect (weekly), as separate launchd agents.

### Task lifecycle

```
[awaiting_approval ->] queued -> running -> verifying -> reviewing -> awaiting_human -> done
              ^          |             |
              +-- retry -+-------------+
                         v
                      escalated        (also: cancelled, from any non-terminal state)
```

- `queued` to `running`: the router picks a vendor; the daemon creates a git worktree on a fresh branch and starts the worker.
- `running` to `verifying`: the worker exited. The daemon runs the verify command. No tokens.
- `verifying` to `reviewing`: verify passed. A reviewer from a different vendor than the author gets the diff, the brief and the verify output, and returns a structured verdict (approve, or request changes with reasons).
- A verify failure or a changes-requested verdict sends the task back to `running` with the failure output appended to the brief. After three attempts the task goes to `escalated`.
- `reviewing` to `awaiting_human`: the daemon pushes the branch and opens a PR with `gh`. The human merges; `mach` or a periodic `gh` check (scripted, no tokens) marks it `done`.
- Transitions are written in one SQLite transaction with the ledger row. All operations are idempotent, so a daemon crash and restart re-derives in-flight work from the table: a `running` task whose process is gone is treated as a failed attempt.

### Keeping context small

- Each run is a fresh headless invocation: no `--continue`, no `--resume`.
- The input is a brief file, built by code from: the task statement, acceptance criteria, the verify command, the repo's standing notes, the task's rolling summary, and on retries the last failure output (truncated to a fixed size, tail-biased).
- The worker's contract ends with writing `HANDOFF.md` in a fixed short format: what changed, what was verified and how, what is unresolved. The daemon folds it into the task's rolling summary, capped in size; when it exceeds the cap, a cheap-model run compresses it.
- Long work is a chain of tasks, each with its own verify command, not one long session.

### Verification

- A task without a verify command is rejected at `mach add`, unless its class is explicitly marked review-only (docs, research).
- Per-repo config names the default verify commands (test, typecheck, lint) so tasks can refer to them.
- The verify command is run by the daemon, never by trusting the worker's report.
- Workers are briefed with the pstack practices that fit a headless run: test first, prove it works with a command, fix root causes, sequence verifiable units. For Claude runs the pstack skills are available directly; for Codex and Antigravity the same rules are rendered into the brief from one shared template.
- Per-repo verification skills (pstack `create-verification-skill`) are the route for anything a single command cannot cover; the reflect job proposes them.

### Routing and quota

- A routing table in config maps task class to an ordered list of (vendor, model, effort), cheapest first. A failed attempt moves one step up the list.
- The reviewer is always from a different vendor than the author of the attempt under review.
- Each adapter detects its vendor's rate-limit or quota-exhausted response. On detection the vendor goes into cooldown until the reported reset time (or a backoff if none is reported), and its queued tasks fail over to the next entry in their list.
- Per-vendor caps on concurrent runs and on runs per rolling window keep the system from draining a subscription the human also uses interactively. A reserve fraction is configurable.

### Governance

- Agents work only in worktrees on task branches. The daemon, not the agent, pushes and opens PRs. Nothing merges to a default branch.
- Workers run with each CLI's sandbox or restricted-permission mode, never the skip-all-permissions flags. Subprocesses are started with argv lists, never shell strings, and with a scrubbed environment (an allow-list of variables).
- Kill switch: a `PAUSE` file stops new dispatch; `mach pause --kill` also terminates running workers.
- Risky task classes (config-defined, for example anything touching CI, secrets or deploy config) start in `awaiting_approval` and are not dispatched until `mach approve`.
- The ledger records every run: task, attempt, vendor, model, start, end, exit, verify result, verdict, tokens if reported.
- The daily digest is a generated markdown file plus a macOS notification: what finished, what is waiting on the human, what escalated and why, quota state per vendor.

### Self-improvement

- A weekly launchd job builds a compact failure report from the ledger by script (retry rates by class and vendor, common verify failures, escalations), then makes one model run over that report.
- Its output is a PR against this repo changing the routing table, the brief templates or per-repo verify config, with the evidence in the description. Nothing changes until the human merges.

### Layout

```
machinations/        package: daemon, cli, store, router, verifier, briefs, adapters/
templates/           brief and handoff templates
launchd/             plist templates and an install script
tests/               stdlib unittest; adapters tested against fake CLI executables
config.example.toml  repos, routing table, caps, risky classes
```

State (database, logs, worktrees) lives under `~/.machinations/`, outside any repo.

## Decisions settled after review

These are Claude's calls unless marked otherwise. The human can overturn any of them.

**Worker permission envelope (decided by the human: network allowed).** A worker may write only inside its worktree and the tool caches the repo's toolchain needs (for example `~/.npm`, `~/.cache`), listed per repo in config. Network is allowed, because installs and docs lookups need it. A worker that cannot do its job inside this envelope fails the attempt with the denial in the failure output; it never gets wider permissions automatically, and a task that fails this way three times escalates like any other. The stricter alternative is no network for workers, with dependencies pre-installed by a scripted setup step per repo.

**Verify command trust.** The verify command runs with the same envelope as the worker: scrubbed environment, no secrets, worktree as working directory, a timeout. Repo-level verify commands come from config the human wrote. A task-level verify command is supplied by whoever ran `mach add`, which is the human in the first version; a worker cannot change it.

**Two different approvals.** `mach approve` on a risky task approves running it. It does not approve the result; the PR merge does that, as for every task.

**The reflect job's target.** "This repo" is the control plane's own repository, registered as a work repo like any other, with a remote the human sets up. Until a remote exists, reflect writes its proposal as a local branch and lists it in the digest.

**Reviewer availability.** The reviewer must differ from the vendor that authored the attempt under review (the latest attempt, if the task failed over). If no other vendor is available, the task waits in `reviewing` until one leaves cooldown; it never skips review and never self-reviews. A wait longer than a configured limit (default 24 hours) escalates.

**Review-only classes.** Defined in config, not per task. They skip the verify command but still produce a branch, a cross-vendor review and a PR. The reviewer verdict plus the human's merge are the gates.

**How a task gets its class.** `mach add --class <name>` is required. `--vendor` optionally pins the first attempt. The router and the risky-class check both read the class.

**Attempts versus the routing ladder.** The attempt limit is three regardless of ladder length; a task at the top of its ladder retries there. A rate-limit failover or a vendor in cooldown is not an attempt and does not move the task up the ladder; only a verify failure or a changes-requested verdict does.

**Digest delivery.** A markdown file under `~/.machinations/digests/`, plus an `osascript` notification that names the file. If the notification fails the file is still written.

**Base branch.** A worktree branches from the registered repo's default branch as fetched at dispatch. The daemon never rebases. If the PR has conflicts by the time the human looks, `mach retry --rebase` queues a new attempt from the current base with the old diff in the brief.

## Left to the builder

- Exact headless flags for each CLI, confirmed from each tool's `--help` and a real smoke run, including how each reports rate limits and token usage.
- The SQLite schema and the wake-up mechanism.
- The fixed formats of the brief, `HANDOFF.md` and the reviewer verdict.
- Default caps, timeouts and summary size limits.

## How the build is verified

- Unit tests for the state machine, router, quota cooldown and brief builder.
- An end-to-end test with fake CLI executables that drives a task through every transition, including verify failure, review rejection, rate-limit failover, escalation, and daemon restart mid-run.
- One real smoke task per vendor against a scratch repo, ending in a branch that passes its verify command.
