import json
import re
from pathlib import Path
from string import Template

from machinations.config import Config, RepoCfg
from machinations.model import Task

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = REPO_ROOT / "templates"
PRACTICES_PATH = TEMPLATES / "practices.md"
# The one copy of the writing rules: the vendored pstack skill, read as is.
WRITING_RULES_PATH = REPO_ROOT / "skills" / "unslop" / "SKILL.md"
# The one copy of the code cleanup rules: the vendored cursor-team-kit skill, read as is.
CODE_CLEANUP_PATH = REPO_ROOT / "skills" / "deslop" / "SKILL.md"
_CODE_CLEANUP_INTRO = (
    "## Code cleanup\n\n"
    "Before you write HANDOFF.md, check the code you added or changed in this task against the "
    "rules below and fix what they describe. Leave code you did not touch alone. Run the verify "
    "command again afterwards.\n\n")
VERDICT_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes"]},
        "reasons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["verdict", "reasons"],
    "additionalProperties": False,  # codex rejects a strict schema without this
}
POLISH_SCHEMA: dict = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
    "required": ["title", "body"],
    "additionalProperties": False,
}
POLISH_TITLE_MAX = 100
DIFF_CAP_CHARS = 100_000
HANDOFF_CAP_CHARS = 8_000
# The standard per-repo documents, in brief order, each with when to read it. Briefs point
# to the ones a worktree has; their contents are never copied in.
REPO_DOCS: tuple[tuple[str, str], ...] = (
    ("AGENTS.md", "repo instructions: build and test commands, conventions, what not to "
                  "touch. Read it before you start."),
    ("CLAUDE.md", "makes Claude Code load AGENTS.md. Nothing more to read in it."),
    ("ARCHITECTURE.md", "components, boundaries, data flow, invariants, security notes. Read "
                        "it before changing structure or crossing a component boundary."),
    ("REQUIREMENTS.md", "end-to-end requirements (R1, R2, ...) and the check that proves "
                        "each. Read it before changing behaviour; every requirement must hold."),
    ("VERIFY.md", "how to prove a change works beyond unit tests. Read it before you write "
                  "`## Verified`."),
    ("DECISIONS.md", "past decisions and why. Read it before reversing an earlier choice."),
    ("PITFALLS.md", "recurring mistakes in this repo. Read it before you start."),
)
_WORK_READ_ONLY = (" Read-only for this task: do not change it; report needed changes under "
                   "`## Unresolved`.")
_REVIEW_READ_ONLY = " Read-only for this task: the worker may not change it."
_REVIEW_CHECKED = ("REQUIREMENTS.md", "ARCHITECTURE.md")
_FENCE = re.compile(r"```[a-zA-Z]*\s*\n?(.*?)```", re.DOTALL)
_URL = re.compile(r"https?://[^\s<>()\[\]{}\"'`]+")
_CODE_SPAN = re.compile(r"`[^`\n]+`")
_WRITING_INTRO = (
    "## Writing rules\n\n"
    "Before you write HANDOFF.md, apply these rules to the prose you added or changed in this "
    "task: documentation, comments, docstrings and user-facing text. Leave prose you did not "
    "touch alone. Do not change code behaviour, identifiers, or text inside code blocks to "
    "satisfy a rule.\n\n")


def truncate_tail(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return f"[... {len(text) - cap} chars cut ...]\n" + (text[-cap:] if cap > 0 else "")


def _render(name: str, **values: str) -> str:
    return Template((TEMPLATES / name).read_text()).safe_substitute(values)


def _skill_body(path: Path) -> str:
    text = path.read_text()
    if text.startswith("---\n"):
        end = text.find("\n---\n", 3)
        if end != -1:
            text = text[end + len("\n---\n"):]
    return text.strip()


def writing_rules() -> str:
    """The body of skills/unslop/SKILL.md, frontmatter removed."""
    return _skill_body(WRITING_RULES_PATH)


def code_cleanup_rules() -> str:
    """The body of skills/deslop/SKILL.md, frontmatter removed."""
    return _skill_body(CODE_CLEANUP_PATH)


def resolve_verify(task: Task, repo: RepoCfg) -> str | None:
    cmd = task.verify_cmd
    if cmd is None:
        return None
    if cmd.startswith("@"):
        return repo.verify[cmd[1:]]
    return cmd


def _repo_docs(worktree: Path | None, cfg: Config, cls: str, read_only: str,
               review: bool = False) -> str:
    if worktree is None:
        return ""
    present = [(n, w) for n, w in REPO_DOCS if (Path(worktree) / n).is_file()]
    if not present:
        return ""
    protected = set(cfg.protected(cls, [n for n, _ in present]))
    lines = [f"- `{n}`: {w}" + (read_only if n in protected else "") for n, w in present]
    checked = [n for n in _REVIEW_CHECKED if n in dict(present)]
    if review and checked:
        lines += ["", f"Check the diff against {' and '.join(checked)}, and request changes if "
                      "it breaks a stated requirement or invariant."]
    return ("## Repo documents\n\nThese files are at the worktree root. Open them when the line "
            "says; they are not copied here.\n\n" + "\n".join(lines) + "\n\n")


def _spec_line(task: Task, worktree: Path | None) -> str:
    if not task.spec:
        return ""
    if worktree is not None and not (Path(worktree) / task.spec).is_file():
        return (f"Spec: {task.spec} (not found in the worktree; work from the statement and "
                "acceptance criteria above, and say so under `## Unresolved`).\n\n")
    return (f"Spec: {task.spec} \u2014 read the parts covering the requirement IDs named in "
            "the acceptance criteria.\n\n")


def build_work_brief(task: Task, repo: RepoCfg, cfg: Config, *,
                     worktree: Path | None = None) -> str:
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
        spec=_spec_line(task, worktree),
        verify=verify,
        practices=PRACTICES_PATH.read_text().strip(),
        notes=repo.notes or "(none)",
        repo_docs=_repo_docs(worktree, cfg, task.cls, _WORK_READ_ONLY),
        summary=task.summary or "(first attempt)",
        failure=failure if failure else "\n",
        code_cleanup=(_CODE_CLEANUP_INTRO + code_cleanup_rules() + "\n\n"
                      if cfg.deslop_code else ""),
        writing=_WRITING_INTRO + writing_rules() + "\n\n" if cfg.unslop_prose else "",
    )


def build_review_brief(task: Task, diff: str, verify_output: str, cfg: Config, *,
                       worktree: Path | None = None) -> str:
    if len(diff) > DIFF_CAP_CHARS:
        diff = diff[:DIFF_CAP_CHARS] + f"\n[... diff cut, {len(diff) - DIFF_CAP_CHARS} chars omitted ...]"
    return _render(
        "review_brief.md",
        statement=task.statement,
        acceptance=task.acceptance or "(none given)",
        repo_docs=_repo_docs(worktree, cfg, task.cls, _REVIEW_READ_ONLY, review=True),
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


def build_polish_brief(title: str, body: str) -> str:
    return (
        "# Pull request text\n\n"
        "Edit the draft title and description of a pull request below so they follow the "
        "writing rules. Do not modify any files.\n\n"
        "- Edit only to satisfy the rules.\n"
        "- Keep every fact, number, file name, command, link, heading structure and the "
        "meaning.\n"
        "- Do not add content.\n"
        "- Keep text inside code spans and code blocks unchanged.\n"
        "- Keep the title under 72 characters.\n"
        '- Return only the JSON object `{"title": "...", "body": "..."}`, no other text.\n\n'
        "## Writing rules\n\n" + writing_rules() + "\n\n"
        "## Draft\n\n"
        "Title: " + title + "\n\n"
        "Description, everything between the BEGIN and END lines:\n\n"
        "BEGIN DESCRIPTION\n" + body.rstrip("\n") + "\nEND DESCRIPTION\n"
    )


def _verdict(obj: dict) -> tuple[bool, list[str]] | None:
    v, reasons = obj["verdict"], obj.get("reasons", [])
    if v not in ("approve", "changes"):
        return None
    if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
        return None
    return v == "approve", list(reasons)


def _polish(obj: dict) -> tuple[str, str] | None:
    title, body = obj.get("title"), obj.get("body")
    if isinstance(title, str) and isinstance(body, str):
        return title, body
    return None


def _as_answer(obj, key: str, convert, depth: int = 0):
    """An object holding `key` converted, looking inside the vendors' envelopes."""
    if depth > 3:
        return None
    if isinstance(obj, str):
        return _find_answer(obj, key, convert, depth + 1)
    if not isinstance(obj, dict):
        return None
    if key in obj:
        return convert(obj)
    for k in ("structured_output", "result"):
        if k in obj:
            found = _as_answer(obj[k], key, convert, depth + 1)
            if found:
                return found
    return None


def _find_answer(text: str, key: str, convert, depth: int = 0):
    text = text.strip()
    candidates = [text] + [m.group(1).strip() for m in _FENCE.finditer(text)]
    for c in candidates:
        try:
            found = _as_answer(json.loads(c), key, convert, depth)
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
        found = _as_answer(obj, key, convert, depth)
        if found:
            return found
    return None


def parse_verdict(text: str) -> tuple[bool, list[str]]:
    found = _find_answer(text, "verdict", _verdict)
    if not found:
        raise ValueError("no parseable verdict in reviewer output")
    return found


def parse_polish(text: str) -> tuple[str, str]:
    found = _find_answer(text, "title", _polish)
    if not found:
        raise ValueError("no parseable title and body in polish output")
    return found


def _urls(text: str) -> set[str]:
    return {u.rstrip(".,;:!?") for u in _URL.findall(text)}


def polish_problem(draft_body: str, title: str, body: str) -> str | None:
    """Why an edited PR title and body cannot replace the draft, or None if they can."""
    if not title.strip():
        return "empty title"
    if "\n" in title.strip() or "\r" in title.strip():
        return "title is more than one line"
    if len(title.strip()) > POLISH_TITLE_MAX:
        return f"title is over {POLISH_TITLE_MAX} characters"
    if not body.strip():
        return "empty body"
    if not 0.5 * len(draft_body) <= len(body) <= 1.5 * len(draft_body):
        return f"body length {len(body)} is outside 50-150% of the draft's {len(draft_body)}"
    lost = sorted(_urls(draft_body) - _urls(body))
    if lost:
        return f"link dropped: {lost[0]}"
    lost = sorted(s for s in set(_CODE_SPAN.findall(draft_body)) if s not in body)
    if lost:
        return f"code span dropped: {lost[0]}"
    return None


def read_handoff(worktree: Path) -> str:
    try:
        return (Path(worktree) / "HANDOFF.md").read_text(errors="replace")[:HANDOFF_CAP_CHARS]
    except OSError:
        return ""


def fold_summary(summary: str, handoff: str, attempt: int) -> str:
    body = handoff.strip() or "(no handoff written)"
    entry = f"### Attempt {attempt}\n{body}\n"
    return f"{summary.rstrip()}\n\n{entry}" if summary.strip() else entry
