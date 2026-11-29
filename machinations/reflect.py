import sys
import time
from collections import Counter

from .config import ConfigError, default_config_path, load_config
from .model import State
from .store import Store

WINDOW_S = 7 * 86400
REPORT_CAP = 6000
NO_FAILURES = "No failures in this window."
INSTRUCTION = (
    "Propose changes to the routing table in `config.example.toml`, to the brief templates in "
    "`templates/`, or to per-repo verify config, backed by evidence from this report. "
    "Cite the numbers that motivate each change. Make no change the report does not support."
)
OPEN_STATES = (State.RUNNING.value, State.VERIFYING.value, State.REVIEWING.value)


def _first_line(text: str) -> str:
    text = text.strip()
    return text.splitlines()[0][:120] if text else ""


def build_failure_report(store: Store, since: float) -> str:
    tasks = {t.id: t for t in store.list()}
    ledger = store.ledger(since=since)
    retries = [e for e in ledger if e["kind"] == "transition"
               and e["to_state"] == State.QUEUED.value and e["from_state"] in OPEN_STATES
               and "rate limit" not in e["reason"].lower()
               and "rate-limit" not in e["reason"].lower()]
    escalations = [e for e in ledger if e["kind"] == "transition"
                   and e["to_state"] == State.ESCALATED.value]
    cooldowns = Counter(e["vendor"] for e in ledger if e["kind"] == "cooldown")
    by_class, by_vendor = Counter(), Counter()
    for e in retries:
        t = tasks.get(e["task_id"])
        if t:
            by_class[t.cls] += 1
            by_vendor[t.author_vendor or "unknown"] += 1
    runs_class, runs_vendor = Counter(), Counter()
    for r in store._read("SELECT t.cls AS cls, r.vendor AS vendor FROM runs r"
                         " JOIN tasks t ON t.id = r.task_id"
                         " WHERE r.kind = 'work' AND r.started >= ?", (since,)):
        runs_class[r["cls"]] += 1
        runs_vendor[r["vendor"]] += 1
    firsts = Counter(_first_line(t.last_failure) for t in tasks.values() if t.last_failure.strip())

    if not (retries or escalations or cooldowns or firsts):
        return NO_FAILURES

    def rows(counter, runs):
        return [f"- {k}: {n} retries over {runs.get(k, 0)} work runs"
                for k, n in counter.most_common()]

    out = ["# Failure report", "", "## Retries by class", *(rows(by_class, runs_class) or ["none"]),
           "", "## Retries by vendor", *(rows(by_vendor, runs_vendor) or ["none"]),
           "", "## Most common failure (first line)",
           *([f"- {n}x {line}" for line, n in firsts.most_common(10)] or ["none"]),
           "", "## Escalations"]
    for e in escalations:
        t = tasks.get(e["task_id"])
        out.append(f"- #{e['task_id']} {t.title if t else ''} [{t.cls if t else '?'}]: {e['reason']}")
    if not escalations:
        out.append("none")
    out += ["", "## Rate-limit events by vendor",
            *([f"- {v}: {n}" for v, n in cooldowns.most_common()] or ["none"])]
    return "\n".join(out)[:REPORT_CAP]


def main(argv=None) -> int:
    try:
        cfg = load_config(default_config_path())
    except ConfigError as e:
        print(f"reflect: {e}", file=sys.stderr)
        return 2
    if "self" not in cfg.repos:
        print("reflect: no repo named 'self' is registered; nothing to do")
        return 0
    store = Store(cfg.db_path)
    try:
        report = build_failure_report(store, time.time() - WINDOW_S)
        if report == NO_FAILURES:
            print("reflect: no failures in the last 7 days; no task added")
            return 0
        task = store.add_task(
            repo="self", cls="reflect", title="Weekly routing and brief review",
            statement=f"{report}\n\n{INSTRUCTION}", acceptance="", verify_cmd="@test",
            needs_approval="reflect" in cfg.risky_classes,
        )
        print(task.id)
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
