# machinations

machinations is a background daemon, `machd`, and a CLI, `mach`, that hand scoped coding tasks to `claude`, `codex` and `agy` in headless mode. A verify command checks each result and a different vendor reviews it. Each task then stops at a pull request for you. Nothing merges on its own. It uses Python 3.14 and only its standard library, and runs on macOS with launchd.

## Install

The setup skill in `skills/setup/` walks an agent through these steps and checks the result. To do it by hand:

1. Run `sh launchd/install.sh`. It creates `~/.machinations/` and copies `config.example.toml` to `~/.machinations/config.toml` if that file does not exist. It then renders the launchd templates into `~/Library/LaunchAgents/` and loads three jobs: `machd` (always on), `digest` (daily 08:00), `reflect` (Mondays 09:00). Logs go to `~/.machinations/logs/`.
2. Edit `~/.machinations/config.toml`: vendor caps, repos, routing.
3. Turn on branch protection for the default branch of every repo you register, on the remote. For GitHub, require a pull request before merging and block force pushes. Workers have network access and can read your home directory, so one could in principle push with your own git credentials. The daemon never pushes a default branch, but only branch protection makes that a guarantee.
4. `sh launchd/uninstall.sh` unloads the jobs and removes the plists. It leaves `~/.machinations/` in place.

Put `bin/mach` on your PATH, or call it by full path.

To install the planning skills in your agent CLI, see "Install as a plugin" in `skills/README.md`. For Claude Code:

    /plugin install machinations --marketplace barreeyentos/agent-machinations

## Register a repo

Add a section to the config. The verify names are what tasks refer to as `@name`.

    [repos.myapp]
    path = "~/path/to/myapp"
    default_branch = "main"
    writable_caches = ["~/.npm"]

    [repos.myapp.verify]
    test = "npm test"

## Repo documents

Briefs point workers and reviewers to these files at the repo root, when they exist, and say when to read each. Their contents are never pasted into a brief.

- `AGENTS.md`: build and test commands, conventions, what not to touch.
- `CLAUDE.md`: one line, `@AGENTS.md`, so Claude Code loads the same file.
- `ARCHITECTURE.md`: components, boundaries, data flow, invariants, security notes, glossary.
- `REQUIREMENTS.md`: end-to-end requirements, each with an ID (R1, R2, ...) and the check that proves it.
- `VERIFY.md`: how to prove a change works beyond unit tests (launching the app, simulators or devices, end-to-end flows).
- `DECISIONS.md`: a short log of decisions and why.
- `PITFALLS.md`: recurring mistakes in this repo.

`AGENTS.md`, `CLAUDE.md`, `REQUIREMENTS.md` and `VERIFY.md` are protected through `protected_paths` in the config. They say what done means and how to prove it, so a worker that could edit them could change the standard its own work is judged by. An attempt that changes one fails like a failed verify, whether it edited, staged, committed, renamed or deleted the file. The next brief tells the worker to report needed changes under `## Unresolved` instead. Tasks in `protected_exempt_classes`, which are `docs` and `reflect` by default, may edit them; their changes still go through review and your merge. Reviewers are told to request changes when a diff breaks a requirement in `REQUIREMENTS.md` or an invariant in `ARCHITECTURE.md`.

`mach repo init NAME` writes a starter for each of the seven that does not exist yet in a registered repo. It never overwrites a file and runs no git; fill the files in and commit them yourself. `--mobile` appends the Android and iOS rules in `templates/repo/AGENTS.mobile.md` to the `AGENTS.md` it writes.

## Add a task

    mach add --repo myapp --class feature --title "Add rate limiting" \
        --statement "..." --accept "..." --verify @test

`--file brief.md` reads the statement from a file. `--vendor codex` pins a vendor. `--verify` is required except for review-only classes, which are `docs` and `research` in the example config. Classes in `risky_classes` wait for `mach approve ID`. Other commands: `mach list [--state S] [--all]`, `mach show ID`, `mach status`.

## Planning a set of tasks

`--after 3,4` on `mach add` makes a task wait for tasks 3 and 4. `--spec docs/specs/x.md` gives the repo-relative path of the spec the task implements; the brief tells the worker to read it and never copies it in.

A dependent task starts only after the earlier one is merged or marked with `mach done`, because it branches from the default branch and the earlier work has to be there. Until then it stays `queued`, and `mach list` and `mach show` say what it is waiting on. If a dependency is cancelled, the dependent task escalates.

To queue a whole plan at once, write a task file and run `mach plan FILE`:

    repo = "myapp"                                     # required, a registered repo
    spec = "docs/specs/2026-11-30-password-reset.md"   # optional, given to every task

    [[task]]
    key = "reset-token-model"     # required, unique in the file, [a-z0-9-]+
    class = "feature"             # required, a routing class
    title = "Add reset token model"
    statement = """What to build."""
    accept = "R3: tokens expire after 30 minutes."   # required unless review-only
    verify = "@test"                                 # required unless review-only
    after = []                    # optional, keys of other tasks in this file
    vendor = "codex"              # optional

`mach plan` checks the whole file first, with the same rules as `mach add` plus unique keys, defined `after` keys, no dependency cycles and no unknown fields. If anything is wrong it lists every problem, one per line, and adds nothing. Otherwise it adds every task in one go, in dependency order, and prints `key -> id` for each. `--dry-run` checks the file and prints the order without adding anything. Risky classes still wait for `mach approve`.

Skills that take an idea to a spec and a spec to a task file are in `skills/`; see `skills/README.md`.

## What happens to a task

1. `queued`: the router picks a vendor and model from the class's routing ladder, within the vendor's caps.
2. `running`: the worker edits files in a git worktree on its own branch.
3. `verifying`: your verify command runs in the worktree.
4. `reviewing`: a different vendor reads the diff and returns approve or changes.
5. `awaiting_human`: the daemon has pushed the branch and opened a PR, or recorded the branch if there is no PR. You merge it. When `gh` sees the merge, the task becomes `done`.

A failed verify, a change to a protected file or a "changes" verdict counts as an attempt and moves the task one rung up the ladder. After 3 attempts it becomes `escalated`. Rate limits are not attempts; the vendor goes on cooldown, and a task rate limited 5 times in a row escalates. After fixing the cause, `mach retry ID` requeues an escalated task, or an `awaiting_human` one with `--rebase`. `mach cancel ID` and `mach done ID` close tasks by hand.

## Code cleanup before a pull request

The work brief includes the rules in `skills/deslop/SKILL.md`, vendored from Cursor's cursor-team-kit, under `## Code cleanup`. Before writing `HANDOFF.md`, the worker checks the code it added or changed for needless comments, abnormal defensive checks, casts that bypass types and deep nesting, fixes what it finds without changing behaviour, and runs the verify command again. This happens before verify and review, so the daemon checks the cleaned code. It costs no extra model run. Set `deslop_code = false` in the config to turn it off.

## Writing cleanup before a pull request

Two steps apply the writing rules in `skills/unslop/SKILL.md`, vendored from pstack, to prose. They never edit code.

- The work brief includes the rules under `## Writing rules`. Before writing `HANDOFF.md`, the worker applies them to the documentation, comments, docstrings and user-facing text it added or changed in the task, and leaves other prose alone. This step adds no model run. Set `unslop_prose = false` to leave the rules out of the brief.
- After a review approves and before the push, one cheap read-only run edits the PR title and description to the same rules. It uses the `polish` route in `[routing]`, or the `compress` ladder when there is no `polish` route. The daemon keeps the edited text only if the title is one line of at most 100 characters, the description is 50% to 150% of the draft's length, and every link and code span in the draft is still there. Set `polish_pr_text = false` to skip this run. The daemon also skips it when the repo has no `origin` remote, because then there is no PR.

If the polish run cannot start, is rate limited, times out, fails, or returns text that fails those checks, the PR uses the unedited title and description. The run never counts as an attempt and never changes the review's verdict. `mach show` lists it as a `polish` run.

## The digest

Every morning `machinations.digest` writes `~/.machinations/digests/YYYY-MM-DD.md` and shows a macOS notification. It lists what finished in the last day, what waits on you (PRs, branches, approvals), what escalated and why, and each vendor's runs against its cap. Run it by hand with `python3 -m machinations.digest` from the repo root.

On Mondays `machinations.reflect` builds a failure report from the ledger with SQL, then queues one task on the `self` repo asking a model to propose changes to routing, templates or verify config. The result is a PR; nothing changes until you merge it. It adds no task when there were no failures or no `self` repo is registered.

## Update

`mach update` brings the clone, the plugin in each agent CLI and the daemon to the same code. Nothing updates until you run it.

1. It runs `git pull --ff-only` in the clone the `mach` command runs from. If the pull fails, it stops there.
2. It updates the plugin in Claude Code and Codex from GitHub and installs it again in Antigravity from the clone. A CLI that is not installed is skipped. A CLI that fails is reported and the others still run.
3. If the pull changed the code, it restarts `machd`. It does not restart while a task is running, verifying or in review. It tells you, and the daemon keeps the old code until you run `mach update --no-pull --restart`.

`--no-pull` skips step 1. `--restart` restarts the daemon even if the code did not change or tasks are in progress; a running task goes back to `queued` without losing an attempt. The command exits 2 if the pull or any CLI failed. It does not reinstall the launchd jobs: after a change under `launchd/`, run `sh launchd/install.sh` again.

## Pause and kill

- `mach pause`: stop starting new work; running jobs finish.
- `mach pause --kill`: also terminate running workers.
- `mach resume`: remove the pause and kill files and wake the daemon.

## Safety model

- Workers run only in worktrees on task branches, inside each CLI's sandbox or restricted-permission mode. machinations uses no skip-all-permissions flag anywhere.
- Writes are limited to the worktree and the caches listed for the repo. Network is allowed. Your verify command runs under `sandbox-exec` with the same write limits.
- The daemon starts every subprocess from an argv list with a scrubbed environment that holds only the variables named in `env_allow` in the config. The only shell string is your own verify command.
- The daemon, not the agent, pushes and opens PRs. Nothing runs `git merge`, `git rebase`, or pushes to a default branch. The daemon's git commands run no hooks.
- Branch protection on each remote's default branch is what makes "nothing reaches a default branch" a guarantee. A worker has network access and can read your home directory, so it could in principle push with your credentials. Enable it as described under Install. Other known limits are listed in `docs/adapters.md`.
- Agent sessions are never resumed; every run starts fresh.
- Per-vendor caps and a reserve fraction keep the daemon from using up subscriptions you also use by hand.
- Risky classes need `mach approve` before they run. That approves running, not the result; the PR merge approves the result.
- A task is done only after the verify command passes and you merge the PR.
- `docs/adapters.md` gives the details of each vendor's flags.

## Running the tests

    python3 -m unittest discover -s tests -v

Tests use fake CLI executables and a temporary home. They never call a real agent or the network.

## License

MIT. See `LICENSE`. The vendored skills in `skills/` keep their own notices in `THIRD_PARTY_NOTICES.md`.
