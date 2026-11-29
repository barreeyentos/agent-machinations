import os
import signal
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# Real paths: on macOS /tmp and /var are symlinks into /private, and the sandbox matches
# the resolved path.
TEMP_AREAS = ("/private/tmp", "/private/var/folders")
DEVICES = ("/dev/null", "/dev/zero", "/dev/tty", "/dev/stdout", "/dev/stderr",
           "/dev/random", "/dev/urandom", "/dev/dtracehelper")


@dataclass(frozen=True)
class VerifyResult:
    passed: bool
    output: str
    timed_out: bool


def _tail(log_path: Path, cap: int) -> str:
    size = log_path.stat().st_size
    with open(log_path, "rb") as f:
        f.seek(max(0, size - cap * 4))
        text = f.read().decode("utf-8", errors="replace")
    if len(text) > cap or size > cap * 4:
        return "[... earlier output cut ...]\n" + text[-cap:]
    return text


def _quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sandbox_profile(cwd: Path, writable: Iterable[Path], tmpdir: str | None) -> str:
    """Everything is allowed except file writes outside the worktree, the writable caches,
    the temp areas and a few devices. Network and reads stay open, as for the worker."""
    paths = [cwd, *writable, *TEMP_AREAS, *([tmpdir] if tmpdir else [])]
    subpaths = sorted({os.path.realpath(p) for p in paths})
    allow = [f"(subpath {_quote(p)})" for p in subpaths]
    allow += [f"(literal {_quote(d)})" for d in DEVICES]
    allow.append('(subpath "/dev/fd")')
    return ("(version 1)\n(allow default)\n(deny file-write*)\n"
            "(allow file-write*\n  " + "\n  ".join(allow) + ")\n")


def run_verify(cmd: str, cwd: Path, env: dict[str, str], timeout_s: int,
               cap: int, log_path: Path, writable: Iterable[Path] = (),
               on_start: Callable[[int], None] | None = None) -> VerifyResult:
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not os.path.exists(SANDBOX_EXEC):
        return VerifyResult(False, f"verify not run: {SANDBOX_EXEC} not found, and the verify "
                                   "command never runs unsandboxed", False)
    profile = sandbox_profile(Path(cwd), writable, env.get("TMPDIR"))
    timed_out = False
    with open(log_path, "wb") as log:
        try:
            proc = subprocess.Popen(
                [SANDBOX_EXEC, "-p", profile, "/bin/sh", "-c", cmd], cwd=cwd, env=env,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)
        except OSError as e:
            return VerifyResult(False, f"could not start verify command: {e}", False)
        if on_start:
            try:
                on_start(proc.pid)
            except Exception:
                pass
        try:
            code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            code = proc.wait()
    output = _tail(log_path, cap)
    if timed_out:
        output += f"\n[verify timed out after {timeout_s}s and was killed]"
    return VerifyResult(passed=(code == 0 and not timed_out), output=output, timed_out=timed_out)
