import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path

from .model import TRANSITIONS, InvalidTransition, Run, State, Task

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    cls TEXT NOT NULL,
    title TEXT NOT NULL,
    statement TEXT NOT NULL,
    acceptance TEXT NOT NULL,
    verify_cmd TEXT,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    ladder_step INTEGER NOT NULL DEFAULT 0,
    review_retries INTEGER NOT NULL DEFAULT 0,
    pinned_vendor TEXT,
    author_vendor TEXT,
    branch TEXT,
    worktree TEXT,
    summary TEXT NOT NULL DEFAULT '',
    last_failure TEXT NOT NULL DEFAULT '',
    pr_url TEXT,
    state_since REAL NOT NULL,
    created REAL NOT NULL,
    spec TEXT
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
CREATE TABLE IF NOT EXISTS task_deps (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    depends_on INTEGER NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (task_id, depends_on)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    vendor TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    pid INTEGER,
    started REAL NOT NULL,
    ended REAL,
    exit_code INTEGER,
    outcome TEXT,
    tokens INTEGER
);
CREATE INDEX IF NOT EXISTS runs_vendor_started ON runs(vendor, started);
CREATE TABLE IF NOT EXISTS cooldowns (
    vendor TEXT PRIMARY KEY,
    until REAL NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,          -- 'transition' | 'run' | 'cooldown'
    task_id INTEGER,
    run_id INTEGER,
    vendor TEXT,
    from_state TEXT,
    to_state TEXT,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_task ON ledger(task_id);
"""

# Columns that transition() and update() may set through **fields.
MUTABLE = frozenset({
    "repo", "cls", "title", "statement", "acceptance", "verify_cmd",
    "attempts", "ladder_step", "review_retries", "pinned_vendor", "author_vendor",
    "branch", "worktree", "summary", "last_failure", "pr_url",
})


def _task(row: sqlite3.Row, after: tuple[int, ...] = ()) -> Task:
    d = dict(row)
    d["state"] = State(d["state"])
    return Task(**d, after=after)


class Store:
    """SQLite-backed task queue and ledger. Safe to share between threads:
    one connection, every call serialised by a lock; writes use BEGIN IMMEDIATE
    so other processes (the CLI, the daemon) wait on the busy timeout."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(
            self.path, timeout=30, isolation_level=None, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=30000")
        with self._write() as db:
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    db.execute(stmt)
            # Upgrade a database made before tasks had a spec column.
            if "spec" not in {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}:
                db.execute("ALTER TABLE tasks ADD COLUMN spec TEXT")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _write(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _read(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    @staticmethod
    def _log(db, ts, kind, reason, task_id=None, run_id=None, vendor=None,
             from_state=None, to_state=None) -> None:
        db.execute(
            "INSERT INTO ledger (ts, kind, task_id, run_id, vendor, from_state, to_state, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ts, kind, task_id, run_id, vendor, from_state, to_state, reason),
        )

    @staticmethod
    def _check_fields(fields: dict) -> None:
        bad = set(fields) - MUTABLE
        if bad:
            raise TypeError(f"cannot set task field(s): {', '.join(sorted(bad))}")

    # Tasks

    def _insert_task(self, db, now, *, repo, cls, title, statement, acceptance, verify_cmd,
                     pinned_vendor=None, needs_approval=False, after=(), spec=None) -> int:
        """Inside a write transaction. An `after` id that does not exist raises KeyError."""
        state = State.AWAITING_APPROVAL if needs_approval else State.QUEUED
        after = sorted(set(after))
        for dep in after:
            if db.execute("SELECT 1 FROM tasks WHERE id = ?", (dep,)).fetchone() is None:
                raise KeyError(dep)
        cur = db.execute(
            "INSERT INTO tasks (repo, cls, title, statement, acceptance, verify_cmd,"
            " state, pinned_vendor, state_since, created, spec)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (repo, cls, title, statement, acceptance, verify_cmd,
             state.value, pinned_vendor, now, now, spec),
        )
        task_id = cur.lastrowid
        db.executemany("INSERT INTO task_deps (task_id, depends_on) VALUES (?, ?)",
                       [(task_id, dep) for dep in after])
        self._log(db, now, "transition", "added", task_id=task_id, to_state=state.value)
        return task_id

    def add_task(self, *, repo, cls, title, statement, acceptance, verify_cmd,
                 pinned_vendor=None, needs_approval=False, after=(), spec=None) -> Task:
        with self._write() as db:
            task_id = self._insert_task(
                db, self._clock(), repo=repo, cls=cls, title=title, statement=statement,
                acceptance=acceptance, verify_cmd=verify_cmd, pinned_vendor=pinned_vendor,
                needs_approval=needs_approval, after=after, spec=spec)
        return self.get(task_id)

    def add_tasks(self, specs: list[dict]) -> list[Task]:
        """Adds every task or none. Each dict holds add_task's keyword arguments, plus an
        optional `after_index`: positions of earlier entries in `specs` this one depends on."""
        now = self._clock()
        ids: list[int] = []
        with self._write() as db:
            for i, spec in enumerate(specs):
                kw = dict(spec)
                indexes = list(kw.pop("after_index", ()))
                bad = [j for j in indexes if not 0 <= j < i]
                if bad:
                    raise ValueError(f"entry {i}: after_index {bad} does not name an earlier entry")
                kw["after"] = [*kw.get("after", ()), *(ids[j] for j in indexes)]
                ids.append(self._insert_task(db, now, **kw))
        return [self.get(task_id) for task_id in ids]

    def _deps(self) -> dict[int, tuple[int, ...]]:
        deps: dict[int, list[int]] = {}
        for r in self._read("SELECT task_id, depends_on FROM task_deps ORDER BY task_id, depends_on"):
            deps.setdefault(r["task_id"], []).append(r["depends_on"])
        return {k: tuple(v) for k, v in deps.items()}

    def get(self, task_id: int) -> Task:
        rows = self._read("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if not rows:
            raise KeyError(task_id)
        deps = self._read("SELECT depends_on FROM task_deps WHERE task_id = ? ORDER BY depends_on",
                          (task_id,))
        return _task(rows[0], tuple(r[0] for r in deps))

    def list(self, states: Iterable[State] | None = None) -> list[Task]:
        if states is None:
            rows = self._read("SELECT * FROM tasks ORDER BY created, id")
        else:
            values = tuple(State(s).value for s in states)
            if not values:
                return []
            marks = ", ".join("?" * len(values))
            rows = self._read(
                f"SELECT * FROM tasks WHERE state IN ({marks}) ORDER BY created, id", values
            )
        deps = self._deps() if rows else {}
        return [_task(r, deps.get(r["id"], ())) for r in rows]

    def transition(self, task_id: int, to: State, *, reason: str, **fields) -> Task:
        self._check_fields(fields)
        to = State(to)
        now = self._clock()
        with self._write() as db:
            row = db.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            frm = State(row["state"])
            if to not in TRANSITIONS[frm]:
                raise InvalidTransition(f"task {task_id}: {frm} -> {to} not allowed")
            cols = {"state": to.value, "state_since": now, **fields}
            sets = ", ".join(f"{k} = ?" for k in cols)
            db.execute(f"UPDATE tasks SET {sets} WHERE id = ?", (*cols.values(), task_id))
            self._log(db, now, "transition", reason, task_id=task_id,
                      from_state=frm.value, to_state=to.value)
        return self.get(task_id)

    def update(self, task_id: int, **fields) -> Task:
        self._check_fields(fields)
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            with self._write() as db:
                cur = db.execute(
                    f"UPDATE tasks SET {sets} WHERE id = ?", (*fields.values(), task_id)
                )
                if cur.rowcount == 0:
                    raise KeyError(task_id)
        return self.get(task_id)

    # Runs

    def start_run(self, task_id, kind, attempt, vendor, model, effort) -> int:
        with self._write() as db:
            cur = db.execute(
                "INSERT INTO runs (task_id, kind, attempt, vendor, model, effort, started)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, kind, attempt, vendor, model, effort, self._clock()),
            )
            return cur.lastrowid

    def set_run_pid(self, run_id: int, pid: int) -> None:
        with self._write() as db:
            db.execute("UPDATE runs SET pid = ? WHERE id = ?", (pid, run_id))

    def finish_run(self, run_id, *, exit_code, outcome, tokens=None) -> None:
        now = self._clock()
        with self._write() as db:
            row = db.execute(
                "SELECT task_id, kind, vendor FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            db.execute(
                "UPDATE runs SET ended = ?, exit_code = ?, outcome = ?, tokens = ? WHERE id = ?",
                (now, exit_code, outcome, tokens, run_id),
            )
            self._log(db, now, "run", f"{row['kind']} run {outcome} (exit {exit_code})",
                      task_id=row["task_id"], run_id=run_id, vendor=row["vendor"])

    def runs(self, task_id: int) -> list[Run]:
        rows = self._read("SELECT * FROM runs WHERE task_id = ? ORDER BY id", (task_id,))
        return [Run(**dict(r)) for r in rows]

    def open_runs(self) -> list[Run]:
        rows = self._read("SELECT * FROM runs WHERE ended IS NULL ORDER BY id")
        return [Run(**dict(r)) for r in rows]

    def runs_since(self, vendor: str, since: float) -> int:
        rows = self._read(
            "SELECT COUNT(*) FROM runs WHERE vendor = ? AND started >= ?", (vendor, since)
        )
        return rows[0][0]

    # Cooldowns

    def set_cooldown(self, vendor: str, until: float, reason: str) -> None:
        """Extends a vendor's cooldown; never shortens a later one already set."""
        with self._write() as db:
            db.execute(
                "INSERT INTO cooldowns (vendor, until, reason) VALUES (?, ?, ?)"
                " ON CONFLICT(vendor) DO UPDATE SET until = excluded.until, reason = excluded.reason"
                " WHERE excluded.until > cooldowns.until",
                (vendor, until, reason),
            )
            self._log(db, self._clock(), "cooldown", reason, vendor=vendor)

    def cooldown_until(self, vendor: str) -> float | None:
        rows = self._read("SELECT until FROM cooldowns WHERE vendor = ?", (vendor,))
        return rows[0][0] if rows else None

    # Ledger

    def ledger(self, *, since: float | None = None, task_id: int | None = None) -> list[dict]:
        where, args = [], []
        if since is not None:
            where.append("ts >= ?")
            args.append(since)
        if task_id is not None:
            where.append("task_id = ?")
            args.append(task_id)
        sql = "SELECT * FROM ledger"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [dict(r) for r in self._read(sql + " ORDER BY id", tuple(args))]
