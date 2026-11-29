"""Shared fixtures for daemon tests: a temp git repo, a config whose three vendors all run
tests/fakes/fake_agent.py, and builders for fake work/review/compress behaviour."""
import json
import subprocess
import sys
import time
from pathlib import Path

from machinations.config import Config, load_config
from machinations.store import Store

FAKE = Path(__file__).resolve().parent / "fakes" / "fake_agent.py"
VENDORS = ("claude", "codex", "agy")
GOOD_HANDOFF = "## Changed\nwrote result.txt\n## Verified\nnot run\n## Unresolved\nnone\n"

# Each vendor's bin is a small wrapper that records the environment the daemon gave it,
# then points fake_agent.py at that vendor's script file. The wrapper sets
# FAKE_AGENT_SCRIPT itself, so the recorded env is exactly what the daemon passed.
WRAPPER = """#!{python}
import json, os, runpy, sys
with open({env_log!r}, "a") as f:
    f.write(json.dumps(dict(os.environ)) + "\\n")
os.environ["FAKE_AGENT_SCRIPT"] = {script!r}
sys.argv[0] = {fake!r}
runpy.run_path({fake!r}, run_name="__main__")
"""

CONFIG = """
home = "{home}"
env_allow = ["PATH", "HOME", "USER", "LANG", "TMPDIR", "SHELL"]
risky_classes = ["infra"]
review_only_classes = ["docs"]
max_workers = 3
worker_timeout_s = 60
verify_timeout_s = 30

{vendors}

[repos.demo]
path = "{repo}"
default_branch = "main"
writable_caches = ["{cache}"]
notes = "demo repo for daemon tests"

[repos.demo.verify]
test = "cat result.txt; grep -q good result.txt"

[routing]
feature = [
  {{ vendor = "codex", model = "c-small", effort = "low" }},
  {{ vendor = "claude", model = "k-mid", effort = "medium" }},
  {{ vendor = "agy", model = "g-big", effort = "high" }},
]
infra = [{{ vendor = "claude", model = "k-mid", effort = "medium" }}]
docs = [
  {{ vendor = "agy", model = "g-small", effort = "low" }},
  {{ vendor = "claude", model = "k-mid", effort = "low" }},
]
review = [
  {{ vendor = "claude", model = "k-rev", effort = "high" }},
  {{ vendor = "codex", model = "c-rev", effort = "high" }},
  {{ vendor = "agy", model = "g-rev", effort = "high" }},
]
compress = [{{ vendor = "agy", model = "g-tiny", effort = "low" }}]
"""

VENDOR_BLOCK = """[vendors.{name}]
bin = "{bin}"
max_concurrent = 1
max_runs_per_window = 1000
window_seconds = 18000
reserve_fraction = 0.0
"""


class FakeClock:
    """One instance is given to both the Store and the Daemon."""

    def __init__(self, start: float | None = None):
        self.now = time.time() if start is None else start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def git(cwd: Path, *args: str) -> str:
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main", *args],
        cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def fakes_dir(tmp: Path) -> Path:
    return Path(tmp) / "fakes"


def make_env(tmp: Path, clock=None) -> tuple[Config, Store, Path]:
    tmp = Path(tmp)
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("demo\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    fakes = fakes_dir(tmp)
    fakes.mkdir()
    blocks = []
    for v in VENDORS:
        wrapper = fakes / v
        wrapper.write_text(WRAPPER.format(
            python=sys.executable, env_log=str(fakes / f"{v}.env"),
            script=str(fakes / f"{v}.json"), fake=str(FAKE)))
        wrapper.chmod(0o755)
        script(tmp, v, [])
        blocks.append(VENDOR_BLOCK.format(name=v, bin=wrapper))
    (tmp / "cache").mkdir()
    cfg_path = tmp / "config.toml"
    cfg_path.write_text(CONFIG.format(home=tmp / "home", repo=repo, cache=tmp / "cache",
                                      vendors="\n".join(blocks)))
    cfg = load_config(cfg_path)
    store = Store(cfg.db_path, clock=clock or time.time)
    return cfg, store, repo


def script(tmp: Path, vendor: str, entries: list[dict]) -> None:
    """Set a vendor's behaviour: one entry consumed per invocation, the last one repeats."""
    path = fakes_dir(tmp) / f"{vendor}.json"
    path.write_text(json.dumps(entries))
    Path(str(path) + ".pos").unlink(missing_ok=True)


def calls(tmp: Path, vendor: str) -> list[dict]:
    """Every invocation of a vendor's fake: {'argv', 'stdin', 'cwd'}."""
    p = Path(str(fakes_dir(tmp) / f"{vendor}.json") + ".calls")
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def envs(tmp: Path, vendor: str) -> list[dict]:
    """The environment each invocation of a vendor's fake received from the daemon."""
    p = fakes_dir(tmp) / f"{vendor}.env"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def work(files: dict[str, str] | None = None, handoff: str | None = GOOD_HANDOFF,
         exit: int = 0, sleep: float = 0, stderr: str = "",
         run: list[list[str]] | None = None) -> dict:
    """A worker that writes `files` plus HANDOFF.md (unless handoff is None), then runs each
    argv in `run` in its working directory."""
    write = dict({"result.txt": "good\n"} if files is None else files)
    if handoff is not None:
        write["HANDOFF.md"] = handoff
    return {"exit": exit, "stdout": "", "stderr": stderr, "write": write, "sleep": sleep,
            "run": run or []}


# git as a worker would run it: no user or system config, no hooks, a fixed identity.
WORKER_GIT = ["/usr/bin/env", "GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_NOSYSTEM=1", "git",
              "-c", "core.hooksPath=/dev/null", "-c", "user.name=w", "-c", "user.email=w@w",
              "-c", "commit.gpgsign=false"]


def message(vendor: str, text: str, sleep: float = 0) -> dict:
    """A run whose final message is `text`, in the vendor's own output envelope."""
    if vendor == "codex":
        out = (json.dumps({"type": "item.completed",
                           "item": {"type": "agent_message", "text": text}}) + "\n"
               + json.dumps({"type": "turn.completed",
                             "usage": {"input_tokens": 10, "output_tokens": 5}}) + "\n")
    else:
        out = json.dumps({"type": "result", "is_error": False, "result": text,
                          "usage": {"input_tokens": 10, "output_tokens": 5}})
    return {"exit": 0, "stdout": out, "stderr": "", "write": {}, "sleep": sleep}


def verdict(vendor: str, approve: bool = True, reasons: list[str] | None = None,
            sleep: float = 0) -> dict:
    v = {"verdict": "approve" if approve else "changes", "reasons": reasons or []}
    return message(vendor, json.dumps(v), sleep=sleep)


def rate_limited() -> dict:
    return {"exit": 1, "stdout": "", "stderr": "Error: rate limit exceeded for this account\n",
            "write": {}, "sleep": 0}
