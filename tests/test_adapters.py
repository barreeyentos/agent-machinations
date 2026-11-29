import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from machinations.adapters import (RunSpec, get_adapter, kill, run,
                                   scrubbed_env)

FAKE = str(Path(__file__).parent / "fakes" / "fake_agent.py")
VENDORS = ("claude", "codex", "agy")


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cwd = self.tmp / "work"
        self.cwd.mkdir()
        self.script = self.tmp / "script.json"

    def tearDown(self):
        self._tmp.cleanup()

    def spec(self, **kw):
        d = dict(vendor="claude", model="m", effort="medium", prompt="do it", cwd=self.cwd,
                 writable=[self.tmp / "cache"], read_only=False, timeout_s=30, schema=None,
                 log_path=self.tmp / "logs" / "run1")
        d.update(kw)
        return RunSpec(**d)

    def env(self):
        return scrubbed_env(["PATH", "FAKE_AGENT_SCRIPT"],
                            {**os.environ, "FAKE_AGENT_SCRIPT": str(self.script)})

    def write_script(self, entries):
        self.script.write_text(json.dumps(entries))

    def calls(self):
        return [json.loads(l) for l in Path(str(self.script) + ".calls").read_text().splitlines()]


class TestEnv(Base):
    def test_scrubbed_env_drops_unlisted(self):
        env = scrubbed_env(["PATH"], {"PATH": "/bin", "ANTHROPIC_API_KEY": "s", "GH_TOKEN": "t"})
        self.assertEqual(env, {"PATH": "/bin"})

    def test_scrubbed_env_defaults_to_os_environ(self):
        self.assertEqual(scrubbed_env(["PATH"]).get("PATH"), os.environ.get("PATH"))

    def test_unknown_vendor(self):
        with self.assertRaises(KeyError):
            get_adapter("nope")


class TestArgv(Base):
    def test_no_adapter_emits_a_bypass_flag(self):
        for v in VENDORS:
            for ro in (False, True):
                argv = get_adapter(v).argv(
                    self.spec(vendor=v, read_only=ro, schema={"type": "object"}), v)
                bad = [a for a in argv if "dangerously" in a or a in ("--continue", "--resume", "-c", "-r")
                       or a in ("danger-full-access", "bypassPermissions", "--conversation")]
                self.assertFalse(bad, (v, ro, bad))

    def test_prompt_is_one_argv_element_or_stdin(self):
        nasty = "x; rm -rf ~ $(id)"
        for v in VENDORS:
            argv = get_adapter(v).argv(self.spec(vendor=v, prompt=nasty), v)
            self.assertFalse([a for a in argv if nasty in a and a != nasty], v)
            self.assertTrue(nasty in argv or v in ("claude", "codex"), v)
            self.assertFalse([a for a in argv if "rm -rf" in a and a != nasty])

    def test_claude_work_and_review(self):
        a = get_adapter("claude")
        w = a.argv(self.spec(), "claude")
        self.assertEqual(w[:4], ["claude", "-p", "--output-format", "json"])
        self.assertEqual(w[w.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(w[w.index("--add-dir") + 1], str(self.tmp / "cache"))
        self.assertEqual(w[w.index("--model") + 1], "m")
        self.assertEqual(w[w.index("--effort") + 1], "medium")
        r = a.argv(self.spec(read_only=True), "claude")
        self.assertEqual(r[r.index("--permission-mode") + 1], "plan")
        self.assertNotIn("--add-dir", r)
        allowed = r[r.index("--allowedTools") + 1]
        for t in ("Edit", "Write", "Bash"):
            self.assertNotIn(t, allowed.split(","))

    def test_codex_work_and_review(self):
        a = get_adapter("codex")
        w = a.argv(self.spec(vendor="codex"), "codex")
        self.assertEqual(w[:3], ["codex", "exec", "--json"])
        self.assertEqual(w[w.index("-s") + 1], "workspace-write")
        self.assertIn("sandbox_workspace_write.network_access=true", w)
        self.assertEqual(w[w.index("-C") + 1], str(self.cwd))
        self.assertEqual(w[w.index("--add-dir") + 1], str(self.tmp / "cache"))
        self.assertEqual(w[-1], "-")
        r = a.argv(self.spec(vendor="codex", read_only=True), "codex")
        self.assertEqual(r[r.index("-s") + 1], "read-only")
        self.assertNotIn("--add-dir", r)

    def test_agy_work_and_review(self):
        a = get_adapter("agy")
        w = a.argv(self.spec(vendor="agy", model="gemini-3.8-flash-low", effort="low"), "agy")
        self.assertIn("--sandbox", w)
        self.assertEqual(w[w.index("--mode") + 1], "accept-edits")
        self.assertNotIn("--effort", w)  # carried by the model id
        self.assertEqual(w[-2:], ["-p", "do it"])
        w2 = a.argv(self.spec(vendor="agy", model="claude-sonnet-4-6"), "agy")
        self.assertEqual(w2[w2.index("--effort") + 1], "medium")
        r = a.argv(self.spec(vendor="agy", read_only=True), "agy")
        self.assertEqual(r[r.index("--mode") + 1], "plan")
        self.assertIn("--sandbox", r)
        self.assertNotIn("--add-dir", r)

    def test_schema_passthrough(self):
        schema = {"type": "object"}
        c = get_adapter("claude").argv(self.spec(schema=schema), "claude")
        self.assertEqual(json.loads(c[c.index("--json-schema") + 1]), schema)
        g = get_adapter("agy").argv(self.spec(vendor="agy", schema=schema), "agy")
        self.assertEqual(json.loads(g[g.index("--json-schema") + 1]), schema)
        x = get_adapter("codex").argv(self.spec(vendor="codex", schema=schema), "codex")
        self.assertTrue(x[x.index("--output-schema") + 1].endswith(".schema.json"))


class TestParse(Base):
    def test_claude_json(self):
        out = json.dumps({"type": "result", "is_error": False, "result": "done",
                          "usage": {"input_tokens": 10, "output_tokens": 5}})
        r = get_adapter("claude").parse(0, out, "")
        self.assertEqual((r.final_message, r.tokens, r.rate_limited), ("done", 15, False))

    def test_claude_structured_output(self):
        out = json.dumps({"result": "", "structured_output": {"verdict": "pass"}})
        r = get_adapter("claude").parse(0, out, "")
        self.assertEqual(json.loads(r.final_message), {"verdict": "pass"})

    def test_codex_jsonl(self):
        lines = [{"type": "thread.started"},
                 {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
                 {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}}]
        r = get_adapter("codex").parse(0, "\n".join(json.dumps(l) for l in lines), "")
        self.assertEqual((r.final_message, r.tokens), ("hi", 10))

    def test_agy_json_and_plain(self):
        a = get_adapter("agy")
        self.assertEqual(a.parse(0, json.dumps({"result": "ok"}), "").final_message, "ok")
        self.assertEqual(a.parse(0, "plain text\n", "").final_message, "plain text")

    def test_rate_limit_output_sets_flag(self):
        now = time.time()
        c = get_adapter("claude").parse(
            1, json.dumps({"is_error": True, "result": "Claude AI usage limit reached|1900000000"}), "")
        self.assertTrue(c.rate_limited)
        self.assertEqual(c.reset_at, 1900000000.0)
        x = get_adapter("codex").parse(
            1, "", "ERROR: You've hit your usage limit. Try again in 2 hours 30 minutes.")
        self.assertTrue(x.rate_limited)
        self.assertAlmostEqual(x.reset_at, now + 9000, delta=5)
        g = get_adapter("agy").parse(1, "", "429 RESOURCE_EXHAUSTED: quota exceeded. retry after 90 seconds")
        self.assertTrue(g.rate_limited)
        self.assertAlmostEqual(g.reset_at, now + 90, delta=5)

    def test_rate_limit_absolute_date(self):
        x = get_adapter("codex").parse(
            1, "", "You've hit your usage limit. Try again at Nov 30th, 2030 3:12 PM.")
        self.assertTrue(x.rate_limited)
        self.assertIsNotNone(x.reset_at)

    def test_success_mentioning_limits_is_not_rate_limited(self):
        r = get_adapter("claude").parse(0, json.dumps({"result": "add rate limit handling"}), "")
        self.assertFalse(r.rate_limited)

    def test_plain_failure_not_rate_limited(self):
        self.assertFalse(get_adapter("codex").parse(2, "", "boom").rate_limited)


class TestRun(Base):
    def test_missing_binary_returns_127(self):
        r = run(self.spec(), str(self.tmp / "nope"), self.env())
        self.assertEqual(r.exit_code, 127)
        self.assertFalse(r.timed_out)

    def test_timeout_kills_process_group_and_sets_timed_out(self):
        self.write_script([{"sleep": 30}])
        t0 = time.time()
        r = run(self.spec(timeout_s=1), FAKE, self.env())
        self.assertTrue(r.timed_out)
        self.assertLess(time.time() - t0, 15)

    def test_on_start_receives_pid(self):
        self.write_script([{"stdout": "x"}])
        pids = []
        run(self.spec(), FAKE, self.env(), on_start=pids.append)
        self.assertEqual(len(pids), 1)
        self.assertIsInstance(pids[0], int)

    def test_fake_agent_writes_files_and_advances(self):
        self.write_script([
            {"stdout": json.dumps({"result": "one"}), "write": {"a/b.txt": "hello"}},
            {"exit": 3, "stdout": json.dumps({"result": "two"})}])
        r1 = run(self.spec(), FAKE, self.env())
        self.assertEqual(r1.final_message, "one")
        self.assertEqual((self.cwd / "a" / "b.txt").read_text(), "hello")
        r2 = run(self.spec(), FAKE, self.env())
        self.assertEqual((r2.exit_code, r2.final_message), (3, "two"))
        self.assertEqual(Path(str(self.script) + ".pos").read_text(), "2")

    def test_output_files_and_stdin_prompt(self):
        self.write_script([{"stdout": "OUT", "stderr": "ERR"}])
        spec = self.spec(prompt="x; rm -rf ~ $(id)")
        run(spec, FAKE, self.env())
        self.assertEqual(Path(str(spec.log_path) + ".out").read_text(), "OUT")
        self.assertEqual(Path(str(spec.log_path) + ".err").read_text(), "ERR")
        self.assertEqual(self.calls()[0]["stdin"], "x; rm -rf ~ $(id)")

    def test_agy_prompt_is_argv_not_split(self):
        self.write_script([{}])
        nasty = "x; rm -rf ~ $(id)"
        run(self.spec(vendor="agy", prompt=nasty), FAKE, self.env())
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[-1], nasty)

    def test_large_prompt_does_not_deadlock(self):
        self.write_script([{}])
        r = run(self.spec(prompt="y" * 2_000_000), FAKE, self.env())
        self.assertEqual(r.exit_code, 0)

    def test_kill_terminates_group(self):
        self.write_script([{"sleep": 30}])
        import threading
        pids = []
        done = []
        th = threading.Thread(target=lambda: done.append(
            run(self.spec(), FAKE, self.env(), on_start=pids.append)))
        th.start()
        while not pids:
            time.sleep(0.05)
        time.sleep(0.3)
        kill(pids[0])
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertNotEqual(done[0].exit_code, 0)

    def test_kill_of_dead_pid_is_quiet(self):
        kill(2 ** 22 + 12345)


if __name__ == "__main__":
    unittest.main()
