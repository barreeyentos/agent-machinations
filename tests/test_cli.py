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
