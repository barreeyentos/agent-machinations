---
name: triage
description: Work through escalated machinations tasks. Read mach show and the run logs, find the cause, fix it (edit and re-plan the task, fix the verify command or the environment), record recurring causes in PITFALLS.md, then retry, re-plan or cancel each one.
---

# Triage escalated tasks

Use this when `mach list --state escalated` shows tasks, or the digest lists escalations. It produces, for each escalated task, a confirmed cause, a fix for that cause, and one action: retried, re-planned or cancelled. `mach retry` requeues a task with the same statement, acceptance criteria and verify command, so unless the cause is fixed first it fails the same way again.

## Steps

1. Run `mach list --state escalated`. Take the tasks one at a time.
2. Run `mach show <id>`. Read `last_failure`, `worktree`, `branch`, the runs (vendor, model, exit code and outcome of each) and the reasons in the ledger.
3. Read the logs in `logs/<id>/` under the config's `home`, by default `~/.machinations`: `run-<n>-work.out` and `run-<n>-work.err` for what the worker did, `run-<n>-review.out` for the reviewer's verdict, and `verify-*.log` for the verify output. If the worktree still exists, read its `HANDOFF.md`, especially `## Unresolved`.
4. Classify the cause as one of:
   - underspecified: the statement or acceptance criteria were ambiguous, too large, or contradicted the code; attempts went different ways, or reviews asked for different things;
   - verify wrong or flaky: the command also fails on the default branch, fails for a reason unrelated to the task, or both passes and fails on the same code;
   - environment: a missing tool, a write the sandbox refused (a cache missing from `writable_caches`), a variable missing from `env_allow`, or repeated rate limits;
   - protected file: the work needs a change to `AGENTS.md`, `REQUIREMENTS.md` or another protected path;
   - dependency cancelled: the reason reads `dependency <id> was cancelled`;
   - genuinely hard: the task is clear and the check is right, but every attempt fell short.
5. Confirm the cause before proposing anything. For verify, run the command yourself on the default branch and on the task's branch. For environment, find the refusal or the missing tool in the logs.
6. Propose the fix and the action:
   - underspecified or genuinely hard: `mach cancel <id>`; write the corrected task (a sharper `accept`, a smaller scope, or two tasks) to a new file `docs/plans/<slug>.replan-<n>.tasks.toml` and queue it with `mach plan`. A single replacement task can go in with `mach add` and its `--after` and `--spec` flags instead;
   - verify: fix the command in the config or the check script, run it to show it now fails or passes for the right reason, then `mach retry <id>`;
   - environment: fix the config or the machine, then `mach retry <id>`;
   - protected file: the user makes the document change and commits it, or the work is re-planned under a class in `protected_exempt_classes`, such as `docs`;
   - dependency cancelled: re-plan the task against the replacement, or cancel it.
7. When the cause could recur in another task, draft an entry for `PITFALLS.md` in its format:

   ```
   ## Integration tests write to ~/.cache/myapp
   - What goes wrong: verify fails with "Operation not permitted" on ~/.cache/myapp.
   - Do instead: add "~/.cache/myapp" to writable_caches for this repo.
   ```

8. Print one row per task: `| id | title | cause | fix | action |`.

## Approval gate

Show the table and the drafted `PITFALLS.md` entries, then stop. Run no `mach retry`, `mach cancel`, `mach add` or `mach plan`, and change no config, check, task file or `PITFALLS.md`, until the user approves. The user commits document and check changes to the default branch before a retry, since the next attempt starts from that branch.

## Common mistakes

- Running `mach retry` without fixing the cause. The task gets the same brief and the same check, and fails the same way.
- Working around the cause in the task statement ("skip the failing test") instead of fixing the verify command or the environment.
- Calling a task genuinely hard when the attempts disagreed about what it asked for. That is underspecified.
- Running `mach plan` again on the original task file, which queues every task in it a second time.
- Leaving a cause that will recur out of `PITFALLS.md`, so the next task hits it too.
