import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from machinations.adapters.base import worker_env
from machinations.adapters import (RunSpec, get_adapter, kill, kill_group_if_leader, run,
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


class TestWorkerEnv(Base):
    def test_worker_env_keeps_allow_list_and_adds_only_the_git_lockdown(self):
        env = worker_env(["PATH"], {"PATH": "/bin", "GH_TOKEN": "t", "SSH_AUTH_SOCK": "/s"})
        self.assertEqual(env["PATH"], "/bin")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("SSH_AUTH_SOCK", env)
        self.assertEqual(env["GIT_SSH_COMMAND"], "/usr/bin/false")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

    def test_git_under_worker_env_has_no_credential_helper(self):
        home = self.tmp / "home"
        home.mkdir()
        (home / ".gitconfig").write_text("[credential]\n\thelper = store\n")
        base = {"PATH": os.environ["PATH"], "HOME": str(home)}
        plain = subprocess.run(["git", "config", "--get", "credential.helper"],
                               env=base, capture_output=True, text=True)
        self.assertEqual(plain.stdout.strip(), "store")
        locked = subprocess.run(["git", "config", "--get", "credential.helper"],
                                env=worker_env(["PATH", "HOME"], base), capture_output=True, text=True)
        self.assertEqual(locked.stdout.strip(), "")

    def test_lockdown_wins_over_an_allow_listed_variable(self):
        env = worker_env(["GIT_SSH_COMMAND"], {"GIT_SSH_COMMAND": "ssh"})
        self.assertEqual(env["GIT_SSH_COMMAND"], "/usr/bin/false")


class TestArgv(Base):
    def test_no_adapter_emits_a_bypass_flag(self):
        for v in VENDORS:
            for ro in (False, True):
                argv = get_adapter(v).argv(
                    self.spec(vendor=v, read_only=ro, schema={"type": "object"}), v)
                bad = [a for a in argv if "dangerously" in a or a in ("--continue", "--resume", "-c", "-r")
                       or a in ("danger-full-access", "bypassPermissions", "--conversation")]
                self.assertFalse(bad, (v, ro, bad))

    def _settings(self, vendor, read_only):
        argv = get_adapter(vendor).argv(self.spec(vendor=vendor, read_only=read_only), vendor)
        return json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv else None

    def test_claude_work_runs_bash_only_inside_the_sandbox(self):
        sandbox = self._settings("claude", False)["sandbox"]
        self.assertTrue(sandbox["enabled"])
        self.assertTrue(sandbox["autoAllowBashIfSandboxed"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])

    def test_agy_work_allows_commands_and_keeps_the_sandbox(self):
        self.assertEqual(self._settings("agy", False)["permissions"]["allow"], ["command(*)"])
        self.assertIn("--sandbox", get_adapter("agy").argv(self.spec(vendor="agy"), "agy"))

    def test_claude_work_disallows_push_and_gh(self):
        w = get_adapter("claude").argv(self.spec(), "claude")
        denied = w[w.index("--disallowedTools") + 1].split(",")
        self.assertIn("Bash(git push*)", denied)
        self.assertIn("Bash(gh *)", denied)

    def test_review_runs_get_no_widened_settings(self):
        for v in ("claude", "agy"):
            self.assertIsNone(self._settings(v, True), v)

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
        epoch = int(now) + 3600
        c = get_adapter("claude").parse(
            1, json.dumps({"is_error": True, "result": f"Claude AI usage limit reached|{epoch}"}), "")
        self.assertTrue(c.rate_limited)
        self.assertEqual(c.reset_at, float(epoch))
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

    def test_bare_429_and_generic_limit_reached_are_not_rate_limits(self):
        for v in VENDORS:
            for err in ("fetching https://x: HTTP 429 from a docs site", "max turns limit reached",
                        "context length limit reached"):
                self.assertFalse(get_adapter(v).parse(1, "", err).rate_limited, (v, err))

    def test_rate_limit_words_outside_the_error_channel_do_not_count(self):
        talk = "I added rate limit handling; the usage limit is now configurable"
        c = get_adapter("claude").parse(
            1, json.dumps({"is_error": False, "result": talk}), "crashed")
        self.assertFalse(c.rate_limited)
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": talk}},
                  {"type": "item.completed", "item": {"type": "command_execution",
                                                      "aggregated_output": "429 Too Many Requests"}},
                  {"type": "turn.failed", "error": {"message": "sandbox error"}}]
        x = get_adapter("codex").parse(1, "\n".join(json.dumps(e) for e in events), "")
        self.assertFalse(x.rate_limited)
        g = get_adapter("agy").parse(
            1, json.dumps({"status": "error", "response": talk, "denied_actions": []}), "crash")
        self.assertFalse(g.rate_limited)

    def test_error_channel_rate_limits_are_detected(self):
        ev = {"type": "turn.failed", "error": {"message": "You've hit your usage limit."}}
        self.assertTrue(get_adapter("codex").parse(0, json.dumps(ev), "").rate_limited)
        ev = {"type": "error", "message": "stream error: usage limit reached"}
        self.assertTrue(get_adapter("codex").parse(1, json.dumps(ev), "").rate_limited)
        ev = {"type": "turn.failed", "error": "Too many requests"}
        self.assertTrue(get_adapter("codex").parse(1, json.dumps(ev), "").rate_limited)
        g = get_adapter("agy").parse(1, json.dumps({"error": "RESOURCE_EXHAUSTED: quota exceeded"}), "")
        self.assertTrue(g.rate_limited)
        g = get_adapter("agy").parse(
            1, json.dumps({"error": {"message": "Too many requests"}}), "")
        self.assertTrue(g.rate_limited)

    def test_rate_limit_needs_a_failed_exit(self):
        for v in VENDORS:
            self.assertFalse(get_adapter(v).parse(0, "", "rate limit exceeded").rate_limited, v)

    def test_reset_at_is_capped_at_a_day(self):
        now = time.time()
        far = int(now) + 30 * 86400
        c = get_adapter("claude").parse(
            1, json.dumps({"is_error": True, "result": f"Claude AI usage limit reached|{far}"}), "")
        self.assertTrue(c.rate_limited)
        self.assertLessEqual(c.reset_at, now + 86400 + 5)
        x = get_adapter("codex").parse(1, "", "usage limit hit. Try again in 9 days.")
        self.assertLessEqual(x.reset_at, time.time() + 86400 + 5)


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
        self.assertFalse(kill_group_if_leader(2 ** 22 + 12345))

    def wait_gone(self, pid, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def test_stragglers_in_the_group_are_killed_after_exit(self):
        pidfile = self.tmp / "straggler.pid"
        self.write_script([{"spawn": ["/bin/sleep", "30"], "spawn_pidfile": str(pidfile)}])
        r = run(self.spec(), FAKE, self.env())
        self.assertEqual(r.exit_code, 0)
        pid = int(pidfile.read_text())
        if not self.wait_gone(pid):
            os.kill(pid, 9)
            self.fail("straggler survived its parent's run")

    def test_kill_group_if_leader(self):
        import subprocess
        leader = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        member = subprocess.Popen(["/bin/sleep", "30"])  # in our own process group
        self.addCleanup(member.kill)
        self.addCleanup(leader.kill)
        self.assertTrue(kill_group_if_leader(leader.pid))
        self.assertEqual(leader.wait(5), -15)
        self.assertFalse(kill_group_if_leader(member.pid))
        self.assertIsNone(member.poll())


if __name__ == "__main__":
    unittest.main()
