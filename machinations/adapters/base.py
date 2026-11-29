"""Adapter interface, process runner and shared parsing helpers."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping, Protocol

KILL_GRACE_S = 5.0


@dataclass(frozen=True)
class RunSpec:
    vendor: str
    model: str
    effort: str
    prompt: str
    cwd: Path
    writable: list[Path]
    read_only: bool
    timeout_s: int
    schema: dict | None
    log_path: Path  # stdout -> log_path + '.out', stderr -> '.err'


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    final_message: str
    tokens: int | None
    rate_limited: bool
    reset_at: float | None
    timed_out: bool


class Adapter(Protocol):
    name: str

    def argv(self, spec: RunSpec, bin: str) -> list[str]: ...

    def parse(self, exit_code: int, stdout: str, stderr: str) -> RunResult: ...


def get_adapter(vendor: str) -> Adapter:
    from .agy import AgyAdapter
    from .claude import ClaudeAdapter
    from .codex import CodexAdapter

    adapters = {"claude": ClaudeAdapter, "codex": CodexAdapter, "agy": AgyAdapter}
    return adapters[vendor]()  # KeyError if unknown


def scrubbed_env(allow: list[str], base: Mapping[str, str] | None = None) -> dict[str, str]:
    src = os.environ if base is None else base
    return {k: src[k] for k in allow if k in src}


# Git and gh settings that leave a worker without the user's push credentials: no credential
# helper, no ssh, no prompts, no gh login. Public https fetches still work. This stops a push
# that merely tries; a worker that unsets these can still read the home directory, so branch
# protection on the remote is what makes "never pushes main" a guarantee.
GIT_LOCKDOWN = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "/usr/bin/false",
    "SSH_ASKPASS": "/usr/bin/false",
    "GIT_SSH_COMMAND": "/usr/bin/false",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "credential.helper",
    "GIT_CONFIG_VALUE_0": "",
    "GH_CONFIG_DIR": "/var/empty",
}


def worker_env(allow: list[str], base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for agent runs and verify commands: the allow-list plus GIT_LOCKDOWN."""
    return {**scrubbed_env(allow, base), **GIT_LOCKDOWN}


def kill(pid: int) -> None:
    """SIGTERM to the process group. Quiet if it is already gone."""
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def kill_group_if_leader(pid: int) -> bool:
    """SIGTERM to pid's process group, only when pid still leads it (every child we start
    does). A pid that is gone or was reused by a non-leader is left alone."""
    try:
        if os.getpgid(pid) != pid:
            return False
        os.killpg(pid, signal.SIGTERM)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _out_err_paths(spec: RunSpec) -> tuple[Path, Path]:
    return Path(str(spec.log_path) + ".out"), Path(str(spec.log_path) + ".err")


def run(spec: RunSpec, bin: str, env: dict[str, str],
        on_start: Callable[[int], None] | None = None) -> RunResult:
    adapter = get_adapter(spec.vendor)
    out_path, err_path = _out_err_paths(spec)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prepare = getattr(adapter, "prepare", None)
    if prepare:
        prepare(spec)
    argv = adapter.argv(spec, bin)
    use_stdin = getattr(adapter, "prompt_on_stdin", True)
    with open(out_path, "wb") as out, open(err_path, "wb") as err:
        try:
            proc = subprocess.Popen(
                argv, cwd=spec.cwd, env=env, stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
                stdout=out, stderr=err, start_new_session=True)
        except OSError as e:
            err.write(f"cannot start {argv[0]}: {e}\n".encode())
            return RunResult(127, "", None, False, None, False)
        if on_start:
            try:
                on_start(proc.pid)
            except Exception:
                pass
        if use_stdin:
            def feed() -> None:
                try:
                    proc.stdin.write(spec.prompt.encode())
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            threading.Thread(target=feed, daemon=True).start()
        timed_out = False
        try:
            proc.wait(timeout=spec.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                _killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        # Sweep anything the child left running in its group. The group id cannot be
        # reused while any member is alive, so this never hits an unrelated process.
        _killpg(proc.pid, signal.SIGKILL)
    stdout = out_path.read_text(errors="replace")
    stderr = err_path.read_text(errors="replace")
    result = adapter.parse(proc.returncode, stdout, stderr)
    if timed_out:
        result = replace(result, timed_out=True)
    return result


# ---- shared parsing helpers -------------------------------------------------

RATE_LIMIT_RE = re.compile(
    r"usage limit|rate[ _-]?limit|too many requests|quota (?:exceeded|exhausted|reached)|"
    r"exhausted your|resource[_ ]exhausted|hit your .{0,20}limit|"
    r"overloaded_error|credit balance is too low", re.I)
MAX_RESET_S = 86400  # a reported reset further out than this is treated as this

_REL_RE = re.compile(
    r"(?:in|after)\s+(?:(\d+)\s*(?:days?|d)\b[ ,and]*)?(?:(\d+)\s*(?:hours?|hrs?|h)\b[ ,and]*)?"
    r"(?:(\d+)\s*(?:minutes?|mins?|m)\b[ ,and]*)?(?:(\d+(?:\.\d+)?)\s*(?:seconds?|secs?|s)\b)?", re.I)
_ABS_RE = re.compile(
    r"(?:try again|resets?|retry)(?: at| on)?\s+([A-Z][a-z]{2,8}\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4},?\s+"
    r"\d{1,2}:\d{2}\s*[AP]M)", re.I)
_EPOCH_RE = re.compile(r"(?:resets?_?at|resetsAt|reset_at|limit reached\|)\"?\s*[:|=]?\s*\"?(\d{10})(?!\d)", re.I)


def find_reset_at(text: str, now: float | None = None) -> float | None:
    now = time.time() if now is None else now
    m = _EPOCH_RE.search(text)
    if m:
        return float(m.group(1))
    m = _ABS_RE.search(text)
    if m:
        s = re.sub(r"(\d)(st|nd|rd|th)", r"\1", m.group(1)).replace(",", "")
        s = re.sub(r"\s+", " ", s).strip()
        for fmt in ("%b %d %Y %I:%M %p", "%B %d %Y %I:%M %p", "%b %d %Y %I:%M%p", "%B %d %Y %I:%M%p"):
            try:
                return datetime.strptime(s, fmt).timestamp()
            except ValueError:
                continue
    for m in _REL_RE.finditer(text):
        d, h, mi, sec = m.groups()
        if any((d, h, mi, sec)):
            total = (int(d or 0) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60
                     + float(sec or 0))
            return now + total
    return None


def detect_rate_limit(exit_code: int, *texts: str) -> tuple[bool, float | None]:
    """Callers pass only the vendor's error channel (stderr, error events, error results),
    never the model's own words. Wording counts only with a non-zero effective exit, so a
    successful answer that merely mentions limits is safe."""
    joined = "\n".join(t for t in texts if t)
    if exit_code != 0 and RATE_LIMIT_RE.search(joined):
        now = time.time()
        reset = find_reset_at(joined, now)
        return True, None if reset is None else min(reset, now + MAX_RESET_S)
    return False, None


def parse_json_lenient(text: str):
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def int_or_none(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None
