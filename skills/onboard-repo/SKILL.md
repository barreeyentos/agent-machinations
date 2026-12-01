---
name: onboard-repo
description: Prepare a repo registered with machinations for agent work - run mach repo init, then fill AGENTS.md, ARCHITECTURE.md and VERIFY.md from the code, running the build, test and lint commands to confirm them. Use once per repo, before planning work in it.
---

# Onboard a repo

Use this once per repo, before its first spec. It produces filled-in `AGENTS.md`, `ARCHITECTURE.md` and `VERIFY.md` at the repo root and a proposed verify entry for the config. Every brief points workers and reviewers to these files, so a wrong test command here costs every task its attempts.

## Steps

1. Find the repo in the machinations config (`$MACH_CONFIG`, or `~/.machinations/config.toml`): the `[repos.<name>]` section whose `path` is this repo. If there is none, show the user the section to add (`path`, `default_branch`, `writable_caches`, and a `[repos.<name>.verify]` table) and wait until they have added it.
2. Run `mach repo init <name>`, adding `--mobile` for an Android or iOS app. It writes a starter for each of the seven repo documents that is missing and prints `exists, skipped` for the others. Those already have content: review them, do not replace them.
3. Read the code: build files (package manifest, Makefile, pyproject, Gradle and the like), CI configuration, the README, top-level directories, entry points and tests.
4. Fill `AGENTS.md`. Under `## Build and test`, give the exact commands to install dependencies, build, run all tests, run one test and lint. Run each one and record the result beside it:

   ```
   - All tests: `npm test` (ran: 214 passed)
   - One test: `npm test -- -t "<name>"` (ran: 1 passed)
   - Lint: `npm run lint` (inferred from package.json, not run: needs a network install)
   ```

   Under `## Conventions`, `## Do not touch` and `## Ask first`, write what the code shows: language and tool versions, the patterns it follows, generated or vendored files, migrations, public API. Ask the user about anything you cannot tell from the code.
5. Fill `ARCHITECTURE.md`: one line per component under `## Components`, naming real directories and modules, then `## Boundaries`, `## Data flow`, `## Invariants` (one checkable rule per line), `## Security notes` and `## Glossary`. Mark anything taken from names or docs rather than confirmed by reading the code with `(inferred)`.
6. Fill `VERIFY.md`: `## Setup`, `## Launch`, `## Simulators and devices` if any, `## End-to-end flows` and `## What counts as proof`, from what you ran. If the app has a surface (UI, service, device) that nothing in the repo drives by script, say so under `## End-to-end flows` and suggest the create-verification-skill skill to the user.
7. Leave `REQUIREMENTS.md`, `DECISIONS.md` and `PITFALLS.md` as starters unless the user asks otherwise. Requirements come from idea-to-spec.
8. Propose the config entries: the full-suite command you ran as `test` under `[repos.<name>.verify]`, and under `writable_caches` any directories outside the repo that the build or tests write to (package and build caches).

## Approval gate

Show the user each document's content and the commands you ran with their results, and stop. Write over a starter, or change a document that already had content, only after the user approves. Do not edit the config and do not commit; the user does both.

## Common mistakes

- Copying a command from the README without running it. A wrong test command fails every task's verify.
- Replacing a document that `mach repo init` skipped because it already existed.
- An inferred claim without `(inferred)`, which a reviewer then enforces as fact.
- An invariant that is an aspiration ("the code is clean") rather than a rule a reviewer can check ("every database write goes through `store.py`").
- Template comments left in, or a section of generic advice that would fit any repo.
- A test command that writes to a cache outside the repo with no matching `writable_caches` entry; the sandbox refuses it and verify fails.
