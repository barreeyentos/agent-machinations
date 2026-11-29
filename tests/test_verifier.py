import tempfile
import time
import unittest
from pathlib import Path

from machinations.verifier import VerifyResult, run_verify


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


if __name__ == "__main__":
    unittest.main()
