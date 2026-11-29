import argparse
import sys
import time
from pathlib import Path

from .briefs import REPO_DOCS, TEMPLATES
from .config import Config, ConfigError, default_config_path, load_config
from .model import TRANSITIONS, InvalidTransition, State
from .store import Store

PAUSE_FILE = "PAUSE"
KILL_FILE = "KILL"
WAKE_FILE = "wake"


class UserError(Exception):
    pass


def wake(cfg: Config) -> None:
    cfg.home.mkdir(parents=True, exist_ok=True)
    (cfg.home / WAKE_FILE).touch()


def _get(store: Store, task_id: int):
    try:
        return store.get(task_id)
    except KeyError:
        raise UserError(f"no such task: {task_id}") from None


def _move(store: Store, task_id: int, to: State, reason: str, **fields):
    try:
        return store.transition(task_id, to, reason=reason, **fields)
    except KeyError:
        raise UserError(f"no such task: {task_id}") from None
    except InvalidTransition:
        cur = store.get(task_id).state
        raise UserError(f"task {task_id} is {cur}; cannot go to {to}") from None


def cmd_add(cfg, store, a):
    if a.repo not in cfg.repos:
        raise UserError(f"unknown repo {a.repo!r}; known: {', '.join(sorted(cfg.repos)) or 'none'}")
    if a.cls not in cfg.routing:
        raise UserError(f"unknown class {a.cls!r}; known: {', '.join(sorted(cfg.routing))}")
    if a.vendor is not None and a.vendor not in cfg.vendors:
        raise UserError(f"unknown vendor {a.vendor!r}; known: {', '.join(sorted(cfg.vendors))}")
    if a.vendor is not None:
        ladder = sorted({r.vendor for r in cfg.routing[a.cls]})
        if a.vendor not in ladder:
            raise UserError(f"vendor {a.vendor!r} has no rung for class {a.cls!r}, so the task "
                            f"could never be dispatched; that class uses: {', '.join(ladder)}")
    if a.verify is None and a.cls not in cfg.review_only_classes:
        raise UserError(f"--verify is required for class {a.cls!r}")
    if a.verify is not None and a.verify.startswith("@"):
        name = a.verify[1:]
        if name not in cfg.repos[a.repo].verify:
            raise UserError(f"repo {a.repo!r} has no verify command named {name!r}")
    if a.file:
        try:
            statement = Path(a.file).expanduser().read_text()
        except OSError as e:
            raise UserError(f"cannot read {a.file}: {e}") from None
    else:
        statement = a.statement or a.title
    task = store.add_task(
        repo=a.repo, cls=a.cls, title=a.title, statement=statement,
        acceptance=a.accept or "", verify_cmd=a.verify, pinned_vendor=a.vendor,
        needs_approval=a.cls in cfg.risky_classes,
    )
    wake(cfg)
    print(task.id)


def cmd_list(cfg, store, a):
    if a.state:
        try:
            tasks = store.list([State(a.state)])
        except ValueError:
            raise UserError(f"unknown state {a.state!r}") from None
    else:
        tasks = store.list()
        if not a.all:
            tasks = [t for t in tasks if t.state not in (State.DONE, State.CANCELLED)]
    for t in tasks:
        print(f"{t.id}\t{t.state}\t{t.cls}\t{t.repo}\t{t.attempts}\t{t.title}")


def cmd_show(cfg, store, a):
    t = _get(store, a.id)
    for k, v in vars(t).items():
        print(f"{k}: {v}")
    print("runs:")
    for r in store.runs(a.id):
        print(f"  #{r.id} {r.kind} attempt={r.attempt} {r.vendor}/{r.model}/{r.effort}"
              f" exit={r.exit_code} outcome={r.outcome}")
    print("ledger:")
    for e in store.ledger(task_id=a.id):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e["ts"]))
        arrow = f" {e['from_state']}->{e['to_state']}" if e["kind"] == "transition" else ""
        print(f"  {ts} {e['kind']}{arrow} {e['reason']}")


def cmd_approve(cfg, store, a):
    t = _get(store, a.id)
    if t.state != State.AWAITING_APPROVAL:
        raise UserError(f"task {a.id} is {t.state}; only an awaiting_approval task can be approved")
    _move(store, a.id, State.QUEUED, "approved by human")
    wake(cfg)


def cmd_cancel(cfg, store, a):
    _move(store, a.id, State.CANCELLED, f"{a.command} by human")


def cmd_retry(cfg, store, a):
    t = _get(store, a.id)
    fields = {"attempts": 0, "review_retries": 0}
    if a.rebase and t.state == State.AWAITING_HUMAN:
        note = f"previous branch {t.branch} went stale; redo on the current base"
        fields["last_failure"] = f"{t.last_failure}\n{note}" if t.last_failure else note
    elif t.state != State.ESCALATED:
        raise UserError(f"task {a.id} is {t.state}; cannot retry"
                        + ("" if a.rebase else " (awaiting_human needs --rebase)" if t.state == State.AWAITING_HUMAN else ""))
    _move(store, a.id, State.QUEUED, "retried by human", **fields)
    wake(cfg)


def cmd_done(cfg, store, a):
    _move(store, a.id, State.DONE, "marked done by human")


def cmd_pause(cfg, store, a):
    cfg.home.mkdir(parents=True, exist_ok=True)
    (cfg.home / PAUSE_FILE).touch()
    if a.kill:
        (cfg.home / KILL_FILE).touch()


def cmd_resume(cfg, store, a):
    (cfg.home / PAUSE_FILE).unlink(missing_ok=True)
    (cfg.home / KILL_FILE).unlink(missing_ok=True)
    wake(cfg)


def cmd_status(cfg, store, a):
    paused = (cfg.home / PAUSE_FILE).exists()
    killed = (cfg.home / KILL_FILE).exists()
    print("paused: " + ("yes" + (" (kill)" if killed else "") if paused else "no"))
    counts = {s: 0 for s in State}
    for t in store.list():
        counts[t.state] += 1
    for s, n in counts.items():
        print(f"{s}: {n}")
    now = time.time()
    for name, v in sorted(cfg.vendors.items()):
        runs = store.runs_since(name, now - v.window_seconds)
        until = store.cooldown_until(name)
        cool = f"cooldown until {time.strftime('%H:%M:%S', time.localtime(until))}" \
            if until and until > now else "no cooldown"
        print(f"vendor {name}: {runs} runs in window, {cool}")


def cmd_repo_init(cfg, store, a):
    """Write the starter repo documents that do not exist yet. Never overwrites; runs no git."""
    if a.name not in cfg.repos:
        raise UserError(f"unknown repo {a.name!r}; known: {', '.join(sorted(cfg.repos)) or 'none'}")
    root = cfg.repos[a.name].path
    if not root.is_dir():
        raise UserError(f"repo {a.name!r} path does not exist: {root}")
    starters = TEMPLATES / "repo"
    mobile = starters / "AGENTS.mobile.md"
    for name, _ in REPO_DOCS:
        text = (starters / name).read_text()
        if name == "AGENTS.md" and a.mobile:
            text += "\n" + mobile.read_text()
        try:
            with open(root / name, "x") as f:  # exclusive create: an existing file is kept
                f.write(text)
        except FileExistsError:
            print(f"{name}: exists, skipped")
            if name == "AGENTS.md" and a.mobile:
                print(f"AGENTS.md left unchanged by --mobile; the mobile section is in {mobile}")
            continue
        print(f"{name}: written")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mach")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("add")
    s.add_argument("--repo", required=True)
    s.add_argument("--class", dest="cls", required=True)
    s.add_argument("--title", required=True)
    g = s.add_mutually_exclusive_group()
    g.add_argument("--statement")
    g.add_argument("--file")
    s.add_argument("--accept")
    s.add_argument("--verify")
    s.add_argument("--vendor")
    s.set_defaults(fn=cmd_add)
    s = sub.add_parser("list")
    s.add_argument("--state")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_list)
    for name, fn in (("show", cmd_show), ("approve", cmd_approve), ("reject", cmd_cancel),
                     ("cancel", cmd_cancel), ("done", cmd_done), ("retry", cmd_retry)):
        s = sub.add_parser(name)
        s.add_argument("id", type=int)
        if name == "retry":
            s.add_argument("--rebase", action="store_true")
        s.set_defaults(fn=fn)
    s = sub.add_parser("pause")
    s.add_argument("--kill", action="store_true")
    s.set_defaults(fn=cmd_pause)
    sub.add_parser("resume").set_defaults(fn=cmd_resume)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    repo = sub.add_parser("repo").add_subparsers(dest="repo_command", required=True)
    s = repo.add_parser("init")
    s.add_argument("name")
    s.add_argument("--mobile", action="store_true")
    s.set_defaults(fn=cmd_repo_init)
    return p


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2
    store = None
    try:
        cfg = load_config(default_config_path())
        store = Store(cfg.db_path)
        args.fn(cfg, store, args)
        return 0
    except (UserError, ConfigError) as e:
        print(f"mach: {e}", file=sys.stderr)
        return 2
    finally:
        if store is not None:
            store.close()
