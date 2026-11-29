## Working practices

These apply to this whole task.

- Write the failing test first. Run it and confirm it fails for the right reason, then write the code.
- Prove the change with a command. Run the check, and paste the command and its real output in your notes. Do not claim success without output.
- Fix root causes, not symptoms. If something fails, find out why before changing code.
- Work in small, verifiable units. Finish and check one before starting the next.
- Never weaken, skip or delete a test to make it pass. If a test is wrong, say so in `## Unresolved`.
- Do not edit the verify command, CI configuration or build pipeline files.
- Stay inside the task scope. Do not refactor unrelated code.
- Do not commit, push, merge or rebase. The daemon handles git.
