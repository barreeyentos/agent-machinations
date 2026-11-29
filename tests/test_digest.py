import contextlib
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from machinations import digest
from machinations.config import load_config
from machinations.model import State
from machinations.store import Store

CONFIG = """
home = "{home}"
[vendors.claude]
max_runs_per_window = 10
[vendors.codex]
[repos.self]
path = "/tmp/r"
[routing]
feature = [{{ vendor = "codex", model = "m", effort = "low" }}]
review = [{{ vendor = "claude", model = "m", effort = "low" }}]
compress = [{{ vendor = "claude", model = "m", effort = "low" }}]
"""


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class DigestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        path = Path(self.tmp.name) / "config.toml"
        path.write_text(CONFIG.format(home=self.home))
        self.cfg = load_config(path)
        self.clock = Clock()
        self.store = Store(self.cfg.db_path, clock=self.clock)
        self.addCleanup(self.store.close)
        old = os.environ.get("MACH_CONFIG")
        os.environ["MACH_CONFIG"] = str(path)
        self.addCleanup(lambda: os.environ.pop("MACH_CONFIG") if old is None
                        else os.environ.__setitem__("MACH_CONFIG", old))

    def task(self, title, state=None, **fields):
        t = self.store.add_task(repo="self", cls="feature", title=title, statement="s",
                                acceptance="", verify_cmd="true")
        path = {
            State.AWAITING_HUMAN: [State.RUNNING, State.REVIEWING, State.AWAITING_HUMAN],
            State.ESCALATED: [State.RUNNING, State.ESCALATED],
            State.DONE: [State.RUNNING, State.REVIEWING, State.AWAITING_HUMAN, State.DONE],
        }.get(state, [])
        for i, s in enumerate(path):
            extra = fields if i == len(path) - 1 else {}
            t = self.store.transition(t.id, s, reason="step", **extra)
        return t

    def test_sections_and_content(self):
        self.task("shipped", State.DONE)
        self.task("branchy", State.AWAITING_HUMAN, branch="mach/5-x")
        self.task("prd", State.AWAITING_HUMAN, pr_url="https://example/pr/1")
        self.store.add_task(repo="self", cls="feature", title="needs ok", statement="s",
                            acceptance="", verify_cmd="true", needs_approval=True)
        self.task("broken", State.ESCALATED, last_failure="boom\nmore")
        self.store.set_cooldown("claude", self.clock.t + 600, "rate limit")
        text = digest.build_digest(self.store, self.cfg, self.clock.t - 100, self.clock.t)
        for head in ("Finished", "Waiting on you", "Escalated", "Quota"):
            self.assertIn(head, text)
        self.assertIn("shipped", text)
        self.assertIn("mach/5-x", text)
        self.assertIn("https://example/pr/1", text)
        self.assertIn("needs ok", text)
        self.assertIn("broken", text)
        self.assertIn("boom", text)
        self.assertIn("claude", text)
        self.assertIn("cooldown", text)
        self.assertIn("/10", text)

    def test_empty_digest(self):
        text = digest.build_digest(self.store, self.cfg, 0, self.clock.t)
        self.assertEqual(text.count("none"), 3)

    def test_main_writes_file_even_if_notifier_raises(self):
        self.clock.t = time.time()
        self.task("shipped", State.DONE)
        with mock.patch.object(digest, "notify", side_effect=OSError("no osascript")):
            with contextlib.redirect_stderr(io.StringIO()):
                code = digest.main([])
        self.assertEqual(code, 0)
        files = list((self.home / "digests").glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertIn("shipped", files[0].read_text())

    def test_main_notifies_with_path(self):
        with mock.patch.object(digest, "notify") as n:
            digest.main([])
        n.assert_called_once()
        self.assertTrue(str(n.call_args.args[0]).endswith(".md"))

    def test_notify_passes_path_as_argv_not_in_script(self):
        with mock.patch.object(digest.subprocess, "run") as run:
            digest.notify(Path("/tmp/a b\"; quit.md"), ["PATH"])
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "osascript")
        self.assertEqual(argv[-1], "/tmp/a b\"; quit.md")
        self.assertNotIn("quit.md", " ".join(argv[:-1]))


if __name__ == "__main__":
    unittest.main()
