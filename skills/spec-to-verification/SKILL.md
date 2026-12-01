---
name: spec-to-verification
description: For each requirement in an approved spec, write and run the command that proves it, record it in REQUIREMENTS.md and VERIFY.md, and propose verify entries for the machinations config. Use after idea-to-spec and before spec-to-tasks.
---

# Spec to verification

Use this after a spec is approved and before it is broken into tasks. It produces, for each requirement ID in the spec, one executable check that has been run and seen to fail; the `- Check:` line for each in `REQUIREMENTS.md`; the how-to in `VERIFY.md`; and proposed `[repos.<name>.verify]` entries for the user to add to the config. Tasks cannot be written until this is done, because each task's verify command comes from here.

## Steps

1. Read the spec, `REQUIREMENTS.md`, `VERIFY.md`, `AGENTS.md`, and the repo's part of the machinations config (`$MACH_CONFIG`, or `~/.machinations/config.toml`): its `[repos.<name>.verify]` names, `writable_caches`, `env_allow` and `protected_paths`.
2. For each requirement, choose the cheapest check that proves the behaviour through the interface the requirement names (command line, HTTP, UI). In order of preference: an existing test command narrowed to the new case; a new script under `checks/`, such as `checks/r7-reset-link-expires.sh`, that exits 0 only when the behaviour holds; a recipe that drives the running app.
3. If nothing in the repo can drive the app by script (a UI, a simulator, a service that must be launched), read `create-verification-skill/SKILL.md` in the same skills folder as this skill, follow it first, and write the check against what it produced.
4. Run each check now, before the feature exists. It must fail, and fail because the behaviour is missing. Read the output: a syntax error, a missing tool or a wrong path means the check is broken, not that it works. Run it a second time; a result that changes between runs is flaky and must be fixed. If a check cannot run yet because it needs a fixture or an endpoint that the feature creates, record "not runnable yet:" with the reason and what will make it runnable.
5. Confirm the check can run where the daemon runs it: inside the task's worktree, with writes allowed only there and in the repo's `writable_caches`, an environment limited to `env_allow`, and no service it does not start itself.
6. Draft the records:
   - `REQUIREMENTS.md`: for each requirement, replace the `- Check:` line with the exact command and what passing looks like.
   - `VERIFY.md`: under `## End-to-end flows`, one entry per check naming its R-ID, its steps and what to observe. Prerequisites go under `## Setup`, with environment variable names only, never values.
   - Config: one verify entry per check that runs the full suite and the new check, for example `r7 = "python3 -m unittest discover -s tests && sh checks/r7-reset-link-expires.sh"`. If the checks live in `checks/`, propose adding `"checks/*"` to `protected_paths`, so a worker cannot edit the check it is judged by.
7. Print the coverage table, one row per requirement:

   ```
   | Req | Check | Result now | Verify entry |
   |-----|-------|------------|--------------|
   | R7  | sh checks/r7-reset-link-expires.sh | fails: expected "link expired", got the account page | @r7 |
   ```

## Approval gate

Show the coverage table, the changes to `REQUIREMENTS.md` and `VERIFY.md`, and the proposed config entries, then stop. Edit `REQUIREMENTS.md` and `VERIFY.md` only after the user approves. Do not edit the machinations config; the user adds the entries. The user commits the checks and documents to the default branch before any task is queued, because each task's worktree starts from that branch. Then point the user to the spec-to-tasks skill.

## Common mistakes

- A check that passes before the feature exists. It proves nothing; tighten it until it fails now.
- A check that fails for the wrong reason (an import error, a typo, a missing tool). Read the output, not only the exit code.
- Adding a failing check to the default test suite. Every other task's `@test` then fails until this feature lands. Keep new checks out of it, for example in `checks/`, and give them their own verify entry.
- Calling internal functions when the requirement names a user-facing interface. Drive that interface; inspect stored state only as extra proof of a side effect.
- A requirement that only a person looking at a screen could confirm. Send it back to idea-to-spec to be rewritten, or drive it with a generated verification skill.
- A check that writes outside the worktree and caches, or needs a server it does not start. The sandbox refuses the write and the verify fails on every attempt.
