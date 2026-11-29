import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from machinations import verifier
from machinations.verifier import VerifyResult, run_verify

TEMP_AREAS = ("/private/tmp", "/private/var/folders")


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.log = self.dir / "v.log"
        self.addCleanup(self._tmp.cleanup)

    def run_cmd(self, cmd, timeout=30, cap=1000):
        return run_verify(cmd, self.dir, {"PATH": "/usr/bin:/bin"}, timeout, cap, self.log)

    def test_pass(self):
        r = self.run_cmd("echo hello")
        self.assertEqual(r, VerifyResult(True, "hello\n", False))

    def test_fail(self):
        r = self.run_cmd("echo bad >&2; exit 3")
        self.assertFalse(r.passed)
        self.assertFalse(r.timed_out)
        self.assertIn("bad", r.output)

    def test_runs_in_cwd_with_given_env(self):
        r = self.run_cmd("pwd; echo $HOME-x")
        self.assertIn(str(self.dir.resolve()), r.output)
        self.assertIn("-x", r.output)
        self.assertNotIn("/Users", r.output.split("\n")[1])

    def test_timeout_kills_group(self):
        t = time.time()
        r = self.run_cmd("sleep 60; echo no", timeout=1)
        self.assertLess(time.time() - t, 20)
        self.assertTrue(r.timed_out)
        self.assertFalse(r.passed)

    def test_big_output_capped(self):
        r = self.run_cmd("head -c 5000000 /dev/zero | tr '\\0' 'x'; echo END", cap=1000)
        self.assertLessEqual(len(r.output), 1100)
        self.assertTrue(r.output.rstrip().endswith("END"))
        self.assertGreaterEqual(self.log.stat().st_size, 5_000_000)

    def test_bad_cwd(self):
        r = run_verify("true", self.dir / "missing", {}, 5, 100, self.log)
        self.assertFalse(r.passed)
        self.assertTrue(r.output)



class SandboxTests(unittest.TestCase):
    """The verify command may write only to its worktree, the writable caches, the temp
    areas and /dev/null-style devices. Network and reads are not restricted."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.wt = self.root / "wt"
        self.wt.mkdir()
        self.log = self.root / "v.log"
        # A directory the profile really denies: under the real home, outside the temp areas.
        self.outside = Path(tempfile.mkdtemp(prefix=".mach-verify-test-", dir=Path.home()))
        self.addCleanup(shutil.rmtree, self.outside, True)
        if os.path.realpath(self.outside).startswith(TEMP_AREAS):
            self.skipTest("home is inside a temp area; no denied location to test")

    def run_cmd(self, cmd, writable=()):
        return run_verify(cmd, self.wt, {"PATH": "/usr/bin:/bin"}, 30, 2000, self.log,
                          writable=writable)

    def test_write_inside_worktree_passes(self):
        r = self.run_cmd("echo ok > out.txt && mkdir -p sub && echo ok > sub/x && cat out.txt")
        self.assertTrue(r.passed, r.output)
        self.assertEqual((self.wt / "out.txt").read_text(), "ok\n")

    def test_write_outside_is_denied(self):
        target = self.outside / "escaped.txt"
        r = self.run_cmd(f"echo pwned > '{target}'")
        self.assertFalse(r.passed, r.output)
        self.assertFalse(target.exists())

    def test_writable_cache_is_allowed(self):
        cache = self.outside / "cache"
        cache.mkdir()
        r = self.run_cmd(f"echo c > '{cache}/f'", writable=[cache])
        self.assertTrue(r.passed, r.output)
        self.assertTrue((cache / "f").exists())

    def test_temp_areas_and_dev_null_are_writable(self):
        r = self.run_cmd("f=$(mktemp /tmp/mach-verify.XXXXXX) && echo t > \"$f\" && rm \"$f\""
                         " && echo quiet > /dev/null")
        self.assertTrue(r.passed, r.output)

    def test_symlinked_paths_are_resolved(self):
        link = self.outside / "link-to-wt"
        link.symlink_to(self.wt)
        r = run_verify("echo ok > via-link.txt", link, {"PATH": "/usr/bin:/bin"}, 30, 2000,
                       self.log)
        self.assertTrue(r.passed, r.output)
        cache_link = self.outside / "cache-link"
        real_cache = self.outside / "real-cache"
        real_cache.mkdir()
        cache_link.symlink_to(real_cache)
        r = self.run_cmd(f"echo c > '{real_cache}/f'", writable=[cache_link])
        self.assertTrue(r.passed, r.output)

    def test_missing_sandbox_exec_fails_without_running(self):
        marker = self.wt / "ran"
        with mock.patch.object(verifier, "SANDBOX_EXEC", str(self.root / "no-sandbox-exec")):
            r = self.run_cmd(f"touch '{marker}'")
        self.assertFalse(r.passed)
        self.assertIn("sandbox-exec", r.output)
        self.assertFalse(marker.exists())

    def test_output_reaches_a_log_outside_the_allowed_areas(self):
        log = self.outside / "logs" / "v.log"  # the daemon's logs live under ~/.machinations
        r = run_verify("echo visible", self.wt, {"PATH": "/usr/bin:/bin"}, 30, 100, log)
        self.assertTrue(r.passed, r.output)
        self.assertEqual(r.output, "visible\n")

    def test_positional_arguments_still_work(self):
        r = run_verify("true", self.wt, {"PATH": "/usr/bin:/bin"}, 30, 100, self.log)
        self.assertTrue(r.passed, r.output)

    def test_on_start_gets_a_killable_pid(self):
        pids = []
        done = []
        th = threading.Thread(target=lambda: done.append(run_verify(
            "sleep 30", self.wt, {"PATH": "/usr/bin:/bin"}, 60, 100, self.log,
            on_start=pids.append)))
        start = time.monotonic()
        th.start()
        while not pids and time.monotonic() - start < 5:
            time.sleep(0.02)
        self.assertEqual(len(pids), 1)
        os.killpg(pids[0], 15)
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertFalse(done[0].passed)
        self.assertLess(time.monotonic() - start, 10)


if __name__ == "__main__":
    unittest.main()
