"""codex exec adapter. See docs/adapters.md for what was confirmed."""
from __future__ import annotations

import json
from pathlib import Path

from .base import (RunResult, RunSpec, detect_rate_limit, int_or_none)


class CodexAdapter:
    name = "codex"
    prompt_on_stdin = True

    @staticmethod
    def schema_path(spec: RunSpec) -> Path:
        return Path(str(spec.log_path) + ".schema.json")

    def prepare(self, spec: RunSpec) -> None:
        if spec.schema is not None:
            p = self.schema_path(spec)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(spec.schema))

    def argv(self, spec: RunSpec, bin: str) -> list[str]:
        a = [bin, "exec", "--json", "--ephemeral",
             "-m", spec.model,
             "--config", f'model_reasoning_effort="{spec.effort}"',
             "--config", 'approval_policy="never"',
             "-C", str(spec.cwd)]
        if spec.read_only:
            a += ["-s", "read-only"]
        else:
            a += ["-s", "workspace-write",
                  "--config", "sandbox_workspace_write.network_access=true"]
            for p in spec.writable:
                a += ["--add-dir", str(p)]
        if spec.schema is not None:
            a += ["--output-schema", str(self.schema_path(spec))]
        a.append("-")  # prompt from stdin
        return a

    def parse(self, exit_code: int, stdout: str, stderr: str) -> RunResult:
        final, tokens, failed, errors = "", None, False, []
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            t = ev.get("type")
            if t == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    final = item["text"]
            elif t == "turn.completed":
                u = ev.get("usage") or {}
                parts = [int_or_none(u.get(k)) for k in ("input_tokens", "output_tokens")]
                if any(p is not None for p in parts):
                    tokens = (tokens or 0) + sum(p or 0 for p in parts)
            elif t in ("turn.failed", "error"):
                failed = True
                err = ev.get("error")
                msg = ev.get("message") or (err.get("message") if isinstance(err, dict) else err)
                if isinstance(msg, str):
                    errors.append(msg)
        eff = exit_code if exit_code != 0 else (1 if failed else 0)
        limited, reset = detect_rate_limit(eff, stderr, *errors)
        return RunResult(exit_code, final, tokens, limited, reset, False)
