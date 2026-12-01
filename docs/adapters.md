# Vendor adapters: what was confirmed

Sources: `claude --help` (2.1.332), `codex exec --help` and `codex debug models --bundled`
(0.169.0), `agy --help` and `agy models` (1.5.18), and a real smoke run: one trivial task per
vendor against a scratch repo, driven by `Daemon.tick()`. Each of the three vendors completed a
work run and a review run with the flags below, and each task ended at `awaiting_human` on a
branch whose verify command passed.

## claude
- Headless: `-p`, `--output-format json` (single result object), prompt on stdin.
  `--no-session-persistence` means no session is stored or resumable.
- Work runs: `--permission-mode acceptEdits`, `--allowedTools Read,Edit,Write,Glob,Grep,WebFetch,WebSearch`,
  `--disallowedTools Bash(git push*),Bash(gh *)`, and `--settings` turning on Claude's OS sandbox:
  `{"sandbox": {"enabled": true, "autoAllowBashIfSandboxed": true, "allowUnsandboxedCommands": false, "network": {"allowedDomains": ["*"]}}}`.
  Confirmed by the smoke run: Bash commands run, a write outside the working directory is
  blocked, and the network is reachable with `allowedDomains ["*"]`. Claude refuses a command that
  cannot run sandboxed; it does not run it outside the sandbox. The `--disallowedTools` entries are
  defence in depth only. Prefix rules are easy to sidestep, for example with `git -C . push` or
  `env gh ...`.
- Review runs: `--permission-mode plan --allowedTools Read,Glob,Grep --disallowedTools Edit,Write,NotebookEdit,Bash`, no `--settings`.
- `--permission-prompts none` denies anything that would otherwise prompt.
- Writable extras: `--add-dir <p>` (work only). Structured output: `--json-schema <json string>`.
- Model/effort: `--model` (alias or full name), `--effort low|medium|high|xhigh|max`.
- Output: `result`, `is_error`, `usage.input_tokens`/`usage.output_tokens`, and `structured_output`
  when a schema was given.
- Work argv: `claude -p --output-format json --no-session-persistence --permission-prompts none --model M --effort E --permission-mode acceptEdits --allowedTools ... --disallowedTools ... --settings JSON [--add-dir P]... [--json-schema S]`

## codex
- Headless: `codex exec --json` (JSONL events), prompt on stdin via `-`, `--ephemeral` (no session files).
- Sandbox: `-s workspace-write` (work) or `-s read-only` (review); `-C <cwd>`; `--add-dir <p>` for extra
  writable dirs; network via `--config sandbox_workspace_write.network_access=true` (work only).
- Model/effort: `-m <model>`, `--config model_reasoning_effort="<effort>"`; `--config approval_policy="never"`.
- Structured output: `--output-schema <file>`; the adapter writes `<log_path>.schema.json` in `run()`.
  Codex rejects a strict output schema unless every object in it has `"additionalProperties": false`;
  the verdict schema has it.
- Work argv: `codex exec --json --ephemeral -m M --config model_reasoning_effort="E" --config approval_policy="never" -C CWD -s workspace-write --config sandbox_workspace_write.network_access=true [--add-dir P]... [--output-schema F] -`
- Review argv: same head, `-s read-only`, no `--add-dir`, no network override.
- Work and review runs both completed with these flags.
- Events parsed: `item.completed` with `item.type == "agent_message"`, `turn.completed.usage`, and
  the messages of `turn.failed` and `error` events.
- Models in the bundled catalog, all with low..xhigh+ effort: gpt-6-luna (fast, affordable), gpt-6.1-sol
  (workhorse), gpt-6-astra (frontier).

## agy
- Headless: `-p <prompt>` (prompt is the last argv element), `--output-format json`, `--print-timeout <n>s`.
- Work runs: `--sandbox --mode accept-edits --settings '{"permissions":{"allow":["command(*)"]}}'`.
  Confirmed by the smoke run: commands run and a write outside the working directory is blocked.
  Without the allow-rule, headless agy auto-denies every shell command and the run produces no
  output. `--sandbox` confines the allowed commands.
- Review runs: `--sandbox --mode plan`, no `--settings`, no `--add-dir`.
- Output: `{"conversation_id", "status", "response", "usage": {"total_tokens", ...}, "denied_actions": [...]}`.
  The adapter reads `response` as the final message and `usage.total_tokens` as the token count.
- Model/effort: `--model <id>`. Ids from `agy models` already include an effort suffix
  (gemini-3.8-flash-low|medium|high, gemini-4-hydrogen-low|medium|high|xhigh), and for those the
  adapter omits `--effort`. For other ids, such as `claude-sonnet-4-6`, it passes `--effort`.
- Structured output: `--json-schema <string or file>`.
- Work argv: `agy --output-format json --sandbox --print-timeout Ns --model M [--effort E] --mode accept-edits --settings JSON [--add-dir P]... [--json-schema S] -p PROMPT`
- Models listed: gemini-4-hydrogen-{low,medium,high,xhigh}, gemini-3.8-flash-{low,medium,high},
  claude-sonnet-4-6, claude-opus-4-6-thinking, gpt-oss-120b-medium.

## Rate limits
A run counts as rate limited only when both hold:
- the effective exit is non-zero (the exit code, or `is_error` / a failed event / an `error` field
  when the exit code is 0), and
- the vendor's error channel matches: stderr for every vendor; for codex, the messages of
  `turn.failed` and `error` events; for claude, `result` when `is_error` is true; for agy, the
  `error` field. The model's own words (a final message about adding rate limiting, a tool's
  output showing an HTTP 429) never count.

Patterns: "usage limit", "rate limit", "too many requests", "quota exceeded/exhausted/reached",
"exhausted your", "resource exhausted", "hit your ... limit", "overloaded_error", "credit balance
is too low". A bare `429` and a generic "limit reached" do not count. Reset times are read from a
10-digit epoch (`... usage limit reached|<epoch>`, `resets_at`), from `try again at
<Mon D, YYYY H:MM AM>` read as local time, or from `in/after N days/hours/minutes/seconds`. They
are capped at 24 hours from now. With no reset time the vendor cools down for 15 minutes. A later
cooldown that ends earlier never shortens an existing one.

The daemon treats a timed-out run as a failed attempt even if its output looks rate limited, and
escalates a task whose last 5 work runs in a row were rate limited (`rate limited 5 times in a row`).

## Verify command
The verify command is not an adapter, but it runs under the same kind of sandbox limits. The
daemon runs it as `/usr/bin/sandbox-exec -p PROFILE /bin/sh -c CMD`. The profile allows everything, denies
`file-write*`, then allows writes under the worktree, the repo's `writable_caches`, `$TMPDIR`,
`/private/tmp`, `/private/var/folders` and a few devices (`/dev/null`, `/dev/fd/*`, ...). Paths are
resolved first, since `/tmp` and `/var` are symlinks into `/private`. Network is allowed. If
`/usr/bin/sandbox-exec` is missing the verify fails rather than running unsandboxed.

## Environment and process handling
Children get `scrubbed_env` only. `run` starts a new session (process group), feeds stdin from a
thread and redirects stdout/stderr to `<log_path>.out/.err`. On timeout it sends the group SIGTERM,
then SIGKILL after 5 s. After the child exits, it sweeps the group with SIGKILL so nothing the
child left running survives. It returns exit 127 for a missing binary. `RunResult.exit_code` is
the raw child code, negative when a signal killed the child. On start, the daemon kills the process group of any run left open
by a previous daemon, when that pid still leads its group.

The daemon's own git commands run with `-c core.hooksPath=/dev/null -c core.fsmonitor=false`, and
commit and push pass `--no-verify`, so no hook a worker could plant runs outside a sandbox. Git and
gh calls time out after 120 s, or 300 s for fetch and push.

## Unconfirmed
- Each vendor's real rate-limit wording. None was hit during the smoke run; the patterns above
  come from documentation and common phrasing.
- Whether claude's `--add-dir` paths are writable inside its sandbox. Claude's sandbox may confine
  Bash to the working directory only, in which case a worker cannot write the repo's
  `writable_caches` from Bash.

## Known limits
- Workers have network access and can read the user's home directory. A worker could therefore,
  in principle, push using the user's own git credentials (for example an SSH key or a credential
  helper it can read). The daemon never pushes a default branch, but only branch protection on the
  remote makes that a guarantee. Enable branch protection on the default branch of every repo you
  register.
- The verify command runs on the worktree as the worker left it, not on a clean checkout of the
  commit the daemon made. Untracked or ignored files the worker wrote can affect the result.
- The reviewer check compares vendors, not model families. agy can serve Claude models (for
  example `claude-sonnet-4-6`), so a Claude-authored attempt can be reviewed by agy running a Claude
  model. Keep Claude models out of agy's review rungs if that matters to you.
