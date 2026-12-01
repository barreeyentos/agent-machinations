"""Checks on the planning skills in skills/: frontmatter, size, the `mach` commands they
mention, the example task file, and the notice for the vendored pstack skills."""
import argparse
import contextlib
import io
import os
import re
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from machinations import cli

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "skills"
NOTICES = ROOT / "THIRD_PARTY_NOTICES.md"
EXAMPLE_CONFIG = ROOT / "config.example.toml"
EXAMPLE_TASKS = SKILLS / "spec-to-tasks" / "example.tasks.toml"

NEW_SKILLS = ("setup", "idea-to-spec", "spec-to-verification", "spec-to-tasks", "onboard-repo",
              "triage")
VENDORED_SKILLS = ("create-verification-skill", "maintain-verification-skill", "unslop",
                   "deslop")
MAX_LINES = 90
MAX_DESCRIPTION = 300

# Part 1 of docs/superpowers/specs/2026-11-30-planning-skills-design.md adds these. The skills
# are written against that design, so the test accepts them before cli.py defines them. Once
# they exist in the parser they are checked against it like everything else; then remove them.
EXPECTED_SOON_SUBCOMMANDS: set = set()  # nothing pending; every command must exist
EXPECTED_SOON_FLAGS: dict = {}

# The `mach plan` task-file format from the same design.
PLAN_TOP_FIELDS = {"repo", "spec", "task"}
PLAN_TASK_FIELDS = {"key", "class", "title", "statement", "accept", "verify", "after", "vendor"}
PLAN_TASK_REQUIRED = {"key", "class", "title", "statement"}


def frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return {}
    fields = {}
    for line in lines[1:]:
        if line == "---":
            return fields
        key, sep, value = line.partition(":")
        if sep and not key.startswith((" ", "\t")):
            fields[key.strip()] = value.strip()
    return {}  # no closing ---


def unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def flags(parser: argparse.ArgumentParser) -> set[str]:
    return {s for a in parser._actions for s in a.option_strings}


def code_spans(text: str) -> list[str]:
    """Inline code spans plus every line of fenced code blocks."""
    spans, fenced = [], False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
        elif fenced:
            spans.append(line)
        else:
            spans.extend(re.findall(r"`([^`\n]+)`", line))
    return spans


class SkillFrontmatterTests(unittest.TestCase):
    def skill_dirs(self) -> list[Path]:
        return sorted(p for p in SKILLS.iterdir() if p.is_dir())

    def test_expected_skills_present(self):
        names = {p.name for p in self.skill_dirs()}
        for name in NEW_SKILLS + VENDORED_SKILLS:
            self.assertIn(name, names)

    def test_every_skill_has_named_frontmatter(self):
        for d in self.skill_dirs():
            with self.subTest(skill=d.name):
                skill = d / "SKILL.md"
                self.assertTrue(skill.is_file(), f"{d.name} has no SKILL.md")
                fm = frontmatter(skill.read_text())
                self.assertIn("name", fm)
                self.assertIn("description", fm)
                self.assertEqual(unquote(fm["name"]), d.name)
                self.assertTrue(unquote(fm["description"]))

    def test_new_skills_are_short(self):
        for name in NEW_SKILLS:
            with self.subTest(skill=name):
                n = len((SKILLS / name / "SKILL.md").read_text().splitlines())
                self.assertLess(n, MAX_LINES, f"{name} is {n} lines")

    def test_new_skill_descriptions_are_one_short_line(self):
        for name in NEW_SKILLS:
            with self.subTest(skill=name):
                raw = frontmatter((SKILLS / name / "SKILL.md").read_text())["description"]
                desc = unquote(raw)
                self.assertNotIn("\n", desc)
                self.assertLess(len(desc), MAX_DESCRIPTION, f"{len(desc)} characters")
                self.assertNotIn(desc, ("|", ">"), "block scalars are not one line")
                if raw == desc:  # unquoted YAML cannot contain ": "
                    self.assertNotIn(": ", desc)


class SkillCommandTests(unittest.TestCase):
    """Every `mach ...` the new skills mention exists in machinations/cli.py, or is listed above
    as expected soon."""

    @classmethod
    def setUpClass(cls):
        cls.parser = cli._parser()

    def resolve(self, words: list[str]) -> tuple[tuple[str, ...], argparse.ArgumentParser | None]:
        path, parser = (), self.parser
        for w in words:
            choices = subparsers(parser) if parser is not None else {}
            if w in choices:
                path, parser = path + (w,), choices[w]
            elif not path and w in EXPECTED_SOON_SUBCOMMANDS:
                path, parser = (w,), None
            else:
                break
        return path, parser

    def test_subcommands_exist(self):
        known = set(subparsers(self.parser)) | EXPECTED_SOON_SUBCOMMANDS
        for name in NEW_SKILLS:
            text = (SKILLS / name / "SKILL.md").read_text()
            for sub in re.findall(r"\bmach ([a-z][a-z-]*)", text):
                with self.subTest(skill=name, subcommand=sub):
                    self.assertIn(sub, known)

    def test_flags_exist(self):
        for name in NEW_SKILLS:
            text = (SKILLS / name / "SKILL.md").read_text()
            for span in code_spans(text):
                for m in re.finditer(r"(?:^|\s)mach ((?:[a-z][a-z-]* ?)+)(.*)", span):
                    path, parser = self.resolve(m.group(1).split())
                    self.assertTrue(path, f"{name}: unknown command in {span!r}")
                    allowed = (flags(parser) if parser is not None else set()) \
                        | EXPECTED_SOON_FLAGS.get(path, set())
                    for flag in re.findall(r"(?<![\w-])--[a-z][a-z-]*", m.group(2)):
                        with self.subTest(skill=name, command=" ".join(path), flag=flag):
                            self.assertIn(flag, allowed)

    def test_prose_flags_on_add_exist(self):
        # triage names `--after` and `--spec` for `mach add` in prose rather than in one span.
        text = (SKILLS / "triage" / "SKILL.md").read_text()
        add_flags = flags(subparsers(self.parser)["add"]) | EXPECTED_SOON_FLAGS.get(("add",), set())
        for flag in ("--after", "--spec"):
            self.assertIn(f"`{flag}`", text)
            self.assertIn(flag, add_flags)


class ExampleTaskFileTests(unittest.TestCase):
    """example.tasks.toml follows the `mach plan` format and fits config.example.toml."""

    @classmethod
    def setUpClass(cls):
        cls.plan = tomllib.loads(EXAMPLE_TASKS.read_text())
        cls.config = tomllib.loads(EXAMPLE_CONFIG.read_text())

    def test_shape(self):
        self.assertLessEqual(set(self.plan), PLAN_TOP_FIELDS)
        self.assertEqual(self.plan["repo"], "self")
        self.assertIn(self.plan["repo"], self.config["repos"])
        tasks = self.plan["task"]
        self.assertEqual(len(tasks), 4)
        keys = [t["key"] for t in tasks]
        self.assertEqual(len(keys), len(set(keys)))
        for t in tasks:
            with self.subTest(key=t["key"]):
                self.assertLessEqual(set(t), PLAN_TASK_FIELDS)
                self.assertLessEqual(PLAN_TASK_REQUIRED, set(t))
                self.assertRegex(t["key"], r"^[a-z0-9-]+$")
                self.assertIn(t["class"], self.config["routing"])
                if t["class"] not in self.config["review_only_classes"]:
                    self.assertTrue(t.get("accept"))
                    verify = t["verify"]
                    if verify.startswith("@"):
                        self.assertIn(verify[1:], self.config["repos"]["self"]["verify"])
                for dep in t.get("after", []):
                    self.assertIn(dep, keys)

    def test_has_dependency_and_no_cycle(self):
        deps = {t["key"]: set(t.get("after", [])) for t in self.plan["task"]}
        self.assertTrue(any(deps.values()))
        done: set[str] = set()
        while len(done) < len(deps):
            ready = {k for k, d in deps.items() if k not in done and d <= done}
            self.assertTrue(ready, f"cycle among {set(deps) - done}")
            done |= ready

    def test_mach_plan_dry_run(self):
        if "plan" not in subparsers(cli._parser()):
            self.skipTest("mach plan is not in machinations/cli.py yet")
        with tempfile.TemporaryDirectory() as home:
            text = EXAMPLE_CONFIG.read_text().replace(
                'home = "~/.machinations"', f'home = "{home}"', 1)
            self.assertIn(home, text)
            cfg = Path(home) / "config.toml"
            cfg.write_text(text)
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"MACH_CONFIG": str(cfg)}), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["plan", str(EXAMPLE_TASKS), "--dry-run"])
            self.assertEqual(code, 0, err.getvalue())
            for t in self.plan["task"]:
                self.assertIn(t["key"], out.getvalue())


class VendoredNoticeTests(unittest.TestCase):
    def test_notice_names_each_vendored_skill_and_license(self):
        text = NOTICES.read_text()
        self.assertIn("MIT License", text)
        for name in VENDORED_SKILLS:
            with self.subTest(skill=name):
                self.assertTrue((SKILLS / name / "SKILL.md").is_file())
                self.assertIn(f"skills/{name}/", text)


if __name__ == "__main__":
    unittest.main()
