# Planning skills and task dependencies: design

Date: 2026-11-30. Status: approved in conversation ("go, do the first two").

## Intent

The daemon executes tasks that arrive already scoped. Nothing helps the human get from an idea to those tasks, and tasks cannot depend on each other. This adds both: skills that take an idea to a spec, a spec to a task list and a spec to executable checks, and a way for the daemon to accept that task list and run it in order.

## Scope

In this change:
1. Task dependencies in the daemon, and `mach plan FILE` to import a task list.
2. Five skills in `skills/`, plus two pstack verification skills vendored under their MIT license.

Not in this change (next steps): a pre-PR cleanup pass using pstack's `unslop`, and plugin manifests for Claude Code, Codex and Antigravity.

## Decisions

- **Planning is interactive.** The skills run in the human's own agent session. The human approves the spec and the task list. The daemon stays a pure executor and never plans.
- **Pointers, not paste.** A task carries the path of its spec and the requirement IDs it covers. The brief tells the worker to read that file. The spec is never copied into the brief.
- **A dependency is satisfied only when the earlier task is `done`,** that is, merged. A dependent task branches from the default branch, so the earlier work has to be on it. This keeps the human's merge as the gate between steps. Stacked branches are out of scope.
- **No new task state.** A task with unmet dependencies stays `queued` and is simply not dispatched. `mach list` and `mach show` say what it is waiting on.
- **Light planning.** One spec file of about a page and one task file. No epics, sprints, PRD or story documents.
- **Vendored verification skills.** `create-verification-skill` and `maintain-verification-skill` are copied from pstack unchanged, with its license, so they work in harnesses where pstack is not installed.

## Part 1: dependencies and `mach plan`

### Store and model

- `Task` gains `after: tuple[int, ...] = ()`, the ids it depends on, and `spec: str | None = None`, a repo-relative path.
- `Store.add_task(..., after=(), spec=None)`. An `after` id that does not exist raises `KeyError`. Dependencies are stored in a `task_deps(task_id, depends_on)` table; `spec` is a nullable column. An existing database is upgraded in place on open (`CREATE TABLE IF NOT EXISTS`, `ALTER TABLE ... ADD COLUMN` guarded by a column check).
- `Store.add_tasks(specs: list[dict]) -> list[Task]` adds several tasks in one transaction, where each dict has the `add_task` keyword arguments plus an optional `after_index: list[int]` naming earlier entries in the same list. Either all are added or none.

### Daemon

- At dispatch, skip a queued task while any dependency is not `done`.
- If a dependency is `cancelled`, escalate the dependent task with reason `dependency <id> was cancelled`.
- A dependency that is `escalated` or `awaiting_human` just keeps the dependent waiting.
- The work brief gains one line when `task.spec` is set: `Spec: <path> — read the parts covering the requirement IDs named in the acceptance criteria.` If the file does not exist in the worktree, the attempt still runs and the brief says the spec file was not found.

### CLI

- `mach add ... [--after ID[,ID...]] [--spec PATH]`. Unknown ids exit 2.
- `mach list` appends `waiting on 3,4` to a queued task with unmet dependencies. `mach show` prints `after:` and `spec:`.
- `mach plan FILE [--dry-run]` reads a TOML task file:

```toml
repo = "myapp"                         # required, a registered repo
spec = "docs/specs/2026-11-30-password-reset.md"   # optional, repo-relative

[[task]]
key = "reset-token-model"              # required, unique in the file, [a-z0-9-]+
class = "feature"                      # required, a routing class
title = "Add reset token model"        # required
statement = """What to build."""      # required
accept = "R3: tokens expire after 30 minutes."     # required unless the class is review-only
verify = "@test"                       # required unless the class is review-only
after = []                             # optional, keys of earlier or later tasks in this file
vendor = "codex"                       # optional
```

  It validates the whole file before adding anything: known repo, class, vendor and `@verify` name (the same rules as `mach add`), unique keys, every `after` key defined, no dependency cycle, no unknown top-level or task fields. Errors are reported all at once, one per line, exit 2. On success it adds the tasks in dependency order in one transaction and prints `key -> id` per task. `--dry-run` validates, prints the order it would add them in, and adds nothing. Risky classes still land in `awaiting_approval`.

## Part 2: skills

Each skill is `skills/<name>/SKILL.md` with `name` and `description` frontmatter, under 90 lines, written as instructions to an agent in any of the three harnesses. No harness-specific tool names. Each ends with an explicit stop for human approval before anything is queued or overwritten.

| Skill | Input | Output |
|-------|-------|--------|
| `idea-to-spec` | An idea in conversation | `docs/specs/YYYY-MM-DD-<slug>.md` |
| `spec-to-verification` | A spec | Executable checks per requirement, `VERIFY.md`, proposed verify commands |
| `spec-to-tasks` | A spec with checks | `docs/plans/<slug>.tasks.toml`, then `mach plan` |
| `onboard-repo` | A registered repo | Filled-in `AGENTS.md`, `ARCHITECTURE.md`, `VERIFY.md` |
| `triage` | Escalated tasks | Each one retried, re-planned or cancelled, with the cause recorded |

- **idea-to-spec.** Read the repo documents first. Ask what the idea leaves open, one question at a time, and stop asking when the answers stop changing the spec. Write a spec of about one page: problem, who it is for, goals, non-goals, numbered requirements (`R1`, `R2`, ...) each stated as an observable behaviour that a check could prove, constraints, open questions. Get approval. Then add the requirements to `REQUIREMENTS.md`, numbering on from what is there.
- **spec-to-verification.** For each requirement, name the command that proves it. Where the repo has no scripted way to drive the behaviour, follow the vendored `create-verification-skill`. Each check must be run once and seen to fail (or be reported as not runnable yet, with why) before the feature exists. Record the check beside each requirement in `REQUIREMENTS.md`, the how-to in `VERIFY.md`, and propose `[repos.<name>.verify]` entries for the human to add to the config.
- **spec-to-tasks.** One pass from spec to a task file in the `mach plan` format. Rules: each task is one reviewable pull request; each cites the requirement IDs it covers in `accept`; each has a verify command that exists, or depends on the task that creates it; dependencies only where the code truly needs the earlier change; choose the class from the config's routing table. Print a coverage table of requirement to task and stop if a requirement has no task. Run `mach plan --dry-run`, show the human the order, and run `mach plan` only on approval. Explain that a dependent task starts only after the earlier one is merged.
- **onboard-repo.** Run `mach repo init`, then fill the starters from the code: real build, test and lint commands (run them to confirm), the component map, the invariants. Mark anything inferred rather than confirmed.
- **triage.** For each escalated task: read `mach show` and the run logs, classify the cause (task was underspecified, verify command is wrong or flaky, environment, genuinely hard), fix the cause rather than retrying blind, and add a line to `PITFALLS.md` when the cause would recur.

`skills/README.md` gives the order to use them in and the install-by-copy instructions per harness until the plugin manifests exist. `skills/spec-to-tasks/example.tasks.toml` is a complete example; a test runs `mach plan --dry-run` on it. `THIRD_PARTY_NOTICES.md` carries pstack's MIT license and names the vendored files.

## Verification of this change

- Unit tests for the store migration, `add_tasks` atomicity, dependency dispatch rules, `mach plan` validation (every error class, cycles, dry run) and the spec line in the brief.
- A test that every skill has valid frontmatter, a name matching its folder and stays under the line cap, and that the example task file passes `mach plan --dry-run` against the example config.
- The full suite passes.
