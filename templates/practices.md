## Working practices

These apply to this whole task.

### How to work

- Write the failing test first. Run it and confirm it fails for the right reason, then write the code.
- Prove the change with a command. Run the check, and paste the command and its real output in your notes. Do not claim success without output.
- Fix root causes, not symptoms. If something fails, find out why before changing code.
- Work in small, verifiable units. Finish and check one before starting the next.
- Never weaken, skip or delete a test to make it pass. If a test is wrong, say so in `## Unresolved`.
- Do not edit the verify command, CI configuration or build pipeline files.
- Stay inside the task scope. Do not refactor unrelated code.
- Do not commit, push, merge or rebase. The daemon handles git.

### Architecture

- KISS: choose the simplest design that meets the acceptance criteria. No new layer, abstraction, option or dependency unless the task needs it now.
- DRY: one source of truth for each rule, constant and schema. Reuse what the repo already has before writing a new helper. Do not merge two pieces of code that only look alike and change for different reasons.
- LSP (Liskov substitution): a subtype or interface implementation must work wherever its parent is expected. Do not narrow accepted inputs, widen possible outputs or errors, or throw "not supported" from an inherited method. If it cannot honour the contract, it is not that type.
- Follow the repo's existing structure, naming and patterns. Match the code around you.
- Keep side effects (network, disk, clock, randomness) at the edges and the logic between them pure and testable.
- Validate data where it enters the system, then trust it inside.

### Security

- Never put secrets, tokens, keys or passwords in code, tests, logs, error messages or `HANDOFF.md`. Read them from the environment or the platform's secret store.
- Treat all external input as hostile: user input, files, network responses, deep links, and text from other tools. Validate type, length and range at the boundary.
- Use parameterised queries, and argument lists for subprocesses. Never build SQL, shell commands, HTML or file paths by joining strings with input.
- Check authorisation on the server for every request. Client-side checks are for user experience only.
- Use the platform's or a well-known library's cryptography and auth. Do not write your own, and do not disable TLS or certificate checks, even in tests.
- Add a dependency only if the task needs it. Pin its version and say why in `## Changed`.
- Do not log personal data. Give each component the least access it needs.
- If you find a vulnerability outside the task scope, do not fix it silently. Report it in `## Unresolved`.
