---
name: spec-to-tasks
description: Turn an approved spec whose requirements already have checks into one machinations task file, docs/plans/<slug>.tasks.toml, dry-run it with mach plan and queue it on approval. It is a light alternative to epic and story planning.
---

# Spec to tasks

Use this when a spec is approved and every requirement in it has a check from spec-to-verification. It produces one file, `docs/plans/<slug>.tasks.toml` named with the spec's slug, in the `mach plan` format, and after approval queues it.

This is a much lighter alternative to epic-and-story planning. Write no epics, sprints, PRD, story files, story points, estimates or assignees. One spec of about a page produces one task file.

## Before you start

Read the spec and `REQUIREMENTS.md`. Every requirement ID in the spec must have a `- Check:` line naming a command, and that check's verify entry must exist in the config. If any does not, stop and send the user to the spec-to-verification skill. Do not invent checks here.

## Steps

1. Read `AGENTS.md`, `ARCHITECTURE.md` and the machinations config (`$MACH_CONFIG`, or `~/.machinations/config.toml`): the repo's name under `[repos]`, its `[repos.<name>.verify]` names, the classes under `[routing]`, `risky_classes` and `review_only_classes`.
2. Draft the tasks. Each task:
   - is one pull request a reviewer can read in one sitting: one component or layer, a few hundred changed lines at most;
   - cites in `accept` the requirement IDs it covers, with the observable result for each;
   - has a `verify` that exists in the config as `@name`, or depends on the task that creates it;
   - takes its `class` from `[routing]`: `feature` or `bugfix` for code, a review-only class such as `docs` for writing, which needs no `verify`, and a risky class such as `infra` only where it applies, since those wait for `mach approve`;
   - has a `statement` of a few lines saying what to build and where. The worker is pointed to the spec file; do not paste the spec into the statement.
3. Add `after` only where the code cannot be written until the earlier change is on the default branch: it calls a function, uses a schema or runs a check that the earlier task creates. A dependent task starts only after the earlier one is merged, so a chain of four tasks is four merges by the user, one after another. Keep chains short and let independent tasks run in parallel.
4. Write the file, with `repo` and `spec` at the top. `example.tasks.toml` in this skill's folder is a complete example. One task looks like:

   ```toml
   [[task]]
   key = "reset-link-expiry"
   class = "feature"
   title = "Expire password reset links after 30 minutes"
   statement = """Reject reset tokens older than 30 minutes in src/auth/reset.py and show the expired page."""
   accept = "R7: opening a reset link more than 30 minutes old shows 'link expired' and does not sign in."
   verify = "@r7"
   after = ["reset-token-model"]
   ```

5. Print the coverage table, one row per requirement in the spec. If a requirement has no task, add one or stop and ask the user.

   ```
   | Req | Tasks |
   | R6  | reset-token-model |
   | R7  | reset-link-expiry |
   ```

6. Run `mach plan docs/plans/<slug>.tasks.toml --dry-run` from the repo root. It reports all errors at once, one per line; fix them and run it again until it prints the order.
7. Show the user the order, each dependency chain with its length in merges, and which tasks will wait for `mach approve`.

## Approval gate

Run `mach plan docs/plans/<slug>.tasks.toml` only after the user approves the order in words. It prints `key -> id` per task; show that to the user. It does not check for tasks it already added, so run it once per file. Afterwards `mach list` shows `waiting on` beside tasks whose dependency is not merged yet.

## Common mistakes

- A task too big to review, such as one task for the whole spec. Split by component or layer.
- A dependency added for neatness. Two tasks that touch different code need no order; each unneeded `after` costs a merge and a wait.
- A long chain where most links could run in parallel.
- An `accept` that restates the title without requirement IDs, or a requirement that no task covers.
- A verify name the config does not have. `mach plan` rejects the file; the entry comes from spec-to-verification.
- Running `mach plan` twice on one file, which queues every task twice.
