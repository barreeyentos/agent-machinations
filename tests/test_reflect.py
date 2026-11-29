import os
import tempfile
import unittest
from pathlib import Path

from machinations import reflect
from machinations.config import load_config
from machinations.model import State
from machinations.store import Store

CONFIG = """
home = "{home}"
[vendors.claude]
[vendors.codex]
{repos}
[routing]
feature = [{{ vendor = "codex", model = "m", effort = "low" }}]
reflect = [{{ vendor = "claude", model = "m", effort = "low" }}]
review = [{{ vendor = "claude", model = "m", effort = "low" }}]
compress = [{{ vendor = "claude", model = "m", effort = "low" }}]
"""
SELF = '[repos.self]\npath = "/tmp/r"\n[repos.self.verify]\ntest = "true"\n'


class ReflectTest(unittest.TestCase):
    def setup(self, repos=SELF):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name) / "home"
        path = Path(self.tmp.name) / "config.toml"
        path.write_text(CONFIG.format(home=home, repos=repos))
        self.cfg = load_config(path)
        self.store = Store(self.cfg.db_path)
        self.addCleanup(self.store.close)
        old = os.environ.get("MACH_CONFIG")
        os.environ["MACH_CONFIG"] = str(path)
        self.addCleanup(lambda: os.environ.pop("MACH_CONFIG") if old is None
                        else os.environ.__setitem__("MACH_CONFIG", old))

    def seed_failures(self):
        a = self.store.add_task(repo="self", cls="feature", title="a", statement="s",
                                acceptance="", verify_cmd="true")
        b = self.store.add_task(repo="self", cls="feature", title="b", statement="s",
                                acceptance="", verify_cmd="true")
        for t, vendor in ((a, "codex"), (b, "codex")):
            self.store.update(t.id, author_vendor=vendor)
            rid = self.store.start_run(t.id, "work", 1, vendor, "m", "low")
            self.store.finish_run(rid, exit_code=1, outcome="failed")
            self.store.transition(t.id, State.RUNNING, reason="dispatch")
            self.store.transition(t.id, State.QUEUED, reason="verify failed",
                                  last_failure="tests failed\nlong tail")
        self.store.transition(b.id, State.RUNNING, reason="dispatch")
        self.store.transition(b.id, State.ESCALATED, reason="attempts exhausted")
        self.store.set_cooldown("codex", 5.0, "rate limit")

    def tasks(self):
        return [t for t in self.store.list() if t.cls == "reflect"]

    def test_report_counts_retries_by_vendor(self):
        self.setup()
        self.seed_failures()
        r = reflect.build_failure_report(self.store, 0)
        self.assertIn("codex: 2 retries", r)
        self.assertIn("feature: 2 retries", r)
        self.assertIn("tests failed", r)
        self.assertNotIn("long tail", r)
        self.assertIn("attempts exhausted", r)
        self.assertIn("Rate-limit events", r)

    def test_report_capped(self):
        self.setup()
        for i in range(400):
            t = self.store.add_task(repo="self", cls="feature", title="t", statement="s",
                                    acceptance="", verify_cmd="true")
            self.store.update(t.id, last_failure=f"failure number {i} " + "x" * 80)
        self.assertLessEqual(len(reflect.build_failure_report(self.store, 0)), 6000)

    def test_main_adds_one_task(self):
        self.setup()
        self.seed_failures()
        self.assertEqual(reflect.main([]), 0)
        ts = self.tasks()
        self.assertEqual(len(ts), 1)
        self.assertEqual(ts[0].repo, "self")
        self.assertEqual(ts[0].verify_cmd, "@test")
        self.assertIn("tests failed", ts[0].statement)
        self.assertIn("config.example.toml", ts[0].statement)

    def test_no_failures_no_task(self):
        self.setup()
        self.assertEqual(reflect.main([]), 0)
        self.assertEqual(self.tasks(), [])

    def test_no_self_repo_no_task(self):
        self.setup(repos='[repos.other]\npath = "/tmp/o"\n')
        self.seed_failures_other = None
        t = self.store.add_task(repo="other", cls="feature", title="a", statement="s",
                                acceptance="", verify_cmd="true")
        self.store.update(t.id, last_failure="bad")
        self.assertEqual(reflect.main([]), 0)
        self.assertEqual(self.tasks(), [])


if __name__ == "__main__":
    unittest.main()
