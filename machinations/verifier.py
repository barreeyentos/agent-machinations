import os
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path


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


def run_verify(cmd: str, cwd: Path, env: dict[str, str], timeout_s: int,
               cap: int, log_path: Path) -> VerifyResult:
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    timed_out = False
    with open(log_path, "wb") as log:
        try:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", cmd], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            return VerifyResult(False, f"could not start verify command: {e}", False)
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
