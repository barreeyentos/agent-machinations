# Planning skills

These skills are the planning front end for machinations. You run them in your own interactive agent session in Claude Code, Codex or Antigravity, in the repo you want to change. They take an idea to a one-page spec, the spec to checks that prove it, and the spec to a task file that `mach plan` queues. The daemon only executes; you approve the spec, the checks and the task list, and each task still ends at a pull request you merge.

| Skill | Use it | Produces |
|-------|--------|----------|
| `onboard-repo` | once per repo, after registering it in the config | filled-in `AGENTS.md`, `ARCHITECTURE.md`, `VERIFY.md` |
| `idea-to-spec` | for each new idea | `docs/specs/YYYY-MM-DD-<slug>.md`, new IDs in `REQUIREMENTS.md` |
| `spec-to-verification` | after the spec is approved | one failing check per requirement, `VERIFY.md` entries, proposed verify config |
| `spec-to-tasks` | after every requirement has a check | `docs/plans/<slug>.tasks.toml`, queued with `mach plan` |
| `triage` | when tasks escalate | each task retried, re-planned or cancelled, with the cause fixed |
| `create-verification-skill` | when nothing can drive the app by script (vendored) | a project-local skill that launches and drives the app |
| `maintain-verification-skill` | when that skill's feature map drifts (vendored) | corrections to it |

## Order

```
  setup         (once per machine)
       |
       v
  onboard-repo  (once per repo)
       |
       v
  idea --> idea-to-spec --> spec-to-verification --> spec-to-tasks --> mach plan
                                   |                                       |
                      create-verification-skill                         daemon
                       (if the app cannot be driven)                       |
                                                                  PR -> you merge
                                                                           |
                                                         escalated? --> triage
```

Each skill stops for your approval before it queues anything or overwrites a file. Commit the spec, `REQUIREMENTS.md`, `VERIFY.md` and any check scripts to the default branch before running `mach plan`, because every task's worktree starts from that branch. A task that depends on another starts only after that one is merged, so keep dependency chains short.

## Install as a plugin

The repo root is a plugin for all three agent CLIs. Each one installs the ten skills in this folder.

Claude Code:

    claude plugin marketplace add barreeyentos/agent-machinations
    claude plugin install machinations@machinations

Codex:

    codex plugin marketplace add barreeyentos/agent-machinations
    codex plugin add machinations@machinations

Antigravity installs from a directory, so clone the repo first:

    git clone https://github.com/barreeyentos/agent-machinations
    agy plugin install agent-machinations

Start a new session afterwards. The plugin installs the skills only. Run the setup skill next: it installs the daemon and the `mach` command the other skills call.

What was checked on a machine with Claude Code 2.1.332, Codex CLI 0.169.0 and agy 1.5.20:

- Claude Code: the two install commands above installed version 0.2.0 from GitHub.
- Codex: the two install commands above installed version 0.2.0 from GitHub.
- Antigravity: `agy plugin install` from a clone installed all ten skills.
- `mach update --no-pull` ran its update commands in all three with the plugin already installed, and each one succeeded.

To update the plugin later, run `mach update`. It pulls the clone, updates the plugin in all three CLIs and restarts the daemon if the code changed. Claude Code can also update on its own: set `"autoUpdate": true` on the `machinations` entry under `extraKnownMarketplaces` in `~/.claude/settings.json`. Codex and Antigravity have no such setting.

The manifests are `.claude-plugin/`, `.codex-plugin/`, `.agents/plugins/marketplace.json` and `.antigravity-plugin/`. A test keeps their name and version the same.

## Install by copying

Without the plugin, copy each skill folder whole into a folder your agent CLI reads, so `spec-template.md`, `example.tasks.toml` and `references/` come along. For example, for Claude Code, run this from this repo's root:

    mkdir -p ~/.claude/skills
    for s in skills/*/; do cp -R "${s%/}" ~/.claude/skills/; done

Strip the trailing slash as shown. On macOS, `cp -R dir/ dest/` copies the folder's contents rather than the folder.

| Agent CLI | Personal (all repos) | Per project (in the target repo) |
|-----------|----------------------|----------------------------------|
| Claude Code | `~/.claude/skills/` | `.claude/skills/` |
| Codex | `~/.codex/skills/` (or `$CODEX_HOME/skills/`) | `.agents/skills/` |
| Antigravity (`agy`) | `~/.gemini/config/skills/` | `.agents/skills/` |

What was confirmed on a machine with Claude Code 2.1.332, Codex CLI 0.169.0 and agy 1.5.20, and what was not:

- Claude Code, `~/.claude/skills/`: confirmed. `claude plugin --help` says `claude plugin init` writes starter files at `~/.claude/skills/<name>/` and that it loads next session, and the folder exists. Neither `claude --help` nor `claude plugin --help` mentions `.claude/skills/` per project, so it is not confirmed from help output.
- Codex, `~/.codex/skills/`: confirmed. The folder exists and holds skills in this same `<name>/SKILL.md` layout, and Codex's bundled skill-installer skill installs into `$CODEX_HOME/skills/<name>`, defaulting to `~/.codex/skills`. Neither `codex --help` nor `codex plugin --help` mentions `.agents/skills/` per project, so it is not confirmed.
- Antigravity, `.agents/skills/<name>/SKILL.md` per project and `~/.gemini/config/skills/` personal: confirmed only from the documentation in agy's bundled built-in skills (`agy-customizations` and `plugin`). `agy --help` and `agy plugin --help` do not name a skills folder, and `~/.gemini/config/skills/` did not exist on the machine checked.

After copying, start a new session so the agent CLI picks the skills up.

## Vendored skills

`create-verification-skill` and `maintain-verification-skill` are copied unchanged from pstack under its MIT license; see `THIRD_PARTY_NOTICES.md` at the repo root. They name no other pstack skill or file beyond each other and their own `references/`. They do refer to things that are specific to Cursor or to agent CLI features:

- `.cursor/skills/verify-<app>/`: Cursor's project skills folder, where `create-verification-skill` writes the generated skill and where `maintain-verification-skill` looks for it. Elsewhere, use your agent CLI's per-project folder from the table above, such as `.claude/skills/verify-<app>/` or `.agents/skills/verify-<app>/`, and name it in the repo's `VERIFY.md`.
- `/create-verification-skill` and `/maintain-verification-skill`: slash-command names for these two skills. In an agent CLI without slash commands, ask the agent to use the skill by name.
- `disable-model-invocation: true` in both frontmatters: a Claude Code setting that means the agent will not start the skill on its own; you invoke it. Other agent CLIs may ignore it. `spec-to-verification` tells the agent to read `create-verification-skill/SKILL.md` directly, which works either way.
- "One read-only subagent per feature file, launched concurrently" in `maintain-verification-skill`: in an agent CLI without subagents, read the feature files one at a time in the same session.

`unslop` is also copied unchanged from pstack. It is not a planning skill: `machd` reads its rules into work briefs and into the run that edits pull request text, as described under "Writing cleanup before a pull request" in the top-level README.

`deslop` is copied unchanged from Cursor's cursor-team-kit. It is not a planning skill either: `machd` reads its rules into work briefs, as described under "Code cleanup before a pull request" in the top-level README.
