"""machd: the scheduling loop.

Each task phase (work, verify, review, compress, polish) runs as a blocking job in a thread pool.
Job threads only run subprocesses and git reads; every task state transition happens on the
main thread, in tick(), when the finished job is reaped. One job per task at a time."""
import fcntl
import logging
import os
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from . import adapters, gitops, router
from .adapters import RunResult, RunSpec
from .briefs import (POLISH_SCHEMA, VERDICT_SCHEMA, build_compress_brief, build_polish_brief,
                     build_review_brief, build_work_brief, fold_summary, parse_polish,
                     parse_verdict, polish_problem, read_handoff, resolve_verify, truncate_tail)
from .cli import KILL_FILE, PAUSE_FILE, WAKE_FILE
from .config import Config, ConfigError, RepoCfg, Rung, default_config_path, load_config
from .gitops import GitError
from .model import InvalidTransition, State, Task
from .store import Store
from .verifier import VerifyResult, run_verify

log = logging.getLogger("machd")
log.addHandler(logging.NullHandler())  # silent unless main() (or a host) configures logging

LOCK_FILE = "machd.lock"
RATE_LIMIT_BACKOFF_S = 900
MERGE_CHECK_INTERVAL_S = 600
RESTART_REASON = "daemon restarted mid-run"
REASON_CAP_CHARS = 1000
MAX_RATE_LIMIT_STREAK = 5    # consecutive rate-limited work runs before a task escalates
MAX_PUBLISH_FAILURES = 5     # failed push/PR tries after an approval before it escalates
PUBLISH_RETRY_INTERVAL_S = 60
PROTECTED_HINT = ("Leave those files exactly as they are, and report any change they need "
                  "under `## Unresolved` in HANDOFF.md.")


class TaskError(Exception):
    """A problem with one task's definition or config; its message is the escalation reason."""


@dataclass
class _Out:
    """What a job thread hands back. Filled in as the job goes, so a later failure keeps
    what came before it (the worktree, say)."""
    run: RunResult | None = None
    verify: VerifyResult | None = None
    worktree: Path | None = None
    branch: str | None = None
    error: str | None = None


@dataclass(eq=False)
class _Job:
    task: Task            # snapshot taken when the job was submitted
    kind: str             # 'work' | 'verify' | 'review' | 'compress' | 'polish'
    expect: State         # the task's state while this job is valid
    rung: Rung | None = None
    run_id: int | None = None
    summary: str = ""     # compress: the folded summary being compressed
    future: Future | None = None
    pid: int | None = None
    kill_requested: bool = False
    finished: bool = False  # finish_run already written
    out: _Out = field(default_factory=_Out)


def _describe(e: BaseException) -> str:
    if isinstance(e, (GitError, TaskError)):
        return str(e) or type(e).__name__
    return f"{type(e).__name__}: {e}"


def _tail_file(path: Path, cap: int) -> str:
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - cap * 4))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return truncate_tail(text, cap)


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


class Daemon:
    def __init__(self, cfg: Config, store: Store, clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.store = store
        self.clock = clock
        self._pool = ThreadPoolExecutor(max_workers=max(1, cfg.max_workers) + 1,
                                        thread_name_prefix="machd-job")
        self._jobs: dict[int, _Job] = {}
        self._merge_checked: dict[int, float] = {}
        # Approved but not yet pushed: task id -> (reviewer, PR title, PR body), and failed
        # tries so far with the time of the last. The title and body are the draft until a
        # polish run replaces them. In memory: after a restart the task is reviewed again.
        self._approved: dict[int, tuple[Rung, str, str]] = {}
        self._publish_failures: dict[int, tuple[int, float]] = {}
        self._wakeup = threading.Event()
        self._stop = False
        self._lock_fd: int | None = None
        self._closed = False

    # ---- public ---------------------------------------------------------------------

    @property
    def in_flight(self) -> int:
        return len(self._jobs)

    def tick(self) -> None:
        """One pass. A failure while handling one task escalates that task; it never
        stops the pass."""
        now = self.clock()
        self._check_kill_file()
        self._kill_cancelled()
        self._reap(now)
        if not self._paused():
            self._start_verifies()
            self._start_reviews(now)
            self._dispatch(now)
        self._check_merges(now)

    def drain(self, timeout: float = 30) -> None:
        """Wait for the in-flight jobs, then tick. For tests."""
        futures = [j.future for j in self._jobs.values() if j.future is not None]
        if futures:
            wait(futures, timeout=timeout)
        self.tick()

    def recover(self) -> None:
        """Once at start, before any job: nothing from a previous process is still ours."""
        for run in self.store.open_runs():
            # A child of a daemon that died may still be running. Every child leads its own
            # process group; a pid that no longer does is someone else's now.
            if run.pid and adapters.kill_group_if_leader(run.pid):
                log.warning("recovery: killed orphaned process group %s (run %s)", run.pid, run.id)
            try:
                self.store.finish_run(run.id, exit_code=None, outcome="orphaned")
            except KeyError:
                pass
        for task in self.store.list([State.RUNNING]):
            try:
                self.store.transition(task.id, State.QUEUED, reason=RESTART_REASON,
                                      last_failure=RESTART_REASON)
            except (InvalidTransition, KeyError) as e:
                log.warning("recovery: task %s: %s", task.id, e)
        # A task in 'verifying' stays there; its committed work is verified again, which costs
        # no tokens and no attempt. A task in 'reviewing' stays there; tick() reviews it again.

    def acquire_lock(self) -> bool:
        if self._lock_fd is not None:
            return True
        self.cfg.home.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.cfg.home / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._lock_fd = fd
        return True

    def run_forever(self) -> int:
        """Lock, recover, then loop: tick, sleep until tick_seconds pass, the wake file
        changes, a job finishes, or SIGUSR1 arrives. Returns 1 if another machd holds the lock."""
        if not self.acquire_lock():
            print("machd is already running", file=sys.stderr)
            return 1
        self._install_signals()
        try:
            self.recover()
            log.info("machd started (home %s)", self.cfg.home)
            while not self._stop:
                try:
                    self.tick()
                except Exception:
                    log.exception("tick failed")
                self._sleep()
        finally:
            self.close()
        log.info("machd stopped")
        return 0

    def stop(self) -> None:
        self._stop = True
        self._wakeup.set()

    def close(self) -> None:
        """Stop without costing a task an attempt. Jobs that already finished are reaped
        normally; the rest are killed and reaped as killed: a work task goes back to
        'queued' with the attempt refunded, a review or verify task stays where it is."""
        if self._closed:
            return
        self._closed = True  # also stops reaping from starting new jobs
        try:
            self._reap(self.clock())
            for job in self._jobs.values():
                self._kill_job(job)
            futures = [j.future for j in self._jobs.values() if j.future is not None]
            if futures:
                wait(futures)
            self._reap(self.clock())
        except Exception:
            log.exception("close: reaping in-flight jobs failed")
        self._pool.shutdown(wait=True, cancel_futures=True)
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    # ---- loop plumbing --------------------------------------------------------------

    def _install_signals(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        signal.signal(signal.SIGTERM, lambda *_: self.stop())
        signal.signal(signal.SIGINT, lambda *_: self.stop())
        signal.signal(signal.SIGUSR1, lambda *_: self._wakeup.set())

    def _sleep(self) -> None:
        deadline = time.monotonic() + self.cfg.tick_seconds
        wake = self.cfg.home / WAKE_FILE
        seen = _mtime(wake)
        while not self._stop:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._wakeup.wait(min(1.0, remaining)):
                self._wakeup.clear()
                return
            if _mtime(wake) != seen:
                return

    def _paused(self) -> bool:
        return (self.cfg.home / PAUSE_FILE).exists()

    def _full(self) -> bool:
        return len(self._jobs) >= self.cfg.max_workers

    def _running(self) -> Counter[str]:
        return Counter(j.rung.vendor for j in self._jobs.values() if j.rung is not None)

    def _log_dir(self, task_id: int) -> Path:
        d = self.cfg.home / "logs" / str(task_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _run_log_base(self, job: _Job) -> Path:
        return self._log_dir(job.task.id) / f"run-{job.run_id}-{job.kind}"

    def _verify_log(self, task: Task) -> Path:
        return self._log_dir(task.id) / f"verify-{Path(task.worktree).name}.log"

    def _repo(self, task: Task) -> RepoCfg:
        try:
            return self.cfg.repos[task.repo]
        except KeyError:
            raise TaskError(f"unknown repo {task.repo!r}") from None

    def _base(self, task: Task, repo: RepoCfg) -> str:
        # The commit create_worktree branched from, even if origin/<default> moved since.
        return gitops.merge_base(Path(task.worktree), gitops.base_ref(repo))

    def _guard(self, task_id: int, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception as e:
            log.exception("task %s failed", task_id)
            self._escalate(task_id, _describe(e))

    # ---- jobs -----------------------------------------------------------------------

    def _submit(self, job: _Job, fn: Callable, *args) -> None:
        def runner() -> None:
            try:
                fn(job, *args)
            except Exception as e:  # never lost in the pool: reaped as this task's error
                log.exception("task %s: %s job raised", job.task.id, job.kind)
                job.out.error = _describe(e)

        self._jobs[job.task.id] = job
        job.future = self._pool.submit(runner)
        job.future.add_done_callback(lambda _f: self._wakeup.set())

    def _start_run(self, job: _Job) -> None:
        r = job.rung
        job.run_id = self.store.start_run(job.task.id, job.kind, job.task.attempts,
                                          r.vendor, r.model, r.effort)

    def _finish_run(self, job: _Job, result: RunResult | None, outcome: str) -> None:
        if job.run_id is None or job.finished:
            return
        job.finished = True
        self.store.finish_run(job.run_id, exit_code=result.exit_code if result else None,
                              outcome=outcome, tokens=result.tokens if result else None)

    def _on_start(self, job: _Job, pid: int) -> None:
        job.pid = pid
        if job.run_id is not None:  # verify jobs have no run row
            self.store.set_run_pid(job.run_id, pid)
        if job.kill_requested:
            adapters.kill(pid)

    def _kill_job(self, job: _Job) -> None:
        job.kill_requested = True
        if job.pid:
            adapters.kill(job.pid)

    def _run_agent(self, job: _Job, prompt: str, *, cwd: Path, writable: list[Path],
                   read_only: bool, schema: dict | None) -> RunResult | None:
        if job.kill_requested:
            return None
        base = self._run_log_base(job)
        Path(str(base) + ".prompt.md").write_text(prompt)
        r = job.rung
        spec = RunSpec(vendor=r.vendor, model=r.model, effort=r.effort, prompt=prompt, cwd=cwd,
                       writable=writable, read_only=read_only,
                       timeout_s=self.cfg.worker_timeout_s, schema=schema, log_path=base)
        return adapters.run(spec, self.cfg.vendors[r.vendor].bin,
                            adapters.worker_env(self.cfg.env_allow),
                            on_start=lambda pid: self._on_start(job, pid))

    def _work_job(self, job: _Job, repo: RepoCfg, seq: int) -> None:
        task = job.task
        wt, branch = gitops.create_worktree(repo, task.id, seq, self.cfg.home)
        job.out.worktree, job.out.branch = wt, branch
        brief = build_work_brief(task, repo, self.cfg, worktree=wt)
        job.out.run = self._run_agent(job, brief, cwd=wt, writable=list(repo.writable_caches),
                                      read_only=False, schema=None)

    def _verify_job(self, job: _Job, cmd: str, writable: list[Path]) -> None:
        task = job.task
        job.out.verify = run_verify(cmd, Path(task.worktree),
                                    adapters.worker_env(self.cfg.env_allow),
                                    self.cfg.verify_timeout_s, self.cfg.failure_cap_chars,
                                    self._verify_log(task), writable=writable,
                                    on_start=lambda pid: self._on_start(job, pid))

    def _review_job(self, job: _Job, repo: RepoCfg) -> None:
        task = job.task
        wt = Path(task.worktree)
        d = gitops.diff(wt, self._base(task, repo))
        brief = build_review_brief(task, d, self._verify_output(task), self.cfg, worktree=wt)
        job.out.run = self._run_agent(job, brief, cwd=wt, writable=[], read_only=True,
                                      schema=VERDICT_SCHEMA)

    def _compress_job(self, job: _Job) -> None:
        brief = build_compress_brief(job.summary, self.cfg.summary_cap_chars)
        job.out.run = self._run_agent(job, brief, cwd=self._log_dir(job.task.id), writable=[],
                                      read_only=True, schema=None)

    def _polish_job(self, job: _Job, title: str, body: str) -> None:
        job.out.run = self._run_agent(job, build_polish_brief(title, body),
                                      cwd=Path(job.task.worktree), writable=[], read_only=True,
                                      schema=POLISH_SCHEMA)

    def _verify_output(self, task: Task) -> str:
        if task.cls in self.cfg.review_only_classes:
            return "(verify skipped: review-only class)"
        text = _tail_file(self._verify_log(task), self.cfg.failure_cap_chars)
        return text or "(verify output not available)"

    def _run_output(self, job: _Job, result: RunResult | None) -> str:
        base = self._run_log_base(job)
        half = self.cfg.failure_cap_chars // 2
        parts = []
        for suffix, label in ((".err", "stderr"), (".out", "stdout")):
            text = _tail_file(Path(str(base) + suffix), half).strip()
            if text:
                parts.append(f"{label} (tail):\n{text}")
        if not parts and result is not None and result.final_message.strip():
            parts.append(truncate_tail(result.final_message.strip(), half))
        return "\n\n".join(parts)

    # ---- tick phases ----------------------------------------------------------------

    def _check_kill_file(self) -> None:
        kill_file = self.cfg.home / KILL_FILE
        if not kill_file.exists():
            return
        log.warning("KILL file found: terminating every open run")
        for job in self._jobs.values():
            self._kill_job(job)  # also covers a child that has not started yet
        for run in self.store.open_runs():
            if run.pid:
                adapters.kill(run.pid)
        kill_file.unlink(missing_ok=True)

    def _kill_cancelled(self) -> None:
        for job in list(self._jobs.values()):
            try:
                state = self.store.get(job.task.id).state
            except KeyError:
                state = None
            if state != job.expect and not job.kill_requested:
                log.info("task %s is now %s: killing its %s job", job.task.id, state, job.kind)
                self._kill_job(job)

    def _reap(self, now: float) -> None:
        for task_id, job in list(self._jobs.items()):
            if not job.future.done():
                continue
            del self._jobs[task_id]
            try:
                self._handle(job, now)
            except Exception as e:
                log.exception("task %s: handling its %s job failed", task_id, job.kind)
                try:
                    self._finish_run(job, job.out.run, "error")
                except Exception:
                    log.exception("task %s: could not finish run %s", task_id, job.run_id)
                self._escalate(task_id, _describe(e))

    def _handle(self, job: _Job, now: float) -> None:
        job.future.result()  # the runner catches everything; this only surfaces a bug
        out = job.out
        task = self.store.get(job.task.id)
        if out.worktree is not None:
            task = self.store.update(task.id, worktree=str(out.worktree), branch=out.branch)
        if task.state != job.expect:
            # Cancelled (or otherwise moved) by the human while the job ran: drop the result.
            self._finish_run(job, out.run, "discarded")
            log.info("task %s: %s result discarded, task is %s", task.id, job.kind, task.state)
            return
        if out.error and job.kind not in ("compress", "polish"):
            self._finish_run(job, out.run, "error")
            self._escalate(task.id, out.error)
            return
        getattr(self, f"_reaped_{job.kind}")(job, task, out, now)

    def _killed_by(self) -> str:
        return "machd stopping" if self._closed else "mach pause --kill"

    def _reaped_work(self, job: _Job, task: Task, out: _Out, now: float) -> None:
        r = out.run
        if job.kill_requested and (r is None or r.exit_code != 0):
            self._finish_run(job, r, "killed")
            self._discard_worktree(task)
            self.store.transition(task.id, State.QUEUED,
                                  reason=f"worker killed by {self._killed_by()}; not an attempt",
                                  attempts=max(0, task.attempts - 1))
            return
        # A timeout is a failed attempt even if the output mentions limits; otherwise a hung
        # worker would be refunded and rerun forever.
        if r.rate_limited and not r.timed_out:
            self._finish_run(job, r, "rate_limited")
            self._cooldown(job, r, now)
            self._discard_worktree(task)
            refund = max(0, task.attempts - 1)
            if self._rate_limit_streak(task.id) >= MAX_RATE_LIMIT_STREAK:
                self._escalate(task.id, f"rate limited {MAX_RATE_LIMIT_STREAK} times in a row",
                               self._run_output(job, r), attempts=refund)
                return
            self.store.transition(task.id, State.QUEUED,
                                  reason=f"rate limited on {job.rung.vendor}; not an attempt",
                                  attempts=refund)
            return
        if r.timed_out or r.exit_code != 0:
            self._finish_run(job, r, "timeout" if r.timed_out else "failed")
            reason = (f"worker timed out after {self.cfg.worker_timeout_s}s" if r.timed_out
                      else f"worker exited with code {r.exit_code}")
            self._fail_attempt(task, reason, self._run_output(job, r))
            return
        repo = self._repo(task)
        wt = Path(task.worktree)
        base = self._base(task, repo)
        if not gitops.has_changes(wt, base):
            self._finish_run(job, r, "no_changes")
            self._fail_attempt(task, "no changes produced", self._run_output(job, r))
            return
        # HANDOFF.md is the daemon's contract file and is never committed.
        touched = self.cfg.protected(task.cls, [p for p in gitops.changed_files(wt, base)
                                                if p != gitops.HANDOFF])
        if touched:
            self._finish_run(job, r, "protected_paths")
            self._fail_attempt(task, f"attempt modified protected files: {', '.join(touched)}. "
                               f"{PROTECTED_HINT}")
            return
        self._finish_run(job, r, "ok")
        gitops.commit_all(wt, f"mach task {task.id} attempt {task.attempts}: {task.title}")
        summary = fold_summary(task.summary, read_handoff(wt), task.attempts)
        if len(summary) > self.cfg.summary_cap_chars:
            if self._start_compress(task, summary, now):
                return
            summary = truncate_tail(summary, self.cfg.summary_cap_chars)
        self._after_work(task, summary)

    def _rate_limit_streak(self, task_id: int) -> int:
        """How many of the task's latest work runs were rate limited, back to the last that
        was not. From the runs table, so it survives a restart."""
        n = 0
        for run in reversed(self.store.runs(task_id)):
            if run.kind != "work":
                continue
            if run.outcome != "rate_limited":
                break
            n += 1
        return n

    def _start_compress(self, task: Task, summary: str, now: float) -> bool:
        if self._paused() or self._closed:
            return False
        rung = router.pick_compressor(self.store, self.cfg, now, self._running())
        if rung is None:
            return False
        job = _Job(task=task, kind="compress", expect=State.RUNNING, rung=rung, summary=summary)
        self._start_run(job)
        self._submit(job, self._compress_job)
        return True

    def _reaped_compress(self, job: _Job, task: Task, out: _Out, now: float) -> None:
        r = out.run
        text = ""
        if out.error:
            outcome = "error"
            log.warning("task %s: compress failed: %s", task.id, out.error)
        elif r is None or job.kill_requested and r.exit_code != 0:
            outcome = "killed"
        elif r.rate_limited and not r.timed_out:
            outcome = "rate_limited"
            self._cooldown(job, r, now)
        elif r.exit_code != 0 or r.timed_out or not r.final_message.strip():
            outcome = "failed"
        else:
            outcome, text = "ok", r.final_message.strip()
        self._finish_run(job, r, outcome)
        # Falls back to the uncompressed summary's tail when the compressor gave nothing.
        self._after_work(task, truncate_tail(text or job.summary, self.cfg.summary_cap_chars))

    def _after_work(self, task: Task, summary: str) -> None:
        if task.cls in self.cfg.review_only_classes:
            self.store.transition(task.id, State.REVIEWING,
                                  reason="work done; review-only class skips verify",
                                  summary=summary, review_retries=0)
        else:
            self.store.transition(task.id, State.VERIFYING, reason="work done", summary=summary)

    def _start_verifies(self) -> None:
        for task in self.store.list([State.VERIFYING]):
            if task.id in self._jobs:
                continue
            if self._full():
                return
            self._guard(task.id, lambda t=task: self._submit_verify(t))

    def _submit_verify(self, task: Task) -> None:
        repo = self._repo(task)
        try:
            cmd = resolve_verify(task, repo)
        except KeyError:
            raise TaskError(f"repo {repo.name!r} has no verify command named "
                            f"{task.verify_cmd!r}") from None
        if cmd is None:
            raise TaskError(f"class {task.cls!r} needs a verify command and the task has none")
        self._submit(_Job(task=task, kind="verify", expect=State.VERIFYING), self._verify_job, cmd,
                     list(repo.writable_caches))

    def _reaped_verify(self, job: _Job, task: Task, out: _Out, now: float) -> None:
        v = out.verify
        if job.kill_requested and not v.passed:
            # Stays in 'verifying'; the verify runs again once the daemon is unpaused or back.
            log.info("task %s: verify killed by %s; not an attempt", task.id, self._killed_by())
            return
        if v.passed:
            self.store.transition(task.id, State.REVIEWING, reason="verify passed",
                                  review_retries=0)
        else:
            self._fail_attempt(task, "verify timed out" if v.timed_out else "verify failed",
                               v.output)

    def _start_reviews(self, now: float) -> None:
        reviewing = self.store.list([State.REVIEWING])
        ids = {t.id for t in reviewing}
        for task_id in [k for k in self._approved if k not in ids]:
            self._forget_approval(task_id)  # cancelled or moved on by the human
        for task in reviewing:
            if task.id in self._jobs:
                continue
            if task.id in self._approved:
                _, last = self._publish_failures.get(task.id, (0, 0.0))
                if now - last >= PUBLISH_RETRY_INTERVAL_S:
                    self._guard(task.id, lambda t=task: self._publish(t, now))
                continue
            if self._full():
                return
            self._guard(task.id, lambda t=task: self._submit_review(t, now))

    def _submit_review(self, task: Task, now: float) -> None:
        rung = router.pick_reviewer(task, self.store, self.cfg, now, self._running())
        if rung is None:
            limit = self.cfg.review_wait_limit_s
            if now - task.state_since > limit:
                self._escalate(task.id, f"no reviewer available for {limit / 3600:g}h")
            return
        repo = self._repo(task)
        job = _Job(task=task, kind="review", expect=State.REVIEWING, rung=rung)
        self._start_run(job)
        self._submit(job, self._review_job, repo)

    def _reaped_review(self, job: _Job, task: Task, out: _Out, now: float) -> None:
        r = out.run
        if job.kill_requested and (r is None or r.exit_code != 0):
            self._finish_run(job, r, "killed")  # stays in reviewing; reviewed again later
            return
        if r.rate_limited and not r.timed_out:
            self._finish_run(job, r, "rate_limited")
            self._cooldown(job, r, now)
            return
        try:
            if r.exit_code != 0 or r.timed_out:
                raise ValueError(f"reviewer exited with code {r.exit_code}")
            approved, reasons = self._parse_output(job, r, parse_verdict)
        except ValueError as e:
            self._finish_run(job, r, "unparseable" if r.exit_code == 0 and not r.timed_out
                             else "failed")
            retries = task.review_retries + 1
            if retries > self.cfg.max_review_retries:
                self._escalate(task.id, "reviewer output unparseable",
                               f"{e}\n\n{self._run_output(job, r)}", review_retries=retries)
            else:
                self.store.update(task.id, review_retries=retries)
            return
        if not approved:
            self._finish_run(job, r, "changes")
            notes = "\n".join(f"- {x}" for x in reasons) or "(no reasons given)"
            self._fail_attempt(task, "reviewer requested changes",
                               f"Reviewer ({job.rung.vendor}) asked for:\n{notes}")
            return
        self._finish_run(job, r, "approve")
        self._approved[task.id] = (job.rung, task.title, self._pr_body(task, job.rung, reasons))
        if not self._start_polish(task, now):
            self._publish(task, now)

    def _start_polish(self, task: Task, now: float) -> bool:
        """One cheap read-only run that edits the PR title and body to the writing rules.
        Skipped, and the draft published, whenever it cannot run; no origin means no PR."""
        if not self.cfg.polish_pr_text or self._paused() or self._closed:
            return False
        try:
            if not gitops.has_origin(Path(task.worktree)):
                return False
        except GitError:
            return False  # _publish meets the same error and retries
        rung = router.pick_polisher(self.store, self.cfg, now, self._running())
        if rung is None:
            return False
        _, title, body = self._approved[task.id]
        job = _Job(task=task, kind="polish", expect=State.REVIEWING, rung=rung)
        self._start_run(job)
        self._submit(job, self._polish_job, title, body)
        return True

    def _reaped_polish(self, job: _Job, task: Task, out: _Out, now: float) -> None:
        r = out.run
        if job.kill_requested and (r is None or r.exit_code != 0):
            # Stays in 'reviewing' with the draft; a later tick publishes it.
            self._finish_run(job, r, "killed")
            return
        reviewer, title, body = self._approved[task.id]
        if out.error or r is None:
            outcome = "failed"
        elif r.rate_limited and not r.timed_out:
            outcome = "rate_limited"
            self._cooldown(job, r, now)
        elif r.timed_out:
            outcome = "timeout"
        elif r.exit_code != 0:
            outcome = "failed"
        else:
            try:
                new_title, new_body = self._parse_output(job, r, parse_polish)
                problem = polish_problem(body, new_title, new_body)
            except ValueError as e:
                problem = str(e)
            if problem:
                outcome = "rejected"
                log.info("task %s: polished PR text rejected: %s", task.id, problem)
            else:
                outcome = "ok"
                self._approved[task.id] = (reviewer, new_title.strip(), new_body)
        self._finish_run(job, r, outcome)
        self._publish(task, now)

    def _publish(self, task: Task, now: float) -> None:
        """Push the approved branch and open (or find) its PR. A git or gh failure keeps the
        task in 'reviewing' to try again on a later tick, without reviewing it again."""
        reviewer, title, body = self._approved[task.id]
        try:
            url = gitops.push_and_pr(Path(task.worktree), task.branch, title, body)
        except GitError as e:
            failures = self._publish_failures.get(task.id, (0, 0.0))[0] + 1
            if failures >= MAX_PUBLISH_FAILURES:
                self._forget_approval(task.id)
                self._escalate(task.id, f"push or PR failed {failures} times: {e}")
            else:
                self._publish_failures[task.id] = (failures, now)
                log.warning("task %s: push or PR failed (%d/%d), will retry: %s", task.id,
                            failures, MAX_PUBLISH_FAILURES, e)
            return
        self._forget_approval(task.id)
        where = f"PR {url}" if url else f"no remote; branch {task.branch} is ready"
        self.store.transition(task.id, State.AWAITING_HUMAN,
                              reason=f"approved by {reviewer.vendor}; {where}", pr_url=url,
                              last_failure="")

    def _forget_approval(self, task_id: int) -> None:
        self._approved.pop(task_id, None)
        self._publish_failures.pop(task_id, None)

    def _parse_output(self, job: _Job, r: RunResult, parse: Callable[[str], tuple]) -> tuple:
        try:
            return parse(r.final_message)
        except ValueError:
            stdout = _tail_file(Path(str(self._run_log_base(job)) + ".out"), 200_000)
            return parse(stdout)

    def _pr_body(self, task: Task, reviewer: Rung, reasons: list[str]) -> str:
        notes = "\n".join(f"- {x}" for x in reasons) or "- (none)"
        return (f"Task {task.id} ({task.cls}), attempt {task.attempts} by {task.author_vendor}; "
                f"verified by script and reviewed by {reviewer.vendor}/{reviewer.model}.\n\n"
                f"## Statement\n\n{task.statement[:20_000]}\n\n"
                f"## Acceptance\n\n{task.acceptance or '(none given)'}\n\n"
                f"## Reviewer notes\n\n{notes}\n\n"
                f"## Summary\n\n{task.summary}\n\n"
                "Opened by machinations. Merging is the human's call.\n")

    def _dispatch(self, now: float) -> None:
        for task in self.store.list([State.QUEUED]):
            if self._full():
                return
            if task.id in self._jobs:
                continue
            self._guard(task.id, lambda t=task: self._dispatch_one(t, now))

    def _dispatch_one(self, task: Task, now: float) -> None:
        # A dependency counts only once it is done (merged): this task branches from the
        # default branch, so the earlier work has to be on it.
        deps = {dep: self.store.get(dep).state for dep in task.after}
        cancelled = [dep for dep, state in deps.items() if state == State.CANCELLED]
        if cancelled:
            self._escalate(task.id, f"dependency {cancelled[0]} was cancelled")
            return
        if any(state != State.DONE for state in deps.values()):
            return  # stays queued until every dependency is done
        if task.attempts >= self.cfg.max_attempts:
            self._escalate(task.id, f"attempt limit reached ({task.attempts}/{self.cfg.max_attempts})",
                           task.last_failure)
            return
        repo = self._repo(task)
        if task.cls not in self.cfg.routing:
            raise TaskError(f"unknown class {task.cls!r}")
        rung = router.pick_worker(task, self.store, self.cfg, now, self._running())
        if rung is None:
            return  # every rung is busy, capped or cooling down; stays queued
        task = self.store.transition(
            task.id, State.RUNNING, reason=f"dispatched to {rung.vendor}/{rung.model}/{rung.effort}",
            attempts=task.attempts + 1, author_vendor=rung.vendor)
        # Worktree/branch suffix: the task's work-run count, so a rate-limit requeue or a
        # `mach retry` never collides with an earlier attempt's branch.
        seq = 1 + sum(1 for r in self.store.runs(task.id) if r.kind == "work")
        job = _Job(task=task, kind="work", expect=State.RUNNING, rung=rung)
        self._start_run(job)
        self._submit(job, self._work_job, repo, seq)

    def _check_merges(self, now: float) -> None:
        for task in self.store.list([State.AWAITING_HUMAN]):
            if not task.pr_url:
                continue
            last = self._merge_checked.get(task.id)
            if last is not None and now - last < MERGE_CHECK_INTERVAL_S:
                continue
            self._merge_checked[task.id] = now
            try:
                repo = self._repo(task)
                if not gitops.pr_merged(repo.path, task.pr_url):
                    continue
                self.store.transition(task.id, State.DONE, reason=f"PR merged: {task.pr_url}")
            except GitError as e:
                log.warning("task %s: merge check failed, will retry: %s", task.id, e)
                continue
            except Exception:
                log.exception("task %s: merge check failed", task.id)
                continue
            self._merge_checked.pop(task.id, None)
            if task.worktree:
                try:
                    gitops.remove_worktree(repo.path, Path(task.worktree))
                except Exception as e:
                    log.warning("task %s: could not remove worktree: %s", task.id, e)

    # ---- outcomes -------------------------------------------------------------------

    def _failure_text(self, reason: str, detail: str = "") -> str:
        cap = self.cfg.failure_cap_chars
        detail = (detail or "").strip()
        if not detail:
            return truncate_tail(reason, cap)
        return f"{reason}\n\n" + truncate_tail(detail, max(0, cap - len(reason) - 2))

    def _fail_attempt(self, task: Task, reason: str, detail: str = "") -> None:
        failure = self._failure_text(reason, detail)
        if task.attempts >= self.cfg.max_attempts:
            self.store.transition(
                task.id, State.ESCALATED,
                reason=f"{reason}; attempt limit reached ({task.attempts}/{self.cfg.max_attempts})",
                last_failure=failure)
            return
        self._discard_worktree(task)
        self.store.transition(task.id, State.QUEUED, reason=reason,
                              ladder_step=task.ladder_step + 1, last_failure=failure)

    def _escalate(self, task_id: int, reason: str, detail: str = "", **fields) -> None:
        try:
            self.store.transition(task_id, State.ESCALATED, reason=reason[:REASON_CAP_CHARS],
                                  last_failure=self._failure_text(reason, detail), **fields)
        except (InvalidTransition, KeyError) as e:
            log.error("task %s: cannot escalate (%s); reason was: %s", task_id, e, reason)
        except Exception:
            log.exception("task %s: escalation failed; reason was: %s", task_id, reason)

    def _cooldown(self, job: _Job, r: RunResult, now: float) -> None:
        until = r.reset_at if r.reset_at and r.reset_at > now else now + RATE_LIMIT_BACKOFF_S
        self.store.set_cooldown(job.rung.vendor, until,
                                f"rate limited on a {job.kind} run for task {job.task.id}")

    def _discard_worktree(self, task: Task) -> None:
        """A superseded attempt's checkout; its branch (and any commits) is kept."""
        if not task.worktree:
            return
        try:
            gitops.remove_worktree(self._repo(task).path, Path(task.worktree))
        except Exception as e:
            log.warning("task %s: could not remove worktree %s: %s", task.id, task.worktree, e)


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config(default_config_path())
    except ConfigError as e:
        print(f"machd: {e}", file=sys.stderr)
        return 2
    store = Store(cfg.db_path)
    try:
        return Daemon(cfg, store).run_forever()
    finally:
        store.close()
