import argparse
import re
import sys
import time
import tomllib
from pathlib import Path, PurePosixPath

from .briefs import REPO_DOCS, TEMPLATES
from .config import Config, ConfigError, default_config_path, load_config
from .model import TRANSITIONS, InvalidTransition, State
from .store import Store
from .update import UpdateError, update

PAUSE_FILE = "PAUSE"
KILL_FILE = "KILL"
WAKE_FILE = "wake"
PLAN_FIELDS = frozenset({"repo", "spec", "task"})
PLAN_TASK_FIELDS = ("key", "class", "title", "statement", "accept", "verify", "after", "vendor")
PLAN_KEY = re.compile(r"[a-z0-9-]+")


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


def _unknown_repo(cfg: Config, repo) -> str:
    return f"unknown repo {repo!r}; known: {', '.join(sorted(cfg.repos)) or 'none'}"


def _task_errors(cfg: Config, repo: str | None, cls: str, vendor: str | None,
                 verify: str | None) -> list[str]:
    """The checks `mach add` and `mach plan` share. `repo` is a known repo, or None to skip
    the checks that need one."""
    errors = []
    if cls not in cfg.routing:
        errors.append(f"unknown class {cls!r}; known: {', '.join(sorted(cfg.routing))}")
    if vendor is not None and vendor not in cfg.vendors:
        errors.append(f"unknown vendor {vendor!r}; known: {', '.join(sorted(cfg.vendors))}")
    elif vendor is not None and cls in cfg.routing:
        ladder = sorted({r.vendor for r in cfg.routing[cls]})
        if vendor not in ladder:
            errors.append(f"vendor {vendor!r} has no rung for class {cls!r}, so the task "
                          f"could never be dispatched; that class uses: {', '.join(ladder)}")
    if repo is not None and verify is not None and verify.startswith("@"):
        name = verify[1:]
        if name not in cfg.repos[repo].verify:
            errors.append(f"repo {repo!r} has no verify command named {name!r}")
    return errors


def _spec_error(spec) -> str | None:
    path = PurePosixPath(spec) if isinstance(spec, str) and spec.strip() else None
    if path is None or path.is_absolute() or ".." in path.parts:
        return f"spec must be a relative path inside the repo, got {spec!r}"
    return None


def _waiting_on(store: Store, t) -> list[int]:
    """The dependencies a queued task is still waiting for."""
    if t.state != State.QUEUED:
        return []
    return [dep for dep in t.after if store.get(dep).state != State.DONE]


def cmd_add(cfg, store, a):
    if a.repo not in cfg.repos:
        raise UserError(_unknown_repo(cfg, a.repo))
    errors = _task_errors(cfg, a.repo, a.cls, a.vendor, a.verify)
    if a.verify is None and a.cls not in cfg.review_only_classes:
        errors.append(f"--verify is required for class {a.cls!r}")
    if a.spec is not None and _spec_error(a.spec):
        errors.append(_spec_error(a.spec))
    after = ()
    if a.after is not None:
        try:
            after = tuple(int(x) for x in a.after.split(","))
        except ValueError:
            errors.append(f"--after takes task ids separated by commas, got {a.after!r}")
    if errors:
        raise UserError(errors[0])
    if a.file:
        try:
            statement = Path(a.file).expanduser().read_text()
        except OSError as e:
            raise UserError(f"cannot read {a.file}: {e}") from None
    else:
        statement = a.statement or a.title
    try:
        task = store.add_task(
            repo=a.repo, cls=a.cls, title=a.title, statement=statement,
            acceptance=a.accept or "", verify_cmd=a.verify, pinned_vendor=a.vendor,
            needs_approval=a.cls in cfg.risky_classes, after=after, spec=a.spec,
        )
    except KeyError as e:
        raise UserError(f"--after: no such task: {e.args[0]}") from None
    wake(cfg)
    print(task.id)


def _read_plan(cfg: Config, path: str) -> tuple[str, str | None, list[dict], list[int]]:
    """Reads and checks a task file. Returns the repo, the spec, the [[task]] tables and
    their indexes in dependency order. Raises UserError listing every problem found."""
    try:
        with open(Path(path).expanduser(), "rb") as f:
            raw = tomllib.load(f)
    except OSError as e:
        raise UserError(f"cannot read {path}: {e.strerror or e}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise UserError(f"{path}: invalid TOML: {e}") from None
    errors = [f"unknown top-level field {k!r}" for k in raw if k not in PLAN_FIELDS]
    repo = raw.get("repo")
    if repo is None:
        errors.append("missing required field 'repo'")
    elif not isinstance(repo, str) or repo not in cfg.repos:
        errors.append(_unknown_repo(cfg, repo))
        repo = None
    spec = raw.get("spec")
    if spec is not None and _spec_error(spec):
        errors.append(_spec_error(spec))
    tasks = raw.get("task", [])
    if not isinstance(tasks, list) or not all(isinstance(t, dict) for t in tasks):
        errors.append("task must be an array of tables, each starting with [[task]]")
        tasks = []
    elif not tasks:
        errors.append("no [[task]] entries")
    keys: dict[str, int] = {}
    deps: dict[int, list[str]] = {}
    labels = [f"task {i + 1}" + (f" ({t['key']})" if isinstance(t.get("key"), str) and t["key"]
                                 else "") for i, t in enumerate(tasks)]
    for i, t in enumerate(tasks):
        key = t.get("key")
        errs = [f"unknown field {k!r}" for k in t if k not in PLAN_TASK_FIELDS]
        ok = {}  # the string fields that are present and well-formed
        for name in ("key", "class", "title", "statement", "accept", "verify", "vendor"):
            value = t.get(name)
            if isinstance(value, str) and value.strip():
                ok[name] = value
            elif value is not None:
                errs.append(f"field {name!r} must be a non-empty string")
        review_only = ok.get("class") in cfg.review_only_classes
        for name in ("key", "class", "title", "statement", "accept", "verify"):
            if t.get(name) is None and not (review_only and name in ("accept", "verify")):
                errs.append(f"missing required field {name!r}")
        if "key" in ok:
            if not PLAN_KEY.fullmatch(key):
                errs.append(f"key {key!r} must match [a-z0-9-]+")
            elif key in keys:
                errs.append(f"duplicate key {key!r} (also task {keys[key] + 1})")
            else:
                keys[key] = i
        if "class" in ok:
            errs += _task_errors(cfg, repo, ok["class"], ok.get("vendor"), ok.get("verify"))
        after = t.get("after", [])
        if isinstance(after, list) and all(isinstance(k, str) for k in after):
            deps[i] = after
        else:
            errs.append("field 'after' must be a list of task keys")
        errors += [f"{labels[i]}: {e}" for e in errs]
    for i, after in deps.items():
        for k in after:
            if k not in keys:
                errors.append(f"{labels[i]}: after names undefined key {k!r}")
    # Dependency order: repeatedly take the first task, in file order, whose dependencies
    # are all placed. What is left is in a cycle or depends on one.
    graph = {i: {keys[k] for k in deps.get(i, []) if k in keys} for i in keys.values()}
    order: list[int] = []
    pending = sorted(graph)
    while ready := [i for i in pending if graph[i] <= set(order)]:
        order.append(ready[0])
        pending.remove(ready[0])
    while tail := [i for i in pending if not any(i in graph[j] for j in pending)]:
        pending = [i for i in pending if i not in tail]  # drop those only waiting on a cycle
    if pending:
        errors.append("dependency cycle among: " + ", ".join(tasks[i]["key"] for i in pending))
    if errors:
        raise UserError("\n".join(errors))
    return repo, spec, tasks, order


def cmd_plan(cfg, store, a):
    repo, spec, tasks, order = _read_plan(cfg, a.file)
    position = {tasks[i]["key"]: n for n, i in enumerate(order)}
    if a.dry_run:
        for i in order:
            after = tasks[i].get("after", [])
            print(tasks[i]["key"] + (f" (after {', '.join(after)})" if after else ""))
        return
    added = store.add_tasks([
        dict(repo=repo, cls=tasks[i]["class"], title=tasks[i]["title"],
             statement=tasks[i]["statement"], acceptance=tasks[i].get("accept", ""),
             verify_cmd=tasks[i].get("verify"), pinned_vendor=tasks[i].get("vendor"),
             needs_approval=tasks[i]["class"] in cfg.risky_classes, spec=spec,
             after_index=sorted({position[k] for k in tasks[i].get("after", [])}))
        for i in order
    ])
    wake(cfg)
    for i, task in zip(order, added):
        print(f"{tasks[i]['key']} -> {task.id}")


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
        waiting = _waiting_on(store, t)
        print(f"{t.id}\t{t.state}\t{t.cls}\t{t.repo}\t{t.attempts}\t{t.title}"
              + (f"\twaiting on {','.join(map(str, waiting))}" if waiting else ""))


def cmd_show(cfg, store, a):
    t = _get(store, a.id)
    for k, v in vars(t).items():
        if k == "after":
            v = ",".join(map(str, v)) or "none"
        print(f"{k}: {v}")
    waiting = _waiting_on(store, t)
    if waiting:
        print(f"waiting on: {','.join(map(str, waiting))}")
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


def cmd_update(cfg, store, a):
    try:
        update(store, pull=not a.no_pull, restart=a.restart)
    except UpdateError as e:
        raise UserError(str(e)) from None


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
    s.add_argument("--after", help="ids of tasks that must be done first, e.g. 3,4")
    s.add_argument("--spec", help="repo-relative path of the spec this task implements")
    s.set_defaults(fn=cmd_add)
    s = sub.add_parser("plan")
    s.add_argument("file")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_plan)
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
    s = sub.add_parser("update")
    s.add_argument("--no-pull", action="store_true", help="do not git pull the clone first")
    s.add_argument("--restart", action="store_true",
                   help="restart the daemon even if the code is unchanged or tasks are in progress")
    s.set_defaults(fn=cmd_update)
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
        for line in str(e).splitlines() or [""]:
            print(f"mach: {line}", file=sys.stderr)
        return 2
    finally:
        if store is not None:
            store.close()
