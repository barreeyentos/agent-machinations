import subprocess
import sys
import time
from pathlib import Path

from .adapters.base import scrubbed_env
from .config import ConfigError, default_config_path, load_config
from .model import State
from .store import Store

WINDOW_S = 86400
NOTIFY_SCRIPT = (
    "on run argv\n"
    'display notification "Daily digest ready" with title "machinations" subtitle (item 1 of argv)\n'
    "end run"
)


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


def build_digest(store, cfg, since: float, now: float) -> str:
    out = [f"# machinations digest {time.strftime('%Y-%m-%d', time.localtime(now))}", ""]

    out.append("## Finished")
    done_ids = []
    for e in store.ledger(since=since):
        if e["kind"] == "transition" and e["to_state"] == State.DONE.value:
            done_ids.append(e["task_id"])
    lines = []
    for tid in dict.fromkeys(done_ids):
        t = store.get(tid)
        lines.append(f"- #{t.id} {t.title} ({t.repo}, {t.cls})" + (f" {t.pr_url}" if t.pr_url else ""))
    out += lines or ["none"]

    out += ["", "## Waiting on you"]
    lines = []
    for t in store.list([State.AWAITING_HUMAN]):
        where = t.pr_url or (f"branch {t.branch}" if t.branch else "no PR or branch recorded")
        lines.append(f"- #{t.id} {t.title} ({t.repo}): review {where}")
    for t in store.list([State.AWAITING_APPROVAL]):
        lines.append(f"- #{t.id} {t.title} ({t.repo}): needs `mach approve {t.id}`")
    out += lines or ["none"]

    out += ["", "## Escalated"]
    lines = []
    for t in store.list([State.ESCALATED]):
        reasons = [e["reason"] for e in store.ledger(task_id=t.id)
                   if e["kind"] == "transition" and e["to_state"] == State.ESCALATED.value]
        reason = reasons[-1] if reasons else _first_line(t.last_failure)
        detail = _first_line(t.last_failure)
        lines.append(f"- #{t.id} {t.title} ({t.repo}): {reason}"
                     + (f" | last failure: {detail}" if detail and detail != reason else ""))
    out += lines or ["none"]

    out += ["", "## Quota"]
    for name, v in sorted(cfg.vendors.items()):
        runs = store.runs_since(name, now - v.window_seconds)
        until = store.cooldown_until(name)
        cool = f"cooldown until {_when(until)}" if until and until > now else "no cooldown"
        out.append(f"- {name}: {runs}/{v.max_runs_per_window} runs in window, {cool}")
    return "\n".join(out) + "\n"


def notify(path: Path, env_allow: list[str]) -> None:
    """The only place that shows a notification. The path travels as an argv item."""
    subprocess.run(
        ["osascript", "-e", NOTIFY_SCRIPT, str(path)],
        env=scrubbed_env(env_allow), capture_output=True, timeout=30, check=False,
    )


def main(argv=None) -> int:
    try:
        cfg = load_config(default_config_path())
    except ConfigError as e:
        print(f"digest: {e}", file=sys.stderr)
        return 2
    store = Store(cfg.db_path)
    try:
        now = time.time()
        text = build_digest(store, cfg, now - WINDOW_S, now)
    finally:
        store.close()
    folder = cfg.home / "digests"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (time.strftime("%Y-%m-%d", time.localtime(now)) + ".md")
    path.write_text(text)
    try:
        notify(path, cfg.env_allow)
    except Exception as e:
        print(f"digest: notification failed: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
