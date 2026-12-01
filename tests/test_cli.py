import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from machinations import briefs, cli
from machinations.config import load_config
from machinations.model import State
from machinations.store import Store

CONFIG = """
home = "{home}"
risky_classes = ["infra"]
review_only_classes = ["docs"]
[vendors.claude]
[vendors.codex]
[repos.r]
path = "/tmp/r"
[repos.r.verify]
test = "true"
[routing]
feature = [{{ vendor = "codex", model = "m", effort = "low" }}]
infra = [{{ vendor = "claude", model = "m", effort = "low" }}]
docs = [{{ vendor = "claude", model = "m", effort = "low" }}]
review = [{{ vendor = "claude", model = "m", effort = "low" }}]
compress = [{{ vendor = "claude", model = "m", effort = "low" }}]
"""


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        cfg_path = Path(self.tmp.name) / "config.toml"
        cfg_path.write_text(CONFIG.format(home=self.home))
        old = os.environ.get("MACH_CONFIG")
        os.environ["MACH_CONFIG"] = str(cfg_path)
        self.addCleanup(lambda: os.environ.pop("MACH_CONFIG") if old is None
                        else os.environ.__setitem__("MACH_CONFIG", old))
        self.cfg = load_config(cfg_path)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def store(self):
        s = Store(self.cfg.db_path)
        self.addCleanup(s.close)
        return s

    def add(self, cls="feature", *extra):
        code, out, _ = self.run_cli("add", "--repo", "r", "--class", cls,
                                    "--title", "T", "--verify", "true", *extra)
        self.assertEqual(code, 0)
        return int(out.strip())

    def test_add_requires_verify_for_feature(self):
        code, _, err = self.run_cli("add", "--repo", "r", "--class", "feature", "--title", "T")
        self.assertEqual(code, 2)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertEqual(self.store().list(), [])

    def test_add_docs_without_verify(self):
        code, out, _ = self.run_cli("add", "--repo", "r", "--class", "docs", "--title", "T")
        self.assertEqual(code, 0)
        t = self.store().get(int(out))
        self.assertEqual(t.state, State.QUEUED)
        self.assertIsNone(t.verify_cmd)

    def test_infra_awaits_approval(self):
        tid = self.add("infra")
        self.assertEqual(self.store().get(tid).state, State.AWAITING_APPROVAL)

    def test_unknown_repo_class_vendor_verify(self):
        for extra in (["--repo", "x", "--class", "feature", "--verify", "true"],
                      ["--repo", "r", "--class", "nope", "--verify", "true"],
                      ["--repo", "r", "--class", "feature", "--verify", "true", "--vendor", "zzz"],
                      ["--repo", "r", "--class", "feature", "--verify", "@nope"]):
            code, _, err = self.run_cli("add", "--title", "T", *extra)
            self.assertEqual(code, 2, extra)
            self.assertNotIn("Traceback", err)
        self.assertEqual(self.store().list(), [])

    def test_verify_alias_resolved(self):
        code, out, _ = self.run_cli("add", "--repo", "r", "--class", "feature",
                                    "--title", "T", "--verify", "@test", "--vendor", "codex")
        self.assertEqual(code, 0)
        t = self.store().get(int(out))
        self.assertEqual(t.verify_cmd, "@test")
        self.assertEqual(t.pinned_vendor, "codex")

    def test_add_rejects_a_vendor_not_on_the_class_ladder(self):
        code, _, err = self.run_cli("add", "--repo", "r", "--class", "feature", "--title", "T",
                                    "--verify", "true", "--vendor", "claude")
        self.assertEqual(code, 2)
        self.assertIn("claude", err)
        self.assertIn("feature", err)
        self.assertEqual(self.store().list(), [])

    def test_approve_requires_awaiting_approval(self):
        tid = self.add()  # queued
        s = self.store()
        s.transition(tid, State.ESCALATED, reason="x")
        code, _, err = self.run_cli("approve", str(tid))
        self.assertEqual(code, 2)
        self.assertIn("escalated", err)
        self.assertEqual(s.get(tid).state, State.ESCALATED)
        code, _, err = self.run_cli("approve", "99")
        self.assertEqual(code, 2)

    def test_approve_then_list(self):
        tid = self.add("infra")
        self.assertEqual(self.run_cli("approve", str(tid))[0], 0)
        code, out, _ = self.run_cli("list")
        self.assertIn("queued", out)

    def test_list_hides_done_and_cancelled(self):
        tid = self.add()
        self.run_cli("cancel", str(tid))
        self.assertEqual(self.run_cli("list")[1].strip(), "")
        self.assertIn("cancelled", self.run_cli("list", "--all")[1])
        self.assertIn("cancelled", self.run_cli("list", "--state", "cancelled")[1])

    def test_retry_queued_is_error(self):
        tid = self.add()
        code, _, err = self.run_cli("retry", str(tid))
        self.assertEqual(code, 2)
        self.assertIn("queued", err)

    def test_retry_escalated_resets(self):
        tid = self.add()
        s = self.store()
        s.transition(tid, State.ESCALATED, reason="x", attempts=3, review_retries=2)
        self.assertEqual(self.run_cli("retry", str(tid))[0], 0)
        t = s.get(tid)
        self.assertEqual((t.state, t.attempts, t.review_retries), (State.QUEUED, 0, 0))

    def test_retry_rebase_from_awaiting_human(self):
        tid = self.add()
        s = self.store()
        s.update(tid, branch="mach/1")
        s._db.execute("UPDATE tasks SET state='awaiting_human' WHERE id=?", (tid,))
        self.assertEqual(self.run_cli("retry", str(tid))[0], 2)
        self.assertEqual(self.run_cli("retry", str(tid), "--rebase")[0], 0)
        t = s.get(tid)
        self.assertEqual(t.state, State.QUEUED)
        self.assertIn("previous branch mach/1 went stale; redo on the current base", t.last_failure)

    def test_done_and_reject(self):
        tid = self.add()
        s = self.store()
        self.assertEqual(self.run_cli("done", str(tid))[0], 2)
        s._db.execute("UPDATE tasks SET state='awaiting_human' WHERE id=?", (tid,))
        self.assertEqual(self.run_cli("done", str(tid))[0], 0)
        self.assertEqual(s.get(tid).state, State.DONE)
        t2 = self.add("infra")
        self.assertEqual(self.run_cli("reject", str(t2))[0], 0)
        self.assertEqual(s.get(t2).state, State.CANCELLED)

    def test_missing_task(self):
        code, _, err = self.run_cli("show", "99")
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err)

    def test_show(self):
        tid = self.add()
        s = self.store()
        rid = s.start_run(tid, "work", 1, "codex", "m", "low")
        s.finish_run(rid, exit_code=0, outcome="ok")
        code, out, _ = self.run_cli("show", str(tid))
        self.assertEqual(code, 0)
        self.assertIn("state: queued", out)
        self.assertIn("added", out)
        self.assertIn(f"#{rid} work attempt=1 codex/m/low exit=0 outcome=ok", out)

    def test_pause_kill_resume(self):
        self.assertEqual(self.run_cli("pause", "--kill")[0], 0)
        self.assertTrue((self.home / cli.PAUSE_FILE).exists())
        self.assertTrue((self.home / cli.KILL_FILE).exists())
        self.assertIn("paused", self.run_cli("status")[1])
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertFalse((self.home / cli.PAUSE_FILE).exists())
        self.assertFalse((self.home / cli.KILL_FILE).exists())
        self.assertEqual(self.run_cli("resume")[0], 0)

    def test_pause_without_kill(self):
        self.run_cli("pause")
        self.assertTrue((self.home / "PAUSE").exists())
        self.assertFalse((self.home / "KILL").exists())

    def test_add_touches_wake(self):
        self.assertFalse((self.home / "wake").exists())
        self.add()
        self.assertTrue((self.home / "wake").exists())

    def test_statement_from_file(self):
        f = Path(self.tmp.name) / "s.md"
        f.write_text("do the thing")
        tid = self.add("feature", "--file", str(f))
        self.assertEqual(self.store().get(tid).statement, "do the thing")

    def test_status(self):
        self.add()
        self.store().set_cooldown("claude", 9e12, "rate limit")
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("queued", out)
        self.assertIn("claude", out)
        self.assertIn("running", out)

    def test_add_after_and_spec(self):
        a, b = self.add(), self.add()
        tid = self.add("feature", "--after", f"{b},{a}", "--spec", "docs/specs/x.md")
        t = self.store().get(tid)
        self.assertEqual((t.after, t.spec), ((a, b), "docs/specs/x.md"))

    def test_add_bad_after_or_spec_exits_2_and_adds_nothing(self):
        a = self.add()
        for extra in (["--after", f"{a},999"], ["--after", "x"], ["--after", ""],
                      ["--spec", "/abs/spec.md"], ["--spec", "../up.md"]):
            code, _, err = self.run_cli("add", "--repo", "r", "--class", "feature", "--title", "T",
                                        "--verify", "true", *extra)
            self.assertEqual(code, 2, extra)
            self.assertEqual(len(err.strip().splitlines()), 1, err)
            self.assertTrue(err.startswith("mach: "), err)
            self.assertNotIn("Traceback", err)
        self.assertIn("999", self.run_cli("add", "--repo", "r", "--class", "feature", "--title",
                                          "T", "--verify", "true", "--after", "999")[2])
        self.assertEqual([t.id for t in self.store().list()], [a])

    def test_list_shows_what_a_queued_task_waits_on(self):
        a, b, c = self.add(), self.add(), self.add()
        tid = self.add("feature", "--after", f"{a},{b},{c}")
        s = self.store()
        s.transition(a, State.CANCELLED, reason="x")
        s._db.execute("UPDATE tasks SET state='done' WHERE id=?", (c,))
        lines = {int(line.split("\t")[0]): line for line in self.run_cli("list")[1].splitlines()}
        self.assertTrue(lines[tid].endswith(f"waiting on {a},{b}"), lines[tid])
        self.assertNotIn("waiting", lines[b])

    def test_show_prints_after_and_spec(self):
        a = self.add()
        tid = self.add("feature", "--after", str(a), "--spec", "docs/s.md")
        out = self.run_cli("show", str(tid))[1]
        self.assertIn(f"after: {a}\n", out)
        self.assertIn("spec: docs/s.md\n", out)
        self.assertIn(f"waiting on: {a}\n", out)
        out = self.run_cli("show", str(a))[1]
        self.assertIn("after: none\n", out)
        self.assertNotIn("waiting on", out)



PLAN = """
repo = "r"
spec = "docs/specs/2026-11-30-reset.md"

[[task]]
key = "email"
class = "feature"
title = "Send reset email"
statement = "Email the link."
accept = "R4: the email holds the link."
verify = "@test"
after = ["token-model", "endpoint"]

[[task]]
key = "token-model"
class = "feature"
title = "Add reset token model"
statement = "Tokens with expiry."
accept = "R3: tokens expire after 30 minutes."
verify = "@test"
vendor = "codex"

[[task]]
key = "endpoint"
class = "infra"
title = "Reset endpoint"
statement = "POST /reset."
accept = "R1: the endpoint exists."
verify = "true"
after = ["token-model"]

[[task]]
key = "notes"
class = "docs"
title = "Document reset"
statement = "Write it up."
"""


class PlanTest(unittest.TestCase):
    setUp = CliTest.setUp
    run_cli = CliTest.run_cli
    store = CliTest.store

    def write(self, text):
        f = Path(self.tmp.name) / "plan.tasks.toml"
        f.write_text(text)
        return str(f)

    def errors(self, text, count=1):
        code, out, err = self.run_cli("plan", self.write(text))
        self.assertEqual(code, 2, err)
        self.assertEqual(out, "")
        lines = err.strip().splitlines()
        self.assertEqual(len(lines), count, err)
        for line in lines:
            self.assertTrue(line.startswith("mach: "), line)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.store().list(), [])
        return err

    def test_adds_in_dependency_order_and_prints_ids(self):
        code, out, err = self.run_cli("plan", self.write(PLAN))
        self.assertEqual((code, err), (0, ""))
        s = self.store()
        ids = {}
        for line in out.splitlines():
            key, tid = line.split(" -> ")
            ids[key] = int(tid)
        self.assertEqual(list(ids), ["token-model", "endpoint", "email", "notes"])
        self.assertEqual(sorted(ids.values()), list(ids.values()))
        tm, ep, em, notes = (s.get(ids[k]) for k in ids)
        self.assertEqual(em.after, tuple(sorted((tm.id, ep.id))))
        self.assertEqual(ep.after, (tm.id,))
        self.assertEqual((tm.after, notes.after), ((), ()))
        self.assertEqual({t.spec for t in (tm, ep, em, notes)}, {"docs/specs/2026-11-30-reset.md"})
        self.assertEqual((tm.cls, tm.title, tm.statement, tm.acceptance, tm.verify_cmd,
                          tm.pinned_vendor),
                         ("feature", "Add reset token model", "Tokens with expiry.",
                          "R3: tokens expire after 30 minutes.", "@test", "codex"))
        self.assertEqual((notes.verify_cmd, notes.acceptance), (None, ""))
        self.assertEqual(ep.state, State.AWAITING_APPROVAL)  # risky class
        self.assertEqual(tm.state, State.QUEUED)
        self.assertTrue((self.home / "wake").exists())

    def test_dry_run_prints_the_order_and_adds_nothing(self):
        code, out, err = self.run_cli("plan", self.write(PLAN), "--dry-run")
        self.assertEqual((code, err), (0, ""))
        keys = [line.split()[0] for line in out.splitlines()]
        self.assertEqual(keys, ["token-model", "endpoint", "email", "notes"])
        self.assertIn("email (after token-model, endpoint)", out)
        self.assertEqual(self.store().list(), [])
        self.assertFalse((self.home / "wake").exists())

    def test_each_error_class_is_reported(self):
        task = ('[[task]]\nkey = "a"\nclass = "feature"\ntitle = "T"\nstatement = "S"\n'
                'accept = "R1"\nverify = "@test"\n')
        cases = {
            "unknown repo \'nope\'": task.join(['repo = "nope"\n', ""]),
            "missing required field \'repo\'": task,
            "unknown class \'zzz\'": 'repo = "r"\n' + task.replace('"feature"', '"zzz"'),
            "unknown vendor \'zzz\'": 'repo = "r"\n' + task + 'vendor = "zzz"\n',
            "has no rung for class": 'repo = "r"\n' + task + 'vendor = "claude"\n',
            "no verify command named \'nope\'": 'repo = "r"\n' + task.replace("@test", "@nope"),
            "missing required field \'title\'": 'repo = "r"\n' + task.replace('title = "T"\n', ""),
            "duplicate key \'a\'": 'repo = "r"\n' + task + task,
            "key \'Bad_Key\' must match [a-z0-9-]+": 'repo = "r"\n' + task.replace('"a"', '"Bad_Key"'),
            "undefined key \'zz\'": 'repo = "r"\n' + task + 'after = ["zz"]\n',
            "unknown top-level field \'extra\'": 'repo = "r"\nextra = 1\n' + task,
            "unknown field \'priority\'": 'repo = "r"\n' + task + "priority = 1\n",
            "missing required field \'verify\'": 'repo = "r"\n' + task.replace('verify = "@test"\n', ""),
            "missing required field \'accept\'": 'repo = "r"\n' + task.replace('accept = "R1"\n', ""),
            "field \'after\' must be a list of task keys": 'repo = "r"\n' + task + 'after = "b"\n',
            "field \'title\' must be a non-empty string": 'repo = "r"\n' + task.replace('"T"', "3"),
            "spec must be a relative path inside the repo": 'repo = "r"\nspec = "/x.md"\n' + task,
            "no [[task]] entries": 'repo = "r"\n',
            "invalid TOML": 'repo = "r\n',
        }
        for expected, text in cases.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, self.errors(text))

    def test_cycles_are_reported(self):
        def t(key, after):
            return (f'[[task]]\nkey = "{key}"\nclass = "docs"\ntitle = "T"\nstatement = "S"\n'
                    f"after = {after!r}\n".replace("\'", '"'))
        err = self.errors('repo = "r"\n' + t("a", ["c"]) + t("b", ["a"]) + t("c", ["b"])
                          + t("d", ["a"]) + t("e", []))
        self.assertIn("dependency cycle among: a, b, c", err)
        err = self.errors('repo = "r"\n' + t("a", ["a"]))
        self.assertIn("dependency cycle among: a", err)

    def test_unreadable_file(self):
        code, _, err = self.run_cli("plan", str(Path(self.tmp.name) / "missing.toml"))
        self.assertEqual(code, 2)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertIn("cannot read", err)

    def test_every_error_in_a_file_is_reported_and_nothing_added(self):
        text = PLAN.replace('class = "infra"', 'class = "nope"').replace(
            'after = ["token-model"]', 'after = ["ghost"]')
        err = self.errors(text, count=2)
        self.assertIn("task 3 (endpoint): unknown class \'nope\'", err)
        self.assertIn("task 3 (endpoint): after names undefined key \'ghost\'", err)

    def test_failure_while_adding_leaves_no_tasks(self):
        real = Store._insert_task
        n = []

        def flaky(self, *a, **kw):
            n.append(1)
            if len(n) == 3:
                raise RuntimeError("disk on fire")
            return real(self, *a, **kw)

        with mock.patch.object(Store, "_insert_task", flaky), self.assertRaises(RuntimeError):
            self.run_cli("plan", self.write(PLAN))
        self.assertEqual(self.store().list(), [])


REPO_CONFIG = """
home = "{home}"
[vendors.claude]
[repos.app]
path = "{app}"
[repos.gone]
path = "{gone}"
[routing]
review = [{{ vendor = "claude", model = "m", effort = "low" }}]
compress = [{{ vendor = "claude", model = "m", effort = "low" }}]
"""
DOCS = [name for name, _ in briefs.REPO_DOCS]
STARTERS = briefs.TEMPLATES / "repo"


class RepoInitTest(unittest.TestCase):
    run_cli = CliTest.run_cli

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.app = root / "app"
        self.app.mkdir()
        cfg_path = root / "config.toml"
        cfg_path.write_text(REPO_CONFIG.format(home=root / "home", app=self.app, gone=root / "gone"))
        patcher = mock.patch.dict(os.environ, {"MACH_CONFIG": str(cfg_path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def init(self, *extra):
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("ran a process")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("ran a process")):
            return self.run_cli("repo", "init", *extra)

    def test_writes_all_seven_starters(self):
        code, out, err = self.init("app")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines(), [f"{n}: written" for n in DOCS])
        for n in DOCS:
            self.assertEqual((self.app / n).read_text(), (STARTERS / n).read_text(), n)
        self.assertEqual((self.app / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertNotIn("## Mobile", (self.app / "AGENTS.md").read_text())

    def test_second_run_skips_every_file(self):
        self.init("app")
        (self.app / "PITFALLS.md").write_text("mine\n")
        code, out, _ = self.init("app")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [f"{n}: exists, skipped" for n in DOCS])
        self.assertEqual((self.app / "PITFALLS.md").read_text(), "mine\n")

    def test_existing_agents_md_is_never_overwritten(self):
        (self.app / "AGENTS.md").write_text("my rules\n")
        for extra in ((), ("--mobile",)):
            code, out, _ = self.init("app", *extra)
            self.assertEqual(code, 0)
            self.assertEqual((self.app / "AGENTS.md").read_text(), "my rules\n")
            self.assertIn("AGENTS.md: exists, skipped", out.splitlines())
        self.assertIn("--mobile", out)
        self.assertIn("unchanged", out)
        self.assertIn(str(STARTERS / "AGENTS.mobile.md"), out)
        self.assertTrue((self.app / "VERIFY.md").exists())

    def test_mobile_appends_the_mobile_section(self):
        code, out, _ = self.init("app", "--mobile")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [f"{n}: written" for n in DOCS])
        self.assertEqual((self.app / "AGENTS.md").read_text(),
                         (STARTERS / "AGENTS.md").read_text() + "\n"
                         + (STARTERS / "AGENTS.mobile.md").read_text())

    def test_unknown_repo_or_missing_path_exits_2(self):
        for name in ("nope", "gone"):
            code, out, err = self.init(name)
            self.assertEqual(code, 2, name)
            self.assertEqual(out, "")
            self.assertEqual(len(err.strip().splitlines()), 1, err)
            self.assertIn(name, err)
        self.assertFalse((Path(self.tmp.name) / "gone").exists())


if __name__ == "__main__":
    unittest.main()
