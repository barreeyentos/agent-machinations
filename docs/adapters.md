# Vendor adapters: what was confirmed

Sources: `claude --help` (2.1.332), `codex exec --help` and `codex debug models --bundled`
(0.169.0), `agy --help` and `agy models` (1.5.18). No real agent prompt was run against any CLI.

## claude
- Headless: `-p`, `--output-format json` (single result object), prompt on stdin.
- Permissions: `--permission-mode acceptEdits` for work; `plan` for review. `--permission-prompts none`
  denies anything that would otherwise prompt. `--allowedTools` is a comma list: work gets
  Read/Edit/Write/Glob/Grep/WebFetch/WebSearch plus read-only-ish Bash patterns (git, ls, cat, grep,
  rg, head, tail, wc); review gets Read/Glob/Grep and `--disallowedTools Edit,Write,NotebookEdit,Bash`.
- Writable extras: `--add-dir <p>` (work only). Structured output: `--json-schema <json string>`.
- Model/effort: `--model` (alias or full name), `--effort low|medium|high|xhigh|max`.
- `--no-session-persistence` so no session is stored or resumable.
- Work argv: `claude -p --output-format json --no-session-persistence --permission-prompts none --model M --effort E --permission-mode acceptEdits --allowedTools ... [--add-dir P]... [--json-schema S]`
- Review argv: same head, then `--permission-mode plan --allowedTools Read,Glob,Grep --disallowedTools Edit,Write,NotebookEdit,Bash`.
- Model aliases from help: fable, opus, sonnet (`haiku` is used by the example config).

## codex
- Headless: `codex exec --json` (JSONL events), prompt on stdin via `-`, `--ephemeral` (no session files).
- Sandbox: `-s workspace-write` (work) or `-s read-only` (review); `-C <cwd>`; `--add-dir <p>` for extra
  writable dirs; network via `--config sandbox_workspace_write.network_access=true` (work only).
- Model/effort: `-m <model>`, `--config model_reasoning_effort="<effort>"`; `--config approval_policy="never"`.
- Structured output: `--output-schema <file>`; the adapter writes `<log_path>.schema.json` in `run()`.
- Work argv: `codex exec --json --ephemeral -m M --config model_reasoning_effort="E" --config approval_policy="never" -C CWD -s workspace-write --config sandbox_workspace_write.network_access=true [--add-dir P]... [--output-schema F] -`
- Review argv: same head, `-s read-only`, no `--add-dir`, no network override.
- Models (bundled catalog, all with low..xhigh+ effort): gpt-6-luna (fast, affordable), gpt-6.1-sol
  (workhorse), gpt-6-astra (frontier). Event shapes parsed: `item.completed` with
  `item.type == "agent_message"`, `turn.completed.usage`.

## agy
- Headless: `-p <prompt>` (prompt is the last argv element), `--output-format json`, `--print-timeout <n>s`.
- Sandbox: `--sandbox` always. `--mode accept-edits` for work (plan used `auto` as a starting point;
  `accept-edits` was chosen as the more restrictive), `--mode plan` for review. `--add-dir` (work only).
- Model/effort: `--model <id>`. Ids from `agy models` already include an effort suffix
  (gemini-3.8-flash-low|medium|high, gemini-4-hydrogen-low|medium|high|xhigh); then `--effort` is omitted.
  Otherwise (e.g. `claude-sonnet-4-6`) `--effort` is passed.
- Structured output: `--json-schema <string or file>`.
- Work argv: `agy --output-format json --sandbox --print-timeout Ns --model M [--effort E] --mode accept-edits [--add-dir P]... [--json-schema S] -p PROMPT`
- Review argv: same, `--mode plan`, no `--add-dir`.
- Models listed: gemini-4-hydrogen-{low,medium,high,xhigh}, gemini-3.8-flash-{low,medium,high},
  claude-sonnet-4-6, claude-opus-4-6-thinking, gpt-oss-120b-medium.

## Environment and process handling
Children get `scrubbed_env` only. `run` starts a new session (process group), feeds stdin from a
thread, redirects stdout/stderr to `<log_path>.out/.err`, kills the group on timeout (SIGTERM, then
SIGKILL after 5 s), and returns exit 127 for a missing binary. `RunResult.exit_code` is the raw child
code (negative when killed by signal).

## Unconfirmed (needs a real run)
- Exact JSON field names of `claude -p --output-format json` (`result`, `is_error`, `usage`,
  `structured_output`) are the documented shape, not observed here.
- `agy --output-format json` output shape is unknown; the parser tries `result`/`response`/`text`/
  `output`/`final_message` and falls back to raw stdout. Token usage keys are guesses.
- Whether `agy -p` takes the prompt as its value or as a positional after a boolean flag (both work with
  `-p PROMPT` placement), and whether a prompt beginning with `-` is mis-parsed.
- Whether `agy --mode accept-edits --sandbox` completes shell steps unattended in print mode, or stalls
  on approvals until `--print-timeout`. Whether `--sandbox` restricts writes to cwd + `--add-dir`.
- Whether claude `acceptEdits` plus the Bash allowlist confines writes to cwd + `--add-dir` (file tools
  do; Bash is limited to the allowlist patterns, whose prefix matching is not audited here). No claude
  OS-level sandbox is enabled.
- Whether `--permission-prompts none` exists as described in all builds, and `haiku` as a claude alias.
- `--config approval_policy="never"` as a valid key for `codex exec` in 0.169.0.
- Rate-limit wording for all three vendors. Patterns used: "usage limit", "rate limit", "429",
  "quota exceeded", "resource exhausted", "limit reached", "hit your ... limit", "too many requests";
  counted only when the exit code (or an error flag in the JSON/JSONL) shows failure. Reset times are read
  from a 10-digit epoch (`Claude AI usage limit reached|<epoch>`, `resets_at`), from `try again at
  <Mon D, YYYY H:MM AM>`, or from `in/after N hours/minutes/seconds`. Time zone of the absolute form
  is assumed local.
