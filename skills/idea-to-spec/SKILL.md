---
name: idea-to-spec
description: Turn an idea from conversation into a one-page spec with numbered, observable requirements at docs/specs/YYYY-MM-DD-<slug>.md, then add the approved requirements to REQUIREMENTS.md. Use when there is an idea for a change and no spec yet.
---

# Idea to spec

Use this when the user has an idea for a change to a repo and there is no spec for it yet. It produces one file, `docs/specs/YYYY-MM-DD-<slug>.md`, of about one page, and after approval adds its requirements to `REQUIREMENTS.md` at the repo root. The next step is the spec-to-verification skill.

This is not a PRD. Leave out personas, user stories, market context, timelines, task breakdowns and implementation design. The spec says what must be true when the work is done, not how to build it.

## Steps

1. Read the repo documents at the root that exist: `AGENTS.md`, `ARCHITECTURE.md`, `REQUIREMENTS.md`, `DECISIONS.md`, `PITFALLS.md`. List `docs/specs/` and read any spec that overlaps the idea.
2. Note the highest requirement ID in `REQUIREMENTS.md`. This spec's IDs continue from it: if R6 is the highest, start at R7. With no `REQUIREMENTS.md`, start at R1.
3. Restate the idea to the user in two or three sentences and ask whether that is right.
4. Ask what the idea leaves open, one question per message, most consequential first: who uses it, what they can do afterwards that they cannot now, what is out of scope, what must not change. Offer choices where you can. Do not ask what the code can answer; read it. Stop asking when the answers stop changing the spec.
5. Copy `spec-template.md` from this skill's folder to `docs/specs/YYYY-MM-DD-<slug>.md`, with today's date and a slug of two to four lowercase words joined by hyphens. Fill every section and delete the template comments.
6. Write each requirement as one observable behaviour: who does what, and what they see or what the system does as a result. For each, name to yourself the command that would prove it. If you cannot, rewrite it until you can, or move it to constraints or non-goals. A requirement line looks like this:

   ```
   - R7: A user who requests a password reset receives one email with a link; opening the link more than 30 minutes later shows "link expired" and does not sign them in.
   ```

7. Keep the spec under about 60 lines. If it grows past that, the idea is several changes. Propose a split and write the spec for the first part only.
8. Show the user the whole spec and stop, as the approval gate says.
9. After approval, set `Status: approved` in the spec and append one section per requirement to `REQUIREMENTS.md`, in the format the file already uses:

   ```
   ## R7: reset link expires

   - Requirement: (the line from the spec, without the ID)
   - Check: not set yet. Spec: docs/specs/2026-11-30-password-reset.md
   ```

   If `REQUIREMENTS.md` does not exist, create it with a `# Requirements` heading and these sections. Never renumber or reuse an ID, including the ID of a requirement that was removed.
10. Tell the user the next step is the spec-to-verification skill on this spec.

## Approval gate

Stop after step 8. Write nothing to `REQUIREMENTS.md` until the user approves the spec in words. If they ask for changes, revise and show the spec again. If the spec file already exists, show the differences and ask before overwriting it.

## Common mistakes

- A requirement no command could prove, such as "resetting a password is easy". Rewrite it as something a check can observe: what the user does, and what happens.
- A requirement that describes implementation ("add a `reset_tokens` table"). That is a design choice; the requirement is what a user or caller observes.
- Several behaviours joined by "and" in one requirement. Split them so each gets its own check.
- Asking every question at once, or carrying on after the answers stopped changing the spec.
- Numbering from R1 when `REQUIREMENTS.md` already has requirements, or renumbering existing ones.
- Adding a task list, estimates or a design section. Tasks come from spec-to-tasks, after the checks exist.
