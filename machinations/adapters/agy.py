"""agy adapter. See docs/adapters.md for what was confirmed and what was not."""
from __future__ import annotations

import json

from .base import (RunResult, RunSpec, detect_rate_limit, int_or_none,
                   parse_json_lenient)

LEVEL_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")
# Headless agy auto-denies every shell command unless an allow-rule exists. Work runs allow
# commands; --sandbox is what confines them to the working directory.
WORK_SETTINGS = {"permissions": {"allow": ["command(*)"]}}


class AgyAdapter:
    name = "agy"
    prompt_on_stdin = False  # -p takes the prompt; passed as one argv element, last

    def argv(self, spec: RunSpec, bin: str) -> list[str]:
        a = [bin, "--output-format", "json", "--sandbox",
             "--print-timeout", f"{spec.timeout_s}s", "--model", spec.model]
        if not spec.model.endswith(LEVEL_SUFFIXES):
            a += ["--effort", spec.effort]  # model ids like gemini-3.8-flash-high already carry it
        if spec.read_only:
            a += ["--mode", "plan"]
        else:
            a += ["--mode", "accept-edits", "--settings", json.dumps(WORK_SETTINGS)]
            for p in spec.writable:
                a += ["--add-dir", str(p)]
        if spec.schema is not None:
            a += ["--json-schema", json.dumps(spec.schema)]
        a += ["-p", spec.prompt]
        return a

    def parse(self, exit_code: int, stdout: str, stderr: str) -> RunResult:
        data = parse_json_lenient(stdout)
        final, tokens, is_error, error = "", None, False, ""
        if isinstance(data, dict):
            is_error = bool(data.get("is_error") or data.get("error"))
            err = data.get("error")
            if isinstance(err, dict):
                err = err.get("message") or json.dumps(err)
            error = err if isinstance(err, str) else ""
            for k in ("result", "response", "text", "output", "final_message"):
                if isinstance(data.get(k), str):
                    final = data[k]
                    break
            else:
                if data.get("structured_output") is not None:
                    final = json.dumps(data["structured_output"])
            usage = data.get("usage") or data.get("usageMetadata") or {}
            if isinstance(usage, dict):
                tokens = int_or_none(usage.get("total_tokens") or usage.get("totalTokenCount"))
                if tokens is None:
                    parts = [int_or_none(usage.get(k)) for k in ("input_tokens", "output_tokens")]
                    if any(p is not None for p in parts):
                        tokens = sum(p or 0 for p in parts)
        else:
            final = stdout.strip()
        eff = exit_code if exit_code != 0 else (1 if is_error else 0)
        limited, reset = detect_rate_limit(eff, stderr, error)
        return RunResult(exit_code, final, tokens, limited, reset, False)
