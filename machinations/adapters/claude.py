"""claude -p adapter. See docs/adapters.md for what was confirmed."""
from __future__ import annotations

import json

from .base import (RunResult, RunSpec, detect_rate_limit, int_or_none,
                   parse_json_lenient)

WORK_TOOLS = ["Read", "Edit", "Write", "Glob", "Grep", "WebFetch", "WebSearch"]
# Work runs get the OS-level sandbox: Bash is auto-allowed because it is confined to the
# working directory, and a command that cannot run sandboxed is refused, not run outside it.
# "*" opens the network, which the design allows for installs and docs.
WORK_SETTINGS = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True,
                             "allowUnsandboxedCommands": False,
                             "network": {"allowedDomains": ["*"]}}}
# Defence in depth only: prefix rules are easy to sidestep (`git -C . push`, `env gh`). The
# daemon pushes; a worker has no reason to.
WORK_DENIED = ["Bash(git push*)", "Bash(gh *)"]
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
                  "--allowedTools", ",".join(WORK_TOOLS),
                  "--disallowedTools", ",".join(WORK_DENIED),
                  "--settings", json.dumps(WORK_SETTINGS)]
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
        limited, reset = detect_rate_limit(eff, stderr, final if is_error else "")
        return RunResult(exit_code, final, tokens, limited, reset, False)
