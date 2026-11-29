#!/usr/bin/env python3
"""Fake vendor CLI. Behaviour comes from $FAKE_AGENT_SCRIPT: a JSON list consumed one entry
per invocation: {"exit": int, "stdout": str, "stderr": str, "write": {relpath: content},
"sleep": float, "spawn": [argv], "spawn_pidfile": path, "run": [[argv], ...]}. "run" runs each
argv to completion in the working directory, after the writes. "spawn" starts a background child
in the fake's own process group and writes its pid to "spawn_pidfile". The position persists in a sibling file '<script>.pos'. Every invocation's
argv and stdin are appended to '<script>.calls' as one JSON line."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    script = os.environ.get("FAKE_AGENT_SCRIPT")
    if not script:
        print("FAKE_AGENT_SCRIPT not set", file=sys.stderr)
        return 2
    script_path = Path(script)
    pos_path = Path(str(script_path) + ".pos")
    entries = json.loads(script_path.read_text())
    pos = int(pos_path.read_text()) if pos_path.exists() else 0
    pos_path.write_text(str(pos + 1))
    stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
    with open(str(script_path) + ".calls", "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin_text, "cwd": os.getcwd()}) + "\n")
    entry = entries[min(pos, len(entries) - 1)] if entries else {}
    for rel, content in entry.get("write", {}).items():
        target = Path(os.getcwd()) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    for argv in entry.get("run", []):
        subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    if entry.get("spawn"):
        child = subprocess.Popen(entry["spawn"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        Path(entry["spawn_pidfile"]).write_text(str(child.pid))
    if entry.get("sleep"):
        time.sleep(entry["sleep"])
    sys.stdout.write(entry.get("stdout", ""))
    sys.stdout.flush()
    sys.stderr.write(entry.get("stderr", ""))
    sys.stderr.flush()
    return int(entry.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
