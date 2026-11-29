"""claude -p adapter. See docs/adapters.md for what was confirmed."""
from __future__ import annotations

import json

from .base import (RunResult, RunSpec, detect_rate_limit, int_or_none,
                   parse_json_lenient)

WORK_TOOLS = ["Read", "Edit", "Write", "Glob", "Grep", "WebFetch", "WebSearch",
              "Bash(git *)", "Bash(ls *)", "Bash(cat *)", "Bash(grep *)", "Bash(rg *)",
              "Bash(head *)", "Bash(tail *)", "Bash(wc *)", "Bash(pwd)"]
REVIEW_TOOLS = ["Read", "Glob", "Grep"]
REVIEW_DENIED = ["Edit", "Write", "NotebookEdit", "Bash"]


class ClaudeAdapter:
    name = "claude"
    prompt_on_stdin = True

    def argv(self, spec: RunSpec, bin: str) -> list[str]:
        a = [bin, "-p", "--output-format", "json", "--no-session-persistence",
             "--permission-prompts", "none",
             "--model", spec.model, "--effort", spec.effort]
        if spec.read_only:
            a += ["--permission-mode", "plan",
                  "--allowedTools", ",".join(REVIEW_TOOLS),
                  "--disallowedTools", ",".join(REVIEW_DENIED)]
        else:
            a += ["--permission-mode", "acceptEdits",
                  "--allowedTools", ",".join(WORK_TOOLS)]
            for p in spec.writable:
                a += ["--add-dir", str(p)]
        if spec.schema is not None:
            a += ["--json-schema", json.dumps(spec.schema)]
        return a

    def parse(self, exit_code: int, stdout: str, stderr: str) -> RunResult:
        data = parse_json_lenient(stdout)
        final, tokens, is_error = "", None, False
        if isinstance(data, dict):
            is_error = bool(data.get("is_error"))
            structured = data.get("structured_output")
            if structured is not None:
                final = structured if isinstance(structured, str) else json.dumps(structured)
            else:
                final = str(data.get("result") or "")
            usage = data.get("usage")
            if isinstance(usage, dict):
                parts = [int_or_none(usage.get(k)) for k in ("input_tokens", "output_tokens")]
                if any(p is not None for p in parts):
                    tokens = sum(p or 0 for p in parts)
        else:
            final = stdout.strip()
        eff = exit_code if exit_code != 0 else (1 if is_error else 0)
        limited, reset = detect_rate_limit(eff, final, stdout, stderr)
        return RunResult(exit_code, final, tokens, limited, reset, False)
