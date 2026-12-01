import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from machinations import cli, update
from machinations.config import load_config
from machinations.model import State
from machinations.store import Store
from tests.test_cli import CONFIG

REPO = str(update.REPO)
UID = os.getuid()
KICK = ["launchctl", "kickstart", "-k", f"gui/{UID}/com.machinations.machd"]
PRINT = ["launchctl", "print", f"gui/{UID}/com.machinations.machd"]
PULL = ["git", "-C", REPO, "pull", "--ff-only"]
HEAD = ["git", "-C", REPO, "rev-parse", "--short", "HEAD"]


class FakeRunner:
    """Stands in for update._run: records each argv and answers from a table."""

    def __init__(self, heads=("aaa1111", "bbb2222"), fail=(), loaded=True):
        self.calls = []
        self.heads = list(heads)
        self.fail = [tuple(f) for f in fail]
        self.loaded = loaded

    def __call__(self, argv):
        self.calls.append(argv)
        code, out, err = 0, "", ""
        if argv == HEAD:
            out = self.heads.pop(0) + "\n"
        elif argv == PRINT and not self.loaded:
            code = 113
        elif any(tuple(argv[:len(f)]) == f for f in self.fail):
            code, err = 1, "warning: noise\nfatal: it broke\n"
        return subprocess.CompletedProcess(argv, code, out, err)


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg_path = Path(self.tmp.name) / "config.toml"
        cfg_path.write_text(CONFIG.format(home=Path(self.tmp.name) / "home"))
        patch = mock.patch.dict(os.environ, {"MACH_CONFIG": str(cfg_path)})
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = load_config(cfg_path)

    def run_update(self, runner, *argv, installed=("claude", "codex", "agy")):
        which = lambda name: f"/bin/{name}" if name in installed else None
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(update, "_run", runner), \
                mock.patch.object(update.shutil, "which", which), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["update", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_pulls_updates_all_three_and_restarts_daemon(self):
        r = FakeRunner()
        code, out, err = self.run_update(r)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(r.calls, [
            HEAD, PULL, HEAD,
            ["claude", "plugin", "marketplace", "update", "machinations"],
            ["claude", "plugin", "update", "machinations@machinations"],
            ["codex", "plugin", "marketplace", "upgrade", "machinations"],
            ["codex", "plugin", "add", "machinations@machinations"],
            ["agy", "plugin", "install", REPO],
            PRINT, KICK,
        ])
        self.assertIn("repo: aaa1111 -> bbb2222", out)
        for line in ("claude: updated", "codex: updated", "agy: updated", "daemon: restarted"):
            self.assertIn(line, out)

    def test_unchanged_code_does_not_restart_daemon(self):
        r = FakeRunner(heads=("aaa1111", "aaa1111"))
        code, out, _ = self.run_update(r)
        self.assertEqual(code, 0)
        self.assertNotIn(KICK, r.calls)
        self.assertIn("repo: aaa1111, already up to date", out)
        self.assertIn("daemon: code unchanged, not restarted", out)

    def test_restart_flag_restarts_even_when_unchanged(self):
        r = FakeRunner(heads=("aaa1111", "aaa1111"))
        self.run_update(r, "--restart")
        self.assertIn(KICK, r.calls)

    def test_failed_pull_stops_before_anything_else(self):
        r = FakeRunner(fail=[PULL])
        code, out, err = self.run_update(r)
        self.assertEqual(code, 2)
        self.assertEqual(r.calls, [HEAD, PULL])
        self.assertIn("git pull failed: fatal: it broke", err)

    def test_no_pull_skips_git_and_leaves_daemon(self):
        r = FakeRunner()
        code, out, _ = self.run_update(r, "--no-pull")
        self.assertEqual(code, 0)
        self.assertNotIn(PULL, r.calls)
        self.assertNotIn(KICK, r.calls)
        self.assertIn(["agy", "plugin", "install", REPO], r.calls)

    def test_missing_cli_is_skipped(self):
        r = FakeRunner()
        code, out, _ = self.run_update(r, installed=("claude", "agy"))
        self.assertEqual(code, 0)
        self.assertFalse([c for c in r.calls if c[0] == "codex"])
        self.assertIn("codex: not installed, skipped", out)

    def test_failed_step_is_reported_and_the_rest_still_run(self):
        r = FakeRunner(fail=[["codex", "plugin", "marketplace"]])
        code, out, err = self.run_update(r)
        self.assertEqual(code, 2)
        self.assertNotIn(["codex", "plugin", "add", "machinations@machinations"], r.calls)
        self.assertIn(["agy", "plugin", "install", REPO], r.calls)
        self.assertIn(KICK, r.calls)
        self.assertIn("codex: failed: fatal: it broke", out)
        self.assertIn("update failed for: codex", err)

    def test_active_task_blocks_restart_unless_forced(self):
        s = Store(self.cfg.db_path)
        self.addCleanup(s.close)
        t = s.add_task(repo="r", cls="feature", title="T", statement="s", acceptance="a",
                       verify_cmd="true")
        s.transition(t.id, State.RUNNING, reason="test")
        r = FakeRunner()
        code, out, _ = self.run_update(r)
        self.assertEqual(code, 0)
        self.assertNotIn(KICK, r.calls)
        self.assertIn("daemon: not restarted, 1 task in progress", out)
        self.assertIn("mach update --no-pull --restart", out)
        r = FakeRunner()
        self.run_update(r, "--restart")
        self.assertIn(KICK, r.calls)

    def test_daemon_not_loaded_is_skipped(self):
        r = FakeRunner(loaded=False)
        code, out, _ = self.run_update(r)
        self.assertEqual(code, 0)
        self.assertNotIn(KICK, r.calls)
        self.assertIn("daemon: not installed, skipped", out)


if __name__ == "__main__":
    unittest.main()
