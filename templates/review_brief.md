# Review request

You are reviewing another agent's work on this task. Do not modify any files.

## Task statement

$statement

## Acceptance criteria

$acceptance

$repo_docs## Verify output

The verify command was run by the daemon. Its (tail) output:

```
$verify_output
```

## Diff

```diff
$diff
```

## Your answer

Check that the diff meets the task statement and acceptance criteria, is correct, and does not weaken tests or edit CI or verify configuration.

Reply with only a JSON object, no other text:

```
{"verdict": "approve" | "changes", "reasons": ["short reason", ...]}
```

Use "approve" when the work is acceptable, with `reasons` empty or brief. Use "changes" with each required change as one entry in `reasons`.
