import json
import re
from pathlib import Path
from string import Template

from machinations.config import Config, RepoCfg
from machinations.model import Task

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
PRACTICES_PATH = TEMPLATES / "practices.md"
VERDICT_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes"]},
        "reasons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["verdict", "reasons"],
    "additionalProperties": False,  # codex rejects a strict schema without this
}
DIFF_CAP_CHARS = 100_000
HANDOFF_CAP_CHARS = 8_000
_FENCE = re.compile(r"```[a-zA-Z]*\s*\n?(.*?)```", re.DOTALL)


def truncate_tail(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return f"[... {len(text) - cap} chars cut ...]\n" + (text[-cap:] if cap > 0 else "")


def _render(name: str, **values: str) -> str:
    return Template((TEMPLATES / name).read_text()).safe_substitute(values)


def resolve_verify(task: Task, repo: RepoCfg) -> str | None:
    cmd = task.verify_cmd
    if cmd is None:
        return None
    if cmd.startswith("@"):
        return repo.verify[cmd[1:]]
    return cmd


def build_work_brief(task: Task, repo: RepoCfg, cfg: Config) -> str:
    verify = resolve_verify(task, repo) or "(none: this is a review-only task, nothing is run)"
    failure = ""
    if task.last_failure:
        failure = ("\n## Last failure\n\nYour previous attempt failed. Fix the cause. "
                   "Output (tail):\n\n```\n"
                   + truncate_tail(task.last_failure, cfg.failure_cap_chars) + "\n```\n\n")
    return _render(
        "work_brief.md",
        title=task.title,
        statement=task.statement,
        acceptance=task.acceptance or "(none given)",
        verify=verify,
        practices=PRACTICES_PATH.read_text().strip(),
        notes=repo.notes or "(none)",
        summary=task.summary or "(first attempt)",
        failure=failure if failure else "\n",
    )


def build_review_brief(task: Task, diff: str, verify_output: str, cfg: Config) -> str:
    if len(diff) > DIFF_CAP_CHARS:
        diff = diff[:DIFF_CAP_CHARS] + f"\n[... diff cut, {len(diff) - DIFF_CAP_CHARS} chars omitted ...]"
    return _render(
        "review_brief.md",
        statement=task.statement,
        acceptance=task.acceptance or "(none given)",
        verify_output=truncate_tail(verify_output, cfg.failure_cap_chars) or "(no output)",
        diff=diff or "(empty diff)",
    )


def build_compress_brief(summary: str, cap: int) -> str:
    return (
        "Compress the following working summary of a coding task to under "
        f"{cap} characters. Keep what was changed, what was verified and how, and what is "
        "unresolved. Drop repetition. Reply with only the compressed text, in the same "
        "`### Attempt N` structure, and do not modify any files.\n\n---\n\n" + summary
    )


def _as_verdict(obj, depth: int = 0) -> tuple[bool, list[str]] | None:
    if depth > 3:
        return None
    if isinstance(obj, str):
        try:
            return parse_verdict(obj, depth + 1)
        except ValueError:
            return None
    if not isinstance(obj, dict):
        return None
    if "verdict" in obj:
        v, reasons = obj["verdict"], obj.get("reasons", [])
        if v not in ("approve", "changes"):
            return None
        if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
            return None
        return v == "approve", list(reasons)
    for key in ("structured_output", "result"):
        if key in obj:
            found = _as_verdict(obj[key], depth + 1)
            if found:
                return found
    return None


def parse_verdict(text: str, _depth: int = 0) -> tuple[bool, list[str]]:
    text = text.strip()
    candidates = [text] + [m.group(1).strip() for m in _FENCE.finditer(text)]
    for c in candidates:
        try:
            found = _as_verdict(json.loads(c), _depth)
        except ValueError:
            continue
        if found:
            return found
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        found = _as_verdict(obj, _depth)
        if found:
            return found
    raise ValueError("no parseable verdict in reviewer output")


def read_handoff(worktree: Path) -> str:
    try:
        return (Path(worktree) / "HANDOFF.md").read_text(errors="replace")[:HANDOFF_CAP_CHARS]
    except OSError:
        return ""


def fold_summary(summary: str, handoff: str, attempt: int) -> str:
    body = handoff.strip() or "(no handoff written)"
    entry = f"### Attempt {attempt}\n{body}\n"
    return f"{summary.rstrip()}\n\n{entry}" if summary.strip() else entry
