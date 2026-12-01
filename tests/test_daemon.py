import contextlib
import dataclasses
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from machinations import briefs
from machinations import daemon as daemon_mod
from machinations.adapters import RunResult
from machinations.cli import KILL_FILE, PAUSE_FILE
from machinations.config import RepoCfg, Rung
from machinations.daemon import Daemon
from machinations.gitops import GitError
from machinations.model import State

from tests.helpers import (WORKER_GIT, FakeClock, calls, envs, git, make_env, message,
                           rate_limited, script, verdict, work)


class DaemonTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.clock = FakeClock()
        self.cfg, self.store, self.repo = make_env(self.tmp, clock=self.clock)
        self.addCleanup(self.store.close)

    def daemon(self, cfg=None) -> Daemon:
        d = Daemon(cfg or self.cfg, self.store, clock=self.clock)
        self.addCleanup(d.close)
        return d

    def script(self, vendor, *entries):
        script(self.tmp, vendor, list(entries))

    def add(self, cls="feature", verify="@test", repo="demo", **kw):
        return self.store.add_task(repo=repo, cls=cls, title="T", statement="make result.txt good",
                                   acceptance="result.txt says good", verify_cmd=verify, **kw).id

    def settle(self, d, rounds=30):
        """Tick until nothing is in flight and no task changed in the last round."""
        prev = None
        for _ in range(rounds):
            d.drain(timeout=20)
            snap = [(t.id, t.state, t.attempts, t.review_retries) for t in self.store.list()]
            if d.in_flight == 0 and snap == prev:
                return
            prev = snap
        self.fail("daemon did not settle")

    def states(self, tid):
        return [r["to_state"] for r in self.store.ledger(task_id=tid) if r["kind"] == "transition"]

    def reasons(self, tid):
        return [r["reason"] for r in self.store.ledger(task_id=tid) if r["kind"] == "transition"]

    def runs(self, tid):
        return [(r.kind, r.vendor, r.outcome) for r in self.store.runs(tid)]

    def wait_for_call(self, vendor, n=1, timeout=5.0):
        """Wait until the vendor's fake has recorded its n-th call (it is then past reading
        its script and sleeping), and its run has a pid."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(calls(self.tmp, vendor)) >= n and any(r.pid for r in self.store.open_runs()):
                return
            time.sleep(0.02)
        self.fail(f"{vendor} fake was not called {n} time(s)")

    def touch(self, name):
        (self.cfg.home / name).touch()

    def wait_for_job_pid(self, d, tid, kind, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            d.tick()
            job = d._jobs.get(tid)
            if job is not None and job.kind == kind and job.pid:
                return job
            time.sleep(0.05)
        self.fail(f"no {kind} job with a pid for task {tid}")


class HappyPathTests(DaemonTestBase):
    def test_happy_path_reaches_awaiting_human(self):
        self.script("codex", work())
        self.script("claude", verdict("claude", True, ["looks right"]))
        tid = self.add()
        d = self.daemon()
        self.settle(d)
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual(self.states(tid),
                         ["queued", "running", "verifying", "reviewing", "awaiting_human"])
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "approve")])
        self.assertEqual((t.author_vendor, t.attempts), ("codex", 1))
        self.assertIsNone(t.pr_url)  # no origin
        self.assertEqual(t.branch, f"mach/{tid}-a1")
        wt = Path(t.worktree)
        self.assertEqual(git(wt, "show", "HEAD:result.txt"), "good\n")
        self.assertIn("### Attempt 1", t.summary)
        self.assertIn("wrote result.txt", t.summary)
        # The worker ran in the worktree, got the brief on stdin and the repo's caches as writable.
        [call] = calls(self.tmp, "codex")
        self.assertEqual(Path(call["cwd"]).resolve(), wt.resolve())
        self.assertIn("make result.txt good", call["stdin"])
        self.assertIn(str(self.tmp / "cache"), call["argv"])
        # The reviewer saw the diff and the verify output, read-only.
        [rcall] = calls(self.tmp, "claude")
        self.assertIn("+good", rcall["stdin"])
        self.assertIn("plan", rcall["argv"])
        logs = self.cfg.home / "logs" / str(tid)
        self.assertTrue(list(logs.glob("*.out")))
        self.assertTrue(list(logs.glob("verify-*.log")))

    def test_missing_handoff_is_tolerated(self):
        self.script("codex", work(handoff=None))
        self.script("claude", verdict("claude"))
        tid = self.add()
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertIn("(no handoff written)", t.summary)

    def test_review_only_class_skips_verify(self):
        self.script("agy", work({"notes.md": "doc\n"}))
        self.script("claude", verdict("claude"))
        tid = self.add(cls="docs", verify=None)
        self.settle(self.daemon())
        self.assertEqual(self.states(tid), ["queued", "running", "reviewing", "awaiting_human"])
        [rcall] = calls(self.tmp, "claude")
        self.assertIn("verify skipped", rcall["stdin"])

    def test_merged_pr_marks_done_and_removes_worktree(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        tid = self.add()
        d = self.daemon()
        self.settle(d)
        self.store.update(tid, pr_url="https://example.invalid/pr/1")
        wt = Path(self.store.get(tid).worktree)
        with mock.patch.object(daemon_mod.gitops, "pr_merged", side_effect=[False, True]) as m:
            d.tick()
            self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)
            d.tick()
            self.assertEqual(m.call_count, 1)  # at most once every 10 minutes
            self.clock.advance(601)
            d.tick()
        self.assertEqual(self.store.get(tid).state, State.DONE)
        self.assertFalse(wt.exists())


class FailureTests(DaemonTestBase):
    def test_verify_failure_retries_one_rung_up_with_failure_in_brief(self):
        self.script("codex", work({"result.txt": "bad-marker-123\n"}), verdict("codex"))
        self.script("claude", work())
        tid = self.add()
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual((t.attempts, t.ladder_step, t.author_vendor), (2, 1, "claude"))
        self.assertIn("verify failed", self.reasons(tid))
        [ccall] = calls(self.tmp, "claude")
        self.assertIn("## Last failure", ccall["stdin"])
        self.assertIn("bad-marker-123", ccall["stdin"])
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("work", "claude", "ok"),
                                          ("review", "codex", "approve")])
        self.assertEqual(t.branch, f"mach/{tid}-a2")
        self.assertEqual(t.last_failure, "")  # the old verify failure no longer applies

    def test_three_failures_escalate(self):
        for v in ("codex", "claude", "agy"):
            self.script(v, work())
        tid = self.add(verify="echo nope; exit 1")
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual(t.state, State.ESCALATED)
        self.assertEqual(t.attempts, 3)
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("work", "claude", "ok"),
                                          ("work", "agy", "ok")])
        self.assertTrue(t.last_failure.startswith("verify failed"))
        self.assertIn("nope", t.last_failure)

    def test_changes_requested_counts_as_attempt(self):
        self.script("codex", work(), verdict("codex"))
        self.script("claude", verdict("claude", False, ["needs a regression test"]), work())
        tid = self.add()
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual((t.attempts, t.ladder_step), (2, 1))
        self.assertIn("reviewer requested changes", self.reasons(tid))
        self.assertEqual(self.states(tid)[:6],
                         ["queued", "running", "verifying", "reviewing", "queued", "running"])
        second_work = calls(self.tmp, "claude")[1]
        self.assertIn("needs a regression test", second_work["stdin"])

    def test_rate_limit_sets_cooldown_and_is_not_an_attempt(self):
        self.script("codex", rate_limited())
        self.script("claude", work())
        self.script("agy", verdict("agy"))
        tid = self.add()
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual((t.attempts, t.ladder_step, t.author_vendor), (1, 0, "claude"))
        self.assertEqual(self.store.cooldown_until("codex"), self.clock.now + 900)
        self.assertEqual(self.runs(tid), [("work", "codex", "rate_limited"),
                                          ("work", "claude", "ok"), ("review", "agy", "approve")])
        self.assertEqual(self.states(tid)[:4], ["queued", "running", "queued", "running"])
        first = self.store.runs(tid)[0]
        self.assertEqual(first.attempt, 1)

    def test_rate_limited_review_stays_reviewing(self):
        self.script("codex", work())
        self.script("claude", rate_limited())
        self.script("agy", verdict("agy"))
        tid = self.add()
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual((t.attempts, t.review_retries), (1, 0))
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "rate_limited"),
                                          ("review", "agy", "approve")])
        self.assertGreater(self.store.cooldown_until("claude"), self.clock.now)

    def test_reviewer_never_same_vendor_waits_then_escalates_after_limit(self):
        cfg = dataclasses.replace(self.cfg, routing={**self.cfg.routing,
                                                     "review": [Rung("codex", "c-rev", "high")]})
        self.script("codex", work(), verdict("codex"))
        tid = self.add()
        d = self.daemon(cfg)
        self.settle(d)
        self.assertEqual(self.store.get(tid).state, State.REVIEWING)
        self.clock.advance(3600)
        d.tick()
        self.assertEqual(self.store.get(tid).state, State.REVIEWING)
        self.clock.advance(86401)
        d.tick()
        t = self.store.get(tid)
        self.assertEqual(t.state, State.ESCALATED)
        self.assertEqual(self.reasons(tid)[-1], "no reviewer available for 24h")
        self.assertEqual(len(calls(self.tmp, "codex")), 1)  # never reviewed its own work
        self.assertEqual(self.runs(tid), [("work", "codex", "ok")])

    def test_unparseable_verdict_retries_twice_then_escalates(self):
        self.script("codex", work())
        self.script("claude", message("claude", "looks good to me"))
        tid = self.add()
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual(t.state, State.ESCALATED)
        self.assertEqual(self.reasons(tid)[-1], "reviewer output unparseable")
        self.assertEqual(self.runs(tid), [("work", "codex", "ok")]
                         + [("review", "claude", "unparseable")] * 3)
        self.assertEqual(t.attempts, 1)

    def test_no_changes_is_a_failed_attempt(self):
        self.script("codex", work({}))  # only HANDOFF.md
        tid = self.add()
        d = self.daemon()
        d.tick()
        self.touch(PAUSE_FILE)
        d.drain()
        t = self.store.get(tid)
        self.assertEqual(t.state, State.QUEUED)
        self.assertEqual((t.attempts, t.ladder_step), (1, 1))
        self.assertTrue(t.last_failure.startswith("no changes produced"))
        self.assertEqual(self.reasons(tid)[-1], "no changes produced")
        self.assertEqual(self.runs(tid), [("work", "codex", "no_changes")])

    def test_missing_vendor_binary_is_a_failed_attempt(self):
        vendors = dict(self.cfg.vendors)
        vendors["codex"] = dataclasses.replace(vendors["codex"], bin=str(self.tmp / "no-such-codex"))
        d = self.daemon(dataclasses.replace(self.cfg, vendors=vendors))
        tid = self.add()
        d.tick()
        self.touch(PAUSE_FILE)
        d.drain()
        t = self.store.get(tid)
        self.assertEqual(t.state, State.QUEUED)
        self.assertEqual((t.attempts, t.ladder_step), (1, 1))
        self.assertIn("127", t.last_failure)
        self.assertIn("no-such-codex", t.last_failure)
        [run] = self.store.runs(tid)
        self.assertEqual((run.exit_code, run.outcome), (127, "failed"))

    def test_missing_repo_path_escalates_and_other_tasks_proceed(self):
        gone = RepoCfg("gone", self.tmp / "nope", "main", {"test": "true"}, [], "")
        cfg = dataclasses.replace(self.cfg, repos={**self.cfg.repos, "gone": gone})
        # t1 takes codex in the first tick and fails before its process starts; t2 gets claude.
        self.script("claude", work())
        self.script("codex", verdict("codex"))
        t1 = self.add(repo="gone")
        t2 = self.add()
        self.settle(self.daemon(cfg))
        a, b = self.store.get(t1), self.store.get(t2)
        self.assertEqual(a.state, State.ESCALATED)
        self.assertIn("repo path does not exist", a.last_failure)
        self.assertIn("repo path does not exist", self.reasons(t1)[-1])
        self.assertEqual(b.state, State.AWAITING_HUMAN)

    def test_exception_in_job_escalates_only_that_task(self):
        real = daemon_mod.build_work_brief

        def brief(task, repo, cfg, **kw):
            if task.title == "boom":
                raise RuntimeError("brief exploded")
            return real(task, repo, cfg, **kw)

        self.script("claude", work())
        self.script("codex", verdict("codex"))
        t1 = self.store.add_task(repo="demo", cls="feature", title="boom", statement="s",
                                 acceptance="", verify_cmd="@test").id
        t2 = self.add()
        with mock.patch.object(daemon_mod, "build_work_brief", side_effect=brief):
            self.settle(self.daemon())
        self.assertEqual(self.store.get(t1).state, State.ESCALATED)
        self.assertIn("RuntimeError: brief exploded", self.store.get(t1).last_failure)
        self.assertEqual(self.store.get(t2).state, State.AWAITING_HUMAN)

    def test_summary_over_cap_is_compressed_or_truncated(self):
        cfg = dataclasses.replace(self.cfg, summary_cap_chars=300)
        long_handoff = "## Changed\n" + "x" * 1000 + "\n## Verified\nTAIL-MARK\n## Unresolved\nnone\n"
        self.script("codex", work(handoff=long_handoff), work(handoff=long_handoff))
        self.script("claude", verdict("claude"), verdict("claude"))
        self.script("agy", message("agy", "### Attempt 1\nSHORT SUMMARY"))
        d = self.daemon(cfg)
        with self.subTest("compressed"):
            tid = self.add()
            self.settle(d)
            t = self.store.get(tid)
            self.assertEqual(t.state, State.AWAITING_HUMAN)
            self.assertEqual(t.summary, "### Attempt 1\nSHORT SUMMARY")
            self.assertIn(("compress", "agy", "ok"), self.runs(tid))
            self.assertIn("x" * 100, calls(self.tmp, "agy")[0]["argv"][-1])
        with self.subTest("truncated when no compressor is available"):
            self.store.set_cooldown("agy", self.clock.now + 10_000, "test")
            tid = self.add()
            self.settle(d)
            t = self.store.get(tid)
            self.assertEqual(t.state, State.AWAITING_HUMAN)
            self.assertLessEqual(len(t.summary), 300 + 40)
            self.assertTrue(t.summary.startswith("[..."))
            self.assertIn("TAIL-MARK", t.summary)
            self.assertNotIn("compress", [k for k, _, _ in self.runs(tid)])

    def test_timed_out_run_with_rate_limit_text_is_an_attempt(self):
        killed = RunResult(exit_code=-15, final_message="", tokens=None, rate_limited=True,
                           reset_at=None, timed_out=True)
        tid = self.add()
        d = self.daemon()
        with mock.patch.object(daemon_mod.adapters, "run", return_value=killed):
            d.tick()
            self.touch(PAUSE_FILE)
            d.drain()
        t = self.store.get(tid)
        self.assertEqual(t.state, State.QUEUED)
        self.assertEqual((t.attempts, t.ladder_step), (1, 1))
        self.assertTrue(t.last_failure.startswith("worker timed out"))
        self.assertIsNone(self.store.cooldown_until("codex"))
        self.assertEqual(self.runs(tid), [("work", "codex", "timeout")])

    def test_five_rate_limits_in_a_row_escalate(self):
        self.script("codex", rate_limited())
        tid = self.add(pinned_vendor="codex")
        d = self.daemon()
        for _ in range(7):
            self.settle(d)
            if self.store.get(tid).state == State.ESCALATED:
                break
            self.clock.advance(901)
        t = self.store.get(tid)
        self.assertEqual(t.state, State.ESCALATED)
        self.assertEqual(self.reasons(tid)[-1], "rate limited 5 times in a row")
        self.assertEqual(self.runs(tid), [("work", "codex", "rate_limited")] * 5)
        self.assertEqual(t.attempts, 0)

    def test_verify_runs_sandboxed_with_the_repos_caches(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        real = daemon_mod.run_verify
        with mock.patch.object(daemon_mod, "run_verify", wraps=real) as spy:
            tid = self.add()
            self.settle(self.daemon())
        self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)
        [c] = spy.call_args_list
        self.assertEqual(list(c.kwargs["writable"]), self.cfg.repos["demo"].writable_caches)
        self.assertTrue(callable(c.kwargs["on_start"]))

    def test_verify_writing_outside_its_envelope_fails(self):
        import shutil
        outside = Path(tempfile.mkdtemp(prefix=".mach-daemon-test-", dir=Path.home()))
        self.addCleanup(shutil.rmtree, outside, True)
        if os.path.realpath(outside).startswith(("/private/tmp", "/private/var/folders")):
            self.skipTest("home is inside a temp area")
        self.script("codex", work())
        tid = self.add(verify=f"echo x > '{outside}/escaped'")
        d = self.daemon()
        d.tick()
        d.drain()
        self.touch(PAUSE_FILE)
        d.drain()
        t = self.store.get(tid)
        self.assertEqual(t.state, State.QUEUED)
        self.assertTrue(t.last_failure.startswith("verify failed"), t.last_failure)
        self.assertFalse((outside / "escaped").exists())


class ProtectedPathTests(DaemonTestBase):
    ORIGINAL = "# Requirements\nR1: result.txt says good\n"

    def setUp(self):
        super().setUp()
        (self.repo / "REQUIREMENTS.md").write_text(self.ORIGINAL)
        (self.repo / "DECISIONS.md").write_text("# Decisions\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "repo documents")

    def assert_failed_then_fixed(self, tid):
        """codex's attempt touched REQUIREMENTS.md and failed; claude's clean retry passed."""
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual((t.attempts, t.ladder_step, t.author_vendor), (2, 1, "claude"))
        self.assertEqual(self.runs(tid), [("work", "codex", "protected_paths"),
                                          ("work", "claude", "ok"), ("review", "codex", "approve")])
        self.assertNotIn("verifying", self.states(tid)[:3])  # failed before verify
        [reason] = [r for r in self.reasons(tid) if r.startswith("attempt modified")]
        self.assertTrue(reason.startswith("attempt modified protected files: REQUIREMENTS.md. "),
                        reason)
        self.assertIn("## Unresolved", reason)
        [ccall] = calls(self.tmp, "claude")
        self.assertIn("## Last failure", ccall["stdin"])
        self.assertIn(reason, ccall["stdin"])
        self.assertEqual(git(Path(t.worktree), "show", "HEAD:REQUIREMENTS.md"), self.ORIGINAL)

    def run_feature(self, first_attempt):
        self.script("codex", first_attempt, verdict("codex"))
        self.script("claude", work())
        tid = self.add()
        self.settle(self.daemon())
        return tid

    def test_editing_a_protected_file_fails_the_attempt(self):
        tid = self.run_feature(work({"result.txt": "good\n", "REQUIREMENTS.md": "R1 dropped\n"}))
        self.assert_failed_then_fixed(tid)

    def test_renaming_a_protected_file_fails_the_attempt(self):
        tid = self.run_feature(work(run=[WORKER_GIT + ["mv", "REQUIREMENTS.md", "REQS.md"]]))
        self.assert_failed_then_fixed(tid)

    def test_deleting_and_committing_a_protected_file_fails_the_attempt(self):
        tid = self.run_feature(work(run=[WORKER_GIT + ["rm", "-q", "REQUIREMENTS.md"],
                                         WORKER_GIT + ["commit", "-q", "-m", "drop it"]]))
        self.assert_failed_then_fixed(tid)

    def test_protected_failure_escalates_at_the_attempt_limit(self):
        self.script("codex", work({"result.txt": "good\n", "REQUIREMENTS.md": "x\n"}))
        tid = self.add()
        self.settle(self.daemon(dataclasses.replace(self.cfg, max_attempts=1)))
        t = self.store.get(tid)
        self.assertEqual(t.state, State.ESCALATED)
        self.assertIn("attempt limit reached", self.reasons(tid)[-1])
        self.assertTrue(t.last_failure.startswith("attempt modified protected files: REQUIREMENTS.md"))

    def test_exempt_class_may_edit_a_protected_file(self):
        self.script("agy", work({"REQUIREMENTS.md": "R1 reworded\n"}))
        self.script("claude", verdict("claude"))
        tid = self.add(cls="docs", verify=None)
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual(self.runs(tid), [("work", "agy", "ok"), ("review", "claude", "approve")])
        self.assertEqual(git(Path(t.worktree), "show", "HEAD:REQUIREMENTS.md"), "R1 reworded\n")

    def test_empty_protected_paths_disables_the_check(self):
        self.script("codex", work({"result.txt": "good\n", "REQUIREMENTS.md": "R1 dropped\n"}))
        self.script("claude", verdict("claude"))
        tid = self.add()
        self.settle(self.daemon(dataclasses.replace(self.cfg, protected_paths=())))
        self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "approve")])

    def test_unprotected_edit_succeeds(self):
        self.script("codex", work({"result.txt": "good\n", "DECISIONS.md": "- chose X\n"}))
        self.script("claude", verdict("claude"))
        tid = self.add()
        self.settle(self.daemon())
        self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "approve")])

    def test_briefs_point_to_the_worktrees_documents(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        self.add()
        self.settle(self.daemon())
        [wcall] = calls(self.tmp, "codex")
        [rcall] = calls(self.tmp, "claude")
        for stdin in (wcall["stdin"], rcall["stdin"]):
            self.assertIn("## Repo documents", stdin)
            self.assertIn("`REQUIREMENTS.md`", stdin)
            self.assertIn("`DECISIONS.md`", stdin)
            self.assertNotIn("`AGENTS.md`", stdin)
            self.assertNotIn("R1: result.txt says good", stdin)  # pointed to, not pasted
        self.assertIn("against REQUIREMENTS.md", rcall["stdin"])


class DependencyTests(DaemonTestBase):
    def to_done(self, tid):
        for s in (State.RUNNING, State.REVIEWING, State.AWAITING_HUMAN, State.DONE):
            self.store.transition(tid, s, reason="test")

    def stuck(self):
        """A queued task that cannot be dispatched: its pinned vendor is cooling down."""
        self.store.set_cooldown("agy", self.clock.now + 100_000, "test")
        return self.add(pinned_vendor="agy")

    def test_dependent_waits_while_its_dependency_is_not_done(self):
        setups = {
            "queued": lambda: self.stuck(),
            "running": lambda: self.store.transition(self.add(), State.RUNNING, reason="t").id,
            "awaiting_human": lambda: [self.store.transition(tid, s, reason="t") for tid in
                                       [self.add()] for s in (State.RUNNING, State.REVIEWING,
                                                              State.AWAITING_HUMAN)][-1].id,
            "escalated": lambda: self.store.transition(self.add(), State.ESCALATED, reason="t").id,
        }
        d = self.daemon()
        for state, make in setups.items():
            with self.subTest(state=state):
                dep = make()
                self.assertEqual(self.store.get(dep).state, state)
                tid = self.add(after=(dep,))
                d.tick()
                d.drain()
                self.assertEqual(self.store.get(tid).state, State.QUEUED)
                self.assertEqual(self.store.runs(tid), [])
        self.assertEqual(calls(self.tmp, "codex"), [])
        self.assertEqual(calls(self.tmp, "claude"), [])

    def test_dependent_is_dispatched_once_its_dependency_is_done(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        first, second = self.add(), self.stuck()
        tid = self.add(after=(first, second))
        self.to_done(first)
        d = self.daemon()
        d.tick()
        d.drain()
        self.assertEqual(self.store.runs(tid), [])
        self.to_done(second)
        self.settle(d)
        self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)

    def test_cancelled_dependency_escalates_without_stopping_the_loop(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        dep = self.add()
        self.store.transition(dep, State.CANCELLED, reason="t")
        tid = self.add(after=(dep,))
        other = self.add()
        d = self.daemon()
        d.tick()
        t = self.store.get(tid)
        self.assertEqual(t.state, State.ESCALATED)
        self.assertEqual(self.reasons(tid)[-1], f"dependency {dep} was cancelled")
        self.assertEqual(self.store.runs(tid), [])
        self.assertEqual(self.store.get(other).state, State.RUNNING)  # same tick
        self.settle(d)
        self.assertEqual(self.store.get(other).state, State.AWAITING_HUMAN)

    def test_one_bad_task_does_not_stop_dispatch(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        tid = self.add(after=(self.stuck(),))
        other = self.add()
        d = self.daemon()
        real_get = self.store.get

        def get(task_id):
            if task_id == tid + 100:
                raise RuntimeError("boom")
            return real_get(task_id)

        bad = dataclasses.replace(self.store.get(tid), after=(tid + 100,))
        real_list = self.store.list
        with mock.patch.object(self.store, "get", get), \
                mock.patch.object(self.store, "list",
                                  lambda states=None: [bad if t.id == tid else t
                                                       for t in real_list(states)]):
            d.tick()
        self.assertEqual(self.store.get(tid).state, State.ESCALATED)
        self.assertEqual(self.store.get(other).state, State.RUNNING)
        self.settle(d)

    def test_waiting_holds_across_a_restart(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        dep = self.add()
        self.store.transition(dep, State.RUNNING, reason="t")
        tid = self.add(after=(dep,))
        d = self.daemon()
        d.tick()
        d.close()
        d2 = self.daemon()
        d2.tick()
        d2.drain()
        self.assertEqual(self.store.runs(tid), [])
        self.assertEqual(self.store.get(tid).state, State.QUEUED)
        for s in (State.REVIEWING, State.AWAITING_HUMAN, State.DONE):
            self.store.transition(dep, s, reason="t")
        self.settle(d2)
        self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)

    def test_spec_pointer_in_the_work_brief(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "spec.md").write_text("R1: result is good\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "spec")
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        found = self.add(spec="docs/spec.md", pinned_vendor="codex")
        missing = self.add(spec="docs/missing.md", pinned_vendor="codex")
        self.settle(self.daemon())
        stdins = [c["stdin"] for c in calls(self.tmp, "codex")]
        [with_spec] = [b for b in stdins if "Spec: docs/spec.md" in b]
        [without] = [b for b in stdins if "Spec: docs/missing.md" in b]
        self.assertIn("Spec: docs/spec.md \u2014 read the parts covering the requirement IDs "
                      "named in the acceptance criteria.", with_spec)
        self.assertIn("Spec: docs/missing.md (not found in the worktree;", without)
        for tid in (found, missing):
            self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)


class PublishTests(DaemonTestBase):
    def test_push_failure_stays_reviewing_and_retries_without_a_new_review(self):
        self.script("codex", work())
        self.script("claude", verdict("claude", True, ["fine"]))
        tid = self.add()
        d = self.daemon()
        with mock.patch.object(daemon_mod.gitops, "push_and_pr",
                               side_effect=[GitError("network is down"), "https://x/pr/3"]) as m:
            self.settle(d)
            t = self.store.get(tid)
            self.assertEqual(t.state, State.REVIEWING)
            self.assertEqual(m.call_count, 1)
            d.tick()
            self.assertEqual(m.call_count, 1)  # not on every tick
            self.clock.advance(daemon_mod.PUBLISH_RETRY_INTERVAL_S + 1)
            d.tick()
            self.assertEqual(m.call_count, 2)
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual(t.pr_url, "https://x/pr/3")
        self.assertEqual(len(calls(self.tmp, "claude")), 1)  # the review was not run again
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "approve")])

    def test_push_failing_five_times_escalates_with_the_error(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        tid = self.add()
        d = self.daemon()
        with mock.patch.object(daemon_mod.gitops, "push_and_pr",
                               side_effect=GitError("remote: permission denied")) as m:
            self.settle(d)
            for _ in range(8):
                if self.store.get(tid).state != State.REVIEWING:
                    break
                self.clock.advance(daemon_mod.PUBLISH_RETRY_INTERVAL_S + 1)
                d.tick()
        t = self.store.get(tid)
        self.assertEqual(t.state, State.ESCALATED)
        self.assertEqual(m.call_count, 5)
        self.assertIn("remote: permission denied", self.reasons(tid)[-1])
        self.assertIn("5", self.reasons(tid)[-1])
        self.assertEqual(len(calls(self.tmp, "claude")), 1)


DRAFT = ("Task body with `mach show 1` and https://example.invalid/notes.\n\n## Summary\n\n"
         + "Some words here. " * 10 + "\n")
POLISHED = DRAFT.replace("Task body with", "The body has")
TIMED_OUT = RunResult(exit_code=-15, final_message="", tokens=None, rate_limited=False,
                      reset_at=None, timed_out=True)


class PolishTests(DaemonTestBase):
    """The PR title and body run: codex works, claude reviews, agy (the compress ladder) polishes."""

    def setUp(self):
        super().setUp()
        bare = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(bare))
        git(self.repo, "remote", "add", "origin", str(bare))
        git(self.repo, "push", "-q", "origin", "main")
        self.published = []
        patcher = mock.patch.object(daemon_mod.gitops, "pr_merged", return_value=False)
        patcher.start()  # no real gh for the merge check
        self.addCleanup(patcher.stop)
        self.script("codex", work())
        self.script("claude", verdict("claude"))

    def publish(self, *failures):
        """Replace push_and_pr: fail with each GitError given, then record the title and body."""
        errors = list(failures)

        def push_and_pr(worktree, branch, title, body):
            if errors:
                raise errors.pop(0)
            self.published.append((title, body))
            return f"https://example.invalid/pr/{len(self.published)}"
        return mock.patch.object(daemon_mod.gitops, "push_and_pr", side_effect=push_and_pr)

    def polished(self, title="Polished title", body=POLISHED, **kw):
        return message("agy", json.dumps({"title": title, "body": body}), **kw)

    def assert_published_draft(self, tid, polish_outcome):
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts, t.ladder_step), (State.AWAITING_HUMAN, 1, 0))
        expected = [("work", "codex", "ok"), ("review", "claude", "approve")]
        if polish_outcome:
            expected.append(("polish", "agy", polish_outcome))
        self.assertEqual(self.runs(tid), expected)
        title, body = self.published[-1]
        self.assertEqual(title, "T")
        self.assertIn("## Reviewer notes", body)
        self.assertIn("Opened by machinations.", body)

    def test_happy_path_publishes_the_polished_text(self):
        self.script("agy", self.polished())
        real_run = daemon_mod.adapters.run
        with mock.patch.object(Daemon, "_pr_body", return_value=DRAFT), \
                mock.patch.object(daemon_mod.gitops, "_gh_existing_pr", return_value=None), \
                mock.patch.object(daemon_mod.gitops, "_gh_pr_create",
                                  return_value="https://example.invalid/pr/9") as create, \
                mock.patch.object(daemon_mod.adapters, "run", wraps=real_run) as spy:
            tid = self.add()
            self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts, t.pr_url),
                         (State.AWAITING_HUMAN, 1, "https://example.invalid/pr/9"))
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "approve"),
                                          ("polish", "agy", "ok")])
        self.assertEqual(self.store.runs(tid)[-1].attempt, 1)
        [c] = create.call_args_list
        self.assertEqual(c.args[2:], ("Polished title", POLISHED))
        self.assertIn("approved by claude", self.reasons(tid)[-1])
        spec = spy.call_args_list[-1].args[0]
        self.assertEqual((spec.vendor, spec.read_only, spec.schema, spec.writable),
                         ("agy", True, briefs.POLISH_SCHEMA, []))
        self.assertEqual(Path(spec.cwd).resolve(), Path(t.worktree).resolve())
        [pcall] = calls(self.tmp, "agy")
        self.assertIn("plan", pcall["argv"])
        prompt = pcall["argv"][-1]
        self.assertIn("Title: T\n", prompt)
        self.assertIn(DRAFT.rstrip(), prompt)
        self.assertIn("No AI vocabulary", prompt)

    def test_every_fallback_publishes_the_draft(self):
        real_run = daemon_mod.adapters.run

        def run(spec, *a, **kw):
            return TIMED_OUT if spec.vendor == "agy" and spec.prompt == "TIMEOUT" else \
                real_run(spec, *a, **kw)

        cases = [  # in order: rate_limited leaves agy cooling down for the no-polisher case
            ("rejected", self.polished(title="two\nlines")),
            ("unparseable", message("agy", "I tidied it up for you.")),
            ("failed", {"exit": 1, "stdout": "", "stderr": "boom\n", "write": {}, "sleep": 0}),
            ("timeout", None),
            ("rate_limited", rate_limited()),
            ("no polisher", None),
        ]
        d = self.daemon()
        for name, entry in cases:
            with self.subTest(name), self.publish(), \
                    mock.patch.object(daemon_mod.adapters, "run", side_effect=run), \
                    mock.patch.object(daemon_mod, "build_polish_brief",
                                      side_effect=lambda t, b: "TIMEOUT" if name == "timeout"
                                      else briefs.build_polish_brief(t, b)):
                if entry is not None:
                    self.script("agy", entry)
                tid = self.add()
                self.settle(d)
                outcome = {"unparseable": "rejected", "no polisher": None}.get(name, name)
                self.assert_published_draft(tid, outcome)
                if name == "rate_limited":
                    self.assertEqual(self.store.cooldown_until("agy"), self.clock.now + 900)

    def test_switch_off_makes_no_polish_run(self):
        self.script("agy", self.polished())
        with self.publish():
            tid = self.add()
            self.settle(self.daemon(dataclasses.replace(self.cfg, polish_pr_text=False)))
        self.assert_published_draft(tid, None)
        self.assertEqual(calls(self.tmp, "agy"), [])

    def test_no_origin_makes_no_polish_run(self):
        git(self.repo, "remote", "remove", "origin")
        self.script("agy", self.polished())
        tid = self.add()
        self.settle(self.daemon())
        t = self.store.get(tid)
        self.assertEqual((t.state, t.pr_url), (State.AWAITING_HUMAN, None))
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "approve")])
        self.assertEqual(calls(self.tmp, "agy"), [])

    def test_paused_when_approved_publishes_the_draft(self):
        self.script("claude", verdict("claude", sleep=1))
        self.script("agy", self.polished())
        with self.publish():
            tid = self.add()
            d = self.daemon()
            self.wait_for_job_pid(d, tid, "review")
            self.touch(PAUSE_FILE)
            d.drain()
        self.assert_published_draft(tid, None)

    def test_publish_retry_reuses_the_polished_text(self):
        self.script("agy", self.polished())
        with mock.patch.object(Daemon, "_pr_body", return_value=DRAFT), \
                self.publish(GitError("network is down")) as push:
            tid = self.add()
            d = self.daemon()
            self.settle(d)
            self.assertEqual(self.store.get(tid).state, State.REVIEWING)
            self.clock.advance(daemon_mod.PUBLISH_RETRY_INTERVAL_S + 1)
            d.tick()
            self.assertEqual(push.call_count, 2)
        self.assertEqual(self.published, [("Polished title", POLISHED)])
        self.assertEqual(len(calls(self.tmp, "agy")), 1)
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts), (State.AWAITING_HUMAN, 1))
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "approve"),
                                          ("polish", "agy", "ok")])

    def start_slow_polish(self, d):
        self.script("agy", self.polished(sleep=30))
        tid = self.add()
        job = self.wait_for_job_pid(d, tid, "polish")
        self.wait_for_call("agy")
        self.assertEqual(d._running()["agy"], 1)
        self.assertEqual(job.expect, State.REVIEWING)
        return tid

    def assert_stopped_in_reviewing(self, d, tid, outcome):
        self.assertEqual(d.in_flight, 0)
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts, t.review_retries), (State.REVIEWING, 1, 0))
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "approve"),
                                          ("polish", "agy", outcome)])
        self.assertEqual(self.published, [])

    def test_pause_kill_during_polish_stays_reviewing(self):
        with self.publish():
            d = self.daemon()
            tid = self.start_slow_polish(d)
            self.touch(PAUSE_FILE)
            self.touch(KILL_FILE)
            start = time.monotonic()
            d.tick()
            d.drain(timeout=10)
            self.assertLess(time.monotonic() - start, 10)
            self.assert_stopped_in_reviewing(d, tid, "killed")
            (self.cfg.home / PAUSE_FILE).unlink()
            self.settle(d)  # on resume the approved draft is published, not polished again
        self.assert_published_draft(tid, "killed")
        self.assertEqual(len(calls(self.tmp, "agy")), 1)

    def test_close_during_polish_stays_reviewing(self):
        with self.publish():
            d = self.daemon()
            tid = self.start_slow_polish(d)
            start = time.monotonic()
            d.close()
            self.assertLess(time.monotonic() - start, 10)
        self.assert_stopped_in_reviewing(d, tid, "killed")
        self.assertEqual(self.store.open_runs(), [])

    def test_cancel_during_polish_discards_it(self):
        with self.publish():
            d = self.daemon()
            tid = self.start_slow_polish(d)
            self.store.transition(tid, State.CANCELLED, reason="cancel by human")
            d.tick()
            d.drain(timeout=10)
            self.settle(d)
        self.assertEqual(d.in_flight, 0)
        self.assertEqual(self.store.get(tid).state, State.CANCELLED)
        self.assertEqual(self.runs(tid)[-1], ("polish", "agy", "discarded"))
        self.assertEqual(self.published, [])


class ControlTests(DaemonTestBase):
    def test_awaiting_approval_is_not_dispatched(self):
        tid = self.add(needs_approval=True)
        d = self.daemon()
        d.tick()
        d.drain()
        self.assertEqual(self.store.get(tid).state, State.AWAITING_APPROVAL)
        self.assertEqual(self.store.runs(tid), [])
        self.assertEqual(calls(self.tmp, "codex"), [])

    def test_pause_file_stops_dispatch(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        tid = self.add()
        d = self.daemon()
        self.touch(PAUSE_FILE)
        d.tick()
        d.drain()
        self.assertEqual(self.store.get(tid).state, State.QUEUED)
        self.assertEqual(self.store.runs(tid), [])
        (self.cfg.home / PAUSE_FILE).unlink()
        self.settle(d)
        self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)

    def test_kill_file_terminates_running_worker(self):
        self.script("codex", work(sleep=30))
        tid = self.add()
        d = self.daemon()
        d.tick()
        self.wait_for_call("codex")
        self.touch(PAUSE_FILE)
        self.touch(KILL_FILE)
        start = time.monotonic()
        d.tick()
        d.drain(timeout=10)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(d.in_flight, 0)
        self.assertFalse((self.cfg.home / KILL_FILE).exists())
        [run] = self.store.runs(tid)
        self.assertEqual(run.outcome, "killed")
        self.assertLess(run.exit_code, 0)
        t = self.store.get(tid)
        self.assertEqual(t.state, State.QUEUED)  # PAUSE keeps it from being redispatched
        self.assertEqual((t.attempts, t.ladder_step), (0, 0))  # a human kill is not an attempt

    def test_cancel_while_running_kills_child_and_discards_result(self):
        self.script("codex", work(sleep=30))
        tid = self.add()
        d = self.daemon()
        d.tick()
        self.wait_for_call("codex")
        self.store.transition(tid, State.CANCELLED, reason="cancel by human")
        start = time.monotonic()
        d.tick()
        d.drain(timeout=10)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(d.in_flight, 0)
        self.assertEqual(self.store.get(tid).state, State.CANCELLED)
        self.assertEqual(self.runs(tid), [("work", "codex", "discarded")])
        self.assertEqual(self.states(tid), ["queued", "running", "cancelled"])

    def test_restart_mid_run_requeues_and_marks_run_orphaned(self):
        self.script("codex", work(sleep=30), work())
        self.script("claude", verdict("claude"))
        tid = self.add()
        d1 = self.daemon()
        d1.tick()
        self.wait_for_call("codex")
        d2 = self.daemon()
        d2.recover()
        [run] = self.store.runs(tid)
        self.assertEqual(run.outcome, "orphaned")
        t = self.store.get(tid)
        self.assertEqual(t.state, State.QUEUED)
        self.assertEqual(t.last_failure, "daemon restarted mid-run")
        self.assertEqual(t.attempts, 1)
        d1._jobs.clear()  # the old process is gone; its result is never reaped
        d1.close()
        self.settle(d2)
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual((t.attempts, t.branch), (2, f"mach/{tid}-a2"))
        self.assertEqual(self.runs(tid), [("work", "codex", "orphaned"), ("work", "codex", "ok"),
                                          ("review", "claude", "approve")])

    def test_restart_mid_review_keeps_reviewing_and_reviews_again(self):
        self.script("codex", work())
        self.script("claude", verdict("claude", sleep=30), verdict("claude"))
        tid = self.add()
        d1 = self.daemon()
        for _ in range(5):
            d1.tick()
            if self.store.get(tid).state == State.REVIEWING and d1.in_flight:
                break
            d1.drain()
        self.wait_for_call("claude")
        d2 = self.daemon()
        d2.recover()
        self.assertEqual(self.store.get(tid).state, State.REVIEWING)
        d1._jobs.clear()
        d1.close()
        self.settle(d2)
        t = self.store.get(tid)
        self.assertEqual(t.state, State.AWAITING_HUMAN)
        self.assertEqual((t.attempts, t.review_retries), (1, 0))
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "orphaned"),
                                          ("review", "claude", "approve")])

    def test_kill_file_stops_a_running_verify_without_costing_an_attempt(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        tid = self.add(verify="if [ -e go ]; then grep -q good result.txt; else sleep 30; fi")
        d = self.daemon()
        self.wait_for_job_pid(d, tid, "verify")
        self.touch(PAUSE_FILE)
        self.touch(KILL_FILE)
        start = time.monotonic()
        d.tick()
        d.drain(timeout=10)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(d.in_flight, 0)
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts), (State.VERIFYING, 1))
        (Path(t.worktree) / "go").touch()
        (self.cfg.home / PAUSE_FILE).unlink()
        self.settle(d)
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts), (State.AWAITING_HUMAN, 1))

    def test_cancel_kills_a_running_verify(self):
        self.script("codex", work())
        tid = self.add(verify="sleep 30")
        d = self.daemon()
        self.wait_for_job_pid(d, tid, "verify")
        self.store.transition(tid, State.CANCELLED, reason="cancel by human")
        start = time.monotonic()
        d.tick()
        d.drain(timeout=10)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(d.in_flight, 0)
        self.assertEqual(self.store.get(tid).state, State.CANCELLED)

    def test_close_returns_a_running_worker_without_costing_an_attempt(self):
        self.script("codex", work(sleep=30))
        tid = self.add()
        d = self.daemon()
        d.tick()
        self.wait_for_call("codex")
        start = time.monotonic()
        d.close()
        self.assertLess(time.monotonic() - start, 10)
        t = self.store.get(tid)
        self.assertEqual(t.state, State.QUEUED)
        self.assertEqual((t.attempts, t.ladder_step), (0, 0))
        self.assertEqual(self.runs(tid), [("work", "codex", "killed")])
        self.assertEqual(self.store.open_runs(), [])

    def test_close_leaves_a_running_review_in_reviewing(self):
        self.script("codex", work())
        self.script("claude", verdict("claude", sleep=30))
        tid = self.add()
        d = self.daemon()
        self.wait_for_job_pid(d, tid, "review")
        d.close()
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts, t.review_retries), (State.REVIEWING, 1, 0))
        self.assertEqual(self.runs(tid), [("work", "codex", "ok"), ("review", "claude", "killed")])

    def test_close_reaps_finished_jobs_and_restart_resumes_verify(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        tid = self.add()
        d1 = self.daemon()
        d1.tick()
        job = d1._jobs[tid]
        job.future.result(timeout=20)
        d1.close()
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts), (State.VERIFYING, 1))
        self.assertEqual(self.runs(tid), [("work", "codex", "ok")])
        d2 = self.daemon()
        d2.recover()
        self.assertEqual(self.store.get(tid).state, State.VERIFYING)  # verify is free to redo
        self.settle(d2)
        t = self.store.get(tid)
        self.assertEqual((t.state, t.attempts), (State.AWAITING_HUMAN, 1))

    def test_recover_kills_orphaned_process_groups_it_led(self):
        tid = self.add()
        self.store.transition(tid, State.RUNNING, reason="test", attempts=1)
        leader = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        member = subprocess.Popen(["/bin/sleep", "30"])  # pid not leading a group
        self.addCleanup(leader.kill)
        self.addCleanup(member.kill)
        for pid in (leader.pid, member.pid):
            rid = self.store.start_run(tid, "work", 1, "codex", "m", "low")
            self.store.set_run_pid(rid, pid)
        self.daemon().recover()
        self.assertEqual(leader.wait(5), -15)
        self.assertIsNone(member.poll())
        self.assertEqual([r.outcome for r in self.store.runs(tid)], ["orphaned", "orphaned"])

    def test_second_daemon_refuses_lock(self):
        tid = self.add()
        self.store.transition(tid, State.RUNNING, reason="test", attempts=1)
        d1 = self.daemon()
        self.assertTrue(d1.acquire_lock())
        d2 = self.daemon()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = d2.run_forever()
        self.assertEqual(code, 1)
        self.assertIn("machd is already running", err.getvalue())
        self.assertEqual(self.store.get(tid).state, State.RUNNING)  # no recovery ran

    def test_worker_env_has_no_unlisted_variables(self):
        self.script("codex", work())
        self.script("claude", verdict("claude"))
        env_file = self.tmp / "verify-env.txt"
        secrets = {"MACH_TEST_SECRET": "s3cret", "ANTHROPIC_API_KEY": "k", "GH_TOKEN": "t"}
        real_run = daemon_mod.adapters.run
        with mock.patch.dict(os.environ, secrets), \
                mock.patch.object(daemon_mod.adapters, "run", wraps=real_run) as spy:
            tid = self.add(verify=f"env > {env_file}; grep -q good result.txt")
            self.settle(self.daemon())
        self.assertEqual(self.store.get(tid).state, State.AWAITING_HUMAN)
        allowed = set(self.cfg.env_allow) | set(daemon_mod.adapters.base.GIT_LOCKDOWN)
        self.assertEqual(spy.call_count, 2)
        for c in spy.call_args_list:
            env = c.args[2]
            self.assertEqual(set(env), (set(self.cfg.env_allow) & set(os.environ))
                             | set(daemon_mod.adapters.base.GIT_LOCKDOWN))
        # What the child saw. macOS CoreFoundation sets __CF_USER_TEXT_ENCODING inside the
        # interpreter process itself; nothing else may appear.
        for vendor in ("codex", "claude"):
            [env] = envs(self.tmp, vendor)
            self.assertFalse(set(env) & set(secrets), vendor)
            self.assertLessEqual(set(env) - allowed, {"__CF_USER_TEXT_ENCODING"}, vendor)
            self.assertIn("PATH", env)
        verify_keys = {line.split("=", 1)[0] for line in env_file.read_text().splitlines()
                       if "=" in line}
        self.assertFalse(verify_keys & set(secrets))
        self.assertLessEqual(verify_keys - allowed,
                             {"PWD", "SHLVL", "_", "OLDPWD", "__CF_USER_TEXT_ENCODING"})


if __name__ == "__main__":
    unittest.main()
