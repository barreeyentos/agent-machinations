---
name: setup
description: Install the machinations daemon on this Mac. Check prerequisites, clone the repo to a stable folder, run launchd/install.sh after the user approves, link the CLI into the PATH, fix the config and confirm the daemon runs. Use once per machine, before onboard-repo.
---

# Set up machinations

Use this once per machine, before any other skill here. It produces a running `machd` service, the `mach` command available on the PATH and a valid `~/.machinations/config.toml`. The plugin installs skills only. This skill installs the daemon they depend on.

It is for macOS. The daemon uses launchd and `sandbox-exec`. On another system, stop and tell the user.

## Steps

1. Check the prerequisites and show the user a table of the results. Do not install anything that is missing. Tell the user what to install.

   ```
   | Check                         | Command                          | Needed            |
   | macOS                         | uname -s                         | Darwin            |
   | Python                        | python3 --version                | 3.11 or later     |
   | git and the GitHub CLI        | git --version; gh auth status    | gh logged in      |
   | Agent CLIs                    | command -v claude codex agy      | at least two      |
   | Verify sandbox                | ls /usr/bin/sandbox-exec         | present           |
   ```

   Two agent CLIs are the minimum, because a task is never reviewed by the vendor that wrote it. Each one the user plans to route work to must be installed and logged in. A task sent to a missing CLI fails every attempt and escalates.

2. Find the repo. If the user already has a clone of `barreeyentos/agent-machinations`, use it. Otherwise ask where to put one and run `git clone https://github.com/barreeyentos/agent-machinations <folder>`. Do not install from a plugin cache folder, such as a path under `~/.claude/plugins/` or `~/.codex/plugins/`. The launchd jobs point at the folder they were installed from, and a plugin update replaces the cache folder.

3. Check for an earlier install: `launchctl print gui/$(id -u)/com.machinations.machd` succeeds when the service is loaded, and `ls ~/.machinations/config.toml` shows whether a config exists. `launchd/install.sh` is safe to run again and never replaces an existing config.

4. Stop at the approval gate below.

5. From the repo folder, run `sh launchd/install.sh`. If `/opt/homebrew/bin/python3` does not exist or is older than 3.11, pass the interpreter from step 1: `MACH_PYTHON="$(command -v python3)" sh launchd/install.sh`. Never run it with `sudo`. It prints `loaded com.machinations.machd`, `loaded com.machinations.digest` and `loaded com.machinations.reflect`.

6. Make the `mach` command available on the PATH. Ask the user which folder on their PATH to use, then link it: `ln -s <repo>/bin/mach <folder>/mach`. Confirm with `mach status`.

7. Fix the config at `~/.machinations/config.toml`. Show the user each change and make it only after they agree.
   - Under `[repos.self]`, set `path` to the clone's folder, or remove the `self` repo and its `[repos.self.verify]` section if the user does not want the weekly reflect job to propose changes.
   - For an agent CLI that is not installed, remove its `[vendors.<name>]` section and every rung in `[routing]` that names it. The `review` route must keep rungs from at least two vendors.
   - Leave the caps and timeouts alone unless the user asks.

8. Confirm the config loads: `mach status` exits 0 and prints the counts. If it prints `mach: ...`, fix that line of the config and run it again.

9. Restart the daemon so it reads the config: `launchctl kickstart -k gui/$(id -u)/com.machinations.machd`. Then check that it stays up: `launchctl print gui/$(id -u)/com.machinations.machd` shows `state = running`, and `~/.machinations/logs/machd.err.log` has no traceback.

10. Tell the user the two things that remain theirs. Turn on branch protection on the remote for every repo they register, as the README's install section explains. Then run the onboard-repo skill for the first repo.

## Approval gate

Before step 5, tell the user what the install does and wait for a yes in words:

- It creates `~/.machinations/` with a config copied from `config.example.toml`, a database and logs.
- It writes three files to `~/Library/LaunchAgents/` and loads them. `machd` starts now and at every login. `digest` runs daily at 08:00. `reflect` runs on Mondays at 09:00.
- The queue starts empty, so no agent runs until the user adds a task.
- `sh launchd/uninstall.sh` removes the three jobs and leaves `~/.machinations/` in place.

## Common mistakes

- Installing from a plugin cache folder. The service breaks at the next plugin update.
- Running the install with `sudo`. The jobs belong to the user, not to root.
- Editing the config and not restarting the daemon. It reads the config once, at start.
- Leaving a vendor in `[routing]` whose CLI is not installed or not logged in. Every task routed to it escalates.
- Reporting success because the install printed `loaded`. A config error makes the daemon exit and restart in a loop. Check `state = running` and the error log.
- Skipping branch protection. The daemon never pushes a default branch, but only the remote can enforce that against a worker.
