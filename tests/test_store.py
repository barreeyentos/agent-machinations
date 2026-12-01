import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from machinations.model import TRANSITIONS, InvalidTransition, State
from machinations.store import Store

ARGS = dict(
    repo="self",
    cls="feature",
    title="t",
    statement="do it",
    acceptance="it is done",
    verify_cmd="@test",
)

# The schema before task dependencies and spec paths, kept verbatim to test the upgrade.
OLD_SCHEMA = """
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
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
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


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "mach.db"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_new_task_starts_queued_with_defaults(self):
        t = self.store.add_task(**ARGS)
        self.assertEqual(t.state, State.QUEUED)
        self.assertEqual((t.attempts, t.ladder_step, t.review_retries), (0, 0, 0))
        self.assertEqual((t.summary, t.last_failure), ("", ""))
        self.assertIsNone(t.pr_url)
        self.assertEqual(self.store.get(t.id), t)

    def test_risky_task_starts_awaiting_approval(self):
        t = self.store.add_task(**ARGS, needs_approval=True)
        self.assertEqual(t.state, State.AWAITING_APPROVAL)

    def test_get_missing_raises_keyerror(self):
        with self.assertRaises(KeyError):
            self.store.get(999)

    def test_invalid_transition_raises_and_changes_nothing(self):
        t = self.store.add_task(**ARGS)
        with self.assertRaises(InvalidTransition):
            self.store.transition(t.id, State.DONE, reason="x")
        self.assertEqual(self.store.get(t.id).state, State.QUEUED)
        self.assertEqual(len(self.store.ledger(task_id=t.id)), 1)  # the add only

    def test_transition_writes_ledger_and_fields(self):
        t = self.store.add_task(**ARGS)
        t = self.store.transition(
            t.id, State.RUNNING, reason="dispatch", attempts=1, author_vendor="codex"
        )
        self.assertEqual((t.attempts, t.author_vendor), (1, "codex"))
        row = self.store.ledger(task_id=t.id)[-1]
        self.assertEqual(row["to_state"], "running")
        self.assertEqual(row["from_state"], "queued")
        self.assertEqual(row["reason"], "dispatch")

    def test_transition_unknown_field_raises(self):
        t = self.store.add_task(**ARGS)
        with self.assertRaises(TypeError):
            self.store.transition(t.id, State.RUNNING, reason="x", bogus=1)
        self.assertEqual(self.store.get(t.id).state, State.QUEUED)

    def test_update_changes_fields_not_state(self):
        t = self.store.add_task(**ARGS)
        t = self.store.update(t.id, summary="s", branch="mach/1-a1")
        self.assertEqual((t.summary, t.branch, t.state), ("s", "mach/1-a1", State.QUEUED))
        with self.assertRaises(TypeError):
            self.store.update(t.id, state=State.DONE)

    def test_list_filters_states_oldest_first(self):
        a = self.store.add_task(**ARGS)
        b = self.store.add_task(**ARGS, needs_approval=True)
        c = self.store.add_task(**ARGS)
        self.assertEqual([t.id for t in self.store.list()], [a.id, b.id, c.id])
        self.assertEqual([t.id for t in self.store.list([State.QUEUED])], [a.id, c.id])

    def test_every_state_has_a_transitions_entry(self):
        self.assertEqual(set(TRANSITIONS), set(State))
        self.assertEqual(TRANSITIONS[State.DONE], frozenset())
        self.assertEqual(TRANSITIONS[State.CANCELLED], frozenset())
        for s, targets in TRANSITIONS.items():
            self.assertIsInstance(targets, frozenset)
            if s not in (State.DONE, State.CANCELLED):
                self.assertIn(State.CANCELLED, targets)
        self.assertEqual(State.AWAITING_HUMAN.value, "awaiting_human")

    def test_runs_lifecycle(self):
        t = self.store.add_task(**ARGS)
        rid = self.store.start_run(t.id, "work", 1, "codex", "m", "low")
        self.store.set_run_pid(rid, 4242)
        [run] = self.store.open_runs()
        self.assertEqual((run.id, run.pid, run.kind, run.vendor), (rid, 4242, "work", "codex"))
        self.assertIsNone(run.ended)
        self.store.finish_run(rid, exit_code=0, outcome="ok", tokens=12)
        self.assertEqual(self.store.open_runs(), [])
        row = self.store.ledger(task_id=t.id)[-1]
        self.assertEqual((row["run_id"], row["vendor"]), (rid, "codex"))

    def test_runs_lists_only_that_task_in_order(self):
        a = self.store.add_task(**ARGS)
        b = self.store.add_task(**ARGS)
        r1 = self.store.start_run(a.id, "work", 1, "codex", "m", "low")
        self.store.start_run(b.id, "work", 1, "claude", "m", "low")
        r3 = self.store.start_run(a.id, "review", 1, "claude", "m", "high")
        self.store.finish_run(r1, exit_code=0, outcome="ok")
        runs = self.store.runs(a.id)
        self.assertEqual([(r.id, r.kind) for r in runs], [(r1, "work"), (r3, "review")])
        self.assertEqual((runs[0].outcome, runs[1].outcome), ("ok", None))
        self.assertEqual(self.store.runs(999), [])

    def test_runs_since_counts_only_that_vendor_in_window(self):
        now = [1000.0]
        store = Store(Path(self.tmp.name) / "clock.db", clock=lambda: now[0])
        t = store.add_task(**ARGS)
        store.start_run(t.id, "work", 1, "codex", "m", "low")
        now[0] = 2000.0
        store.start_run(t.id, "work", 2, "codex", "m", "low")
        store.start_run(t.id, "review", 2, "claude", "m", "low")
        self.assertEqual(store.runs_since("codex", 1500.0), 1)
        self.assertEqual(store.runs_since("codex", 0.0), 2)
        self.assertEqual(store.runs_since("claude", 1500.0), 1)
        self.assertEqual(store.runs_since("agy", 0.0), 0)
        store.close()

    def test_cooldown_roundtrip(self):
        self.assertIsNone(self.store.cooldown_until("claude"))
        self.store.set_cooldown("claude", 5000.0, "rate limited")
        self.assertEqual(self.store.cooldown_until("claude"), 5000.0)
        self.store.set_cooldown("claude", 6000.0, "again")
        self.assertEqual(self.store.cooldown_until("claude"), 6000.0)
        self.assertIsNone(self.store.cooldown_until("codex"))
        row = self.store.ledger()[-1]
        self.assertEqual((row["vendor"], row["reason"]), ("claude", "again"))

    def test_cooldown_is_never_shortened(self):
        self.store.set_cooldown("claude", 9000.0, "long reset reported")
        self.store.set_cooldown("claude", 5000.0, "default backoff")
        self.assertEqual(self.store.cooldown_until("claude"), 9000.0)
        self.assertEqual(self.store.ledger()[-1]["reason"], "default backoff")  # still logged

    def test_ledger_since_filter(self):
        now = [100.0]
        store = Store(Path(self.tmp.name) / "clock.db", clock=lambda: now[0])
        t = store.add_task(**ARGS)
        now[0] = 200.0
        store.transition(t.id, State.RUNNING, reason="dispatch")
        self.assertEqual([r["to_state"] for r in store.ledger(since=150.0)], ["running"])
        self.assertEqual(store.get(t.id).state_since, 200.0)
        self.assertEqual(store.get(t.id).created, 100.0)
        store.close()

    def test_reopen_same_file_keeps_tasks(self):
        t = self.store.add_task(**ARGS)
        self.store.set_cooldown("agy", 10.0, "x")
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get(t.id), t)
        self.assertEqual(self.store.cooldown_until("agy"), 10.0)

    def test_after_and_spec_round_trip(self):
        a = self.store.add_task(**ARGS)
        b = self.store.add_task(**ARGS)
        c = self.store.add_task(**ARGS, after=(b.id, a.id), spec="docs/specs/x.md")
        self.assertEqual(c.after, (a.id, b.id))
        self.assertEqual(c.spec, "docs/specs/x.md")
        self.assertEqual((a.after, a.spec), ((), None))
        self.assertEqual(self.store.get(c.id), c)
        self.assertEqual([t.after for t in self.store.list()], [(), (), (a.id, b.id)])
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get(c.id), c)

    def test_unknown_after_id_raises_keyerror_and_adds_nothing(self):
        a = self.store.add_task(**ARGS)
        with self.assertRaises(KeyError):
            self.store.add_task(**ARGS, after=(a.id, 999))
        self.assertEqual([t.id for t in self.store.list()], [a.id])

    def test_add_tasks_links_by_index_in_one_go(self):
        old = self.store.add_task(**ARGS)
        added = self.store.add_tasks([
            dict(ARGS, title="first", spec="s.md"),
            dict(ARGS, title="second", after_index=[0], after=[old.id]),
            dict(ARGS, title="third", after_index=[0, 1], needs_approval=True),
        ])
        first, second, third = added
        self.assertEqual([t.title for t in added], ["first", "second", "third"])
        self.assertEqual(first.after, ())
        self.assertEqual(second.after, tuple(sorted((old.id, first.id))))
        self.assertEqual(third.after, (first.id, second.id))
        self.assertEqual(third.state, State.AWAITING_APPROVAL)
        self.assertEqual(first.spec, "s.md")
        self.assertEqual(self.store.get(third.id), third)

    def test_add_tasks_is_all_or_nothing(self):
        bad_entries = (
            dict(ARGS, after=[999]),            # unknown id
            dict(ARGS, after_index=[2]),        # not an earlier entry
            dict(ARGS, bogus=1),                # unknown field
            {"repo": "self"},                   # missing fields
        )
        for bad in bad_entries:
            with self.subTest(bad=bad), self.assertRaises((KeyError, ValueError, TypeError)):
                self.store.add_tasks([dict(ARGS), bad, dict(ARGS, after_index=[0])])
            self.assertEqual(self.store.list(), [])
            self.assertEqual(self.store.ledger(), [])

    def test_old_schema_database_is_upgraded_in_place(self):
        self.store.close()
        path = Path(self.tmp.name) / "old.db"
        db = sqlite3.connect(path)
        db.executescript(OLD_SCHEMA)
        db.execute("INSERT INTO tasks (repo, cls, title, statement, acceptance, verify_cmd, state,"
                   " state_since, created) VALUES ('self', 'feature', 'old', 's', 'a', '@test',"
                   " 'queued', 1.0, 1.0)")
        db.commit()
        db.close()
        self.store = Store(path)
        [old] = self.store.list()
        self.assertEqual((old.title, old.state, old.after, old.spec),
                         ("old", State.QUEUED, (), None))
        new = self.store.add_task(**ARGS, after=(old.id,), spec="docs/s.md")
        self.assertEqual((new.after, new.spec), ((old.id,), "docs/s.md"))
        self.store.close()
        self.store = Store(path)  # a second open finds it already upgraded
        self.assertEqual(self.store.get(new.id), new)
        self.assertEqual(self.store.get(old.id), old)

    def test_concurrent_transitions_from_threads_do_not_corrupt(self):
        tasks = [self.store.add_task(**ARGS) for _ in range(50)]
        wins = []
        errors = []

        def worker():
            for t in tasks:
                try:
                    self.store.transition(t.id, State.RUNNING, reason="dispatch", attempts=1)
                    wins.append(t.id)
                except InvalidTransition:
                    pass
                except Exception as e:  # anything else is corruption
                    errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(wins), sorted(t.id for t in tasks))
        self.assertEqual(len(self.store.list([State.RUNNING])), 50)
        for t in tasks:
            self.assertEqual(len(self.store.ledger(task_id=t.id)), 2)


if __name__ == "__main__":
    unittest.main()
