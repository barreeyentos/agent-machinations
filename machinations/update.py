"""`mach update`: bring this clone, the plugin in each agent CLI and the daemon to the same code."""
import os
import shutil
import subprocess
from pathlib import Path

from .model import State

REPO = Path(__file__).resolve().parent.parent
PLUGIN = "machinations"
PLUGIN_REF = f"{PLUGIN}@{PLUGIN}"
MACHD_LABEL = "com.machinations.machd"
ACTIVE = (State.RUNNING, State.VERIFYING, State.REVIEWING)
STEP_TIMEOUT = 300


class UpdateError(Exception):
    pass


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=STEP_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, 1, "", str(e))


def _why(p: subprocess.CompletedProcess) -> str:
    lines = (p.stderr or p.stdout).strip().splitlines()
    return lines[-1].strip() if lines else f"exit {p.returncode}"


def plugin_steps(repo: Path) -> dict[str, list[list[str]]]:
    """Per agent CLI, the commands that bring its installed plugin to the latest code. Codex
    and Claude Code install from GitHub. Antigravity copies this clone, so pull first."""
    return {
        "claude": [["claude", "plugin", "marketplace", "update", PLUGIN],
                   ["claude", "plugin", "update", PLUGIN_REF]],
        "codex": [["codex", "plugin", "marketplace", "upgrade", PLUGIN],
                  ["codex", "plugin", "add", PLUGIN_REF]],
        "agy": [["agy", "plugin", "install", str(repo)]],
    }


def _head(repo: Path) -> str:
    p = _run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"])
    if p.returncode != 0:
        raise UpdateError(f"{repo} is not a git clone: {_why(p)}")
    return p.stdout.strip()


def _pull(repo: Path) -> bool:
    """Fast-forward the clone. True when the code changed."""
    before = _head(repo)
    p = _run(["git", "-C", str(repo), "pull", "--ff-only"])
    if p.returncode != 0:
        raise UpdateError(f"git pull failed: {_why(p)}\n"
                          f"fix the clone at {repo}, or pass --no-pull to update from it as it is")
    after = _head(repo)
    print(f"repo: {before} -> {after}" if after != before else f"repo: {before}, already up to date")
    return after != before


def _update_plugins(repo: Path) -> list[str]:
    failed = []
    for cli, steps in plugin_steps(repo).items():
        if shutil.which(cli) is None:
            print(f"{cli}: not installed, skipped")
            continue
        for argv in steps:
            p = _run(argv)
            if p.returncode != 0:
                print(f"{cli}: failed: {_why(p)}")
                failed.append(cli)
                break
        else:
            print(f"{cli}: updated")
    return failed


def _restart_daemon(store, changed: bool, force: bool) -> None:
    if not (changed or force):
        print("daemon: code unchanged, not restarted")
        return
    target = f"gui/{os.getuid()}/{MACHD_LABEL}"
    if _run(["launchctl", "print", target]).returncode != 0:
        print("daemon: not installed, skipped")
        return
    active = len(store.list(list(ACTIVE)))
    if active and not force:
        print(f"daemon: not restarted, {active} task{'s' if active != 1 else ''} in progress. "
              "It runs the old code until you run `mach update --no-pull --restart`.")
        return
    p = _run(["launchctl", "kickstart", "-k", target])
    if p.returncode != 0:
        raise UpdateError(f"daemon restart failed: {_why(p)}")
    print("daemon: restarted")


def update(store, *, pull: bool = True, restart: bool = False, repo: Path = REPO) -> None:
    changed = _pull(repo) if pull else False
    failed = _update_plugins(repo)
    _restart_daemon(store, changed, restart)
    if failed:
        raise UpdateError(f"update failed for: {', '.join(failed)}")
