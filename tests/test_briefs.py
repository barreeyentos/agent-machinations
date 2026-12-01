import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

from machinations import briefs
from machinations.config import Config, RepoCfg
from machinations.model import State, Task


def make_task(**kw) -> Task:
    d = dict(
        id=1, repo="r", cls="feature", title="T", statement="Add the frobnicator",
        acceptance="frob returns 42", verify_cmd="@test", state=State.QUEUED,
        attempts=0, ladder_step=0, review_retries=0, pinned_vendor=None,
        author_vendor=None, branch=None, worktree=None, summary="", last_failure="",
        pr_url=None, state_since=0.0, created=0.0,
    )
    d.update(kw)
    return Task(**d)


def make_repo() -> RepoCfg:
    return RepoCfg(name="r", path=Path("/x"), default_branch="main",
                   verify={"test": "pytest -q"}, writable_caches=[], notes="Use tabs.")


def make_cfg() -> Config:
    return Config(home=Path("/h"), repos={}, vendors={}, routing={},
                  risky_classes=frozenset(), review_only_classes=frozenset(), env_allow=[])


class WorkBriefTests(unittest.TestCase):
    def test_contents_and_order(self):
        t = make_task(summary="### Attempt 1\nold")
        b = briefs.build_work_brief(t, make_repo(), make_cfg())
        for s in ("Add the frobnicator", "frob returns 42", "pytest -q", "Use tabs.",
                  "### Attempt 1", "HANDOFF.md", "## Changed", "## Verified", "## Unresolved"):
            self.assertIn(s, b)
        practices = briefs.PRACTICES_PATH.read_text().strip().splitlines()[0]
        order = [b.index(x) for x in ("Add the frobnicator", "frob returns 42", "pytest -q",
                                      practices, "Use tabs.", "### Attempt 1", "## Handoff contract")]
        self.assertEqual(order, sorted(order))
        self.assertTrue(b.rstrip().endswith("under 10 lines.") or "## Unresolved" in b[-600:])

    def test_failure_section_only_when_set(self):
        base = briefs.build_work_brief(make_task(), make_repo(), make_cfg())
        self.assertNotIn("Last failure", base)
        b = briefs.build_work_brief(make_task(last_failure="boom " * 5000), make_repo(), make_cfg())
        self.assertIn("Last failure", b)
        # 25,000 characters of failure output are cut to the 6,000 character cap.
        self.assertLess(len(b), len(base) + 6000 + 300)

    def test_brief_without_history_stays_small(self):
        # Sent on every run. Practices, code cleanup and writing rules are the bulk of it.
        self.assertLess(len(briefs.build_work_brief(make_task(), make_repo(), make_cfg())), 8000)

    def test_no_verify_command(self):
        b = briefs.build_work_brief(make_task(verify_cmd=None), make_repo(), make_cfg())
        self.assertIn("none", b.lower())

    def test_practices_short(self):
        # Sent with every work brief, so it must stay small: a page, not a handbook.
        text = briefs.PRACTICES_PATH.read_text()
        self.assertLess(len(text.splitlines()), 70)
        self.assertLess(len(text), 7000)

    def test_practices_cover_architecture_and_security(self):
        text = briefs.PRACTICES_PATH.read_text()
        for heading in ("### How to work", "### Architecture", "### Security"):
            self.assertIn(heading, text)
        for term in ("KISS", "DRY", "LSP"):
            self.assertIn(term, text)
        self.assertNotIn("Mobile", text)  # moved to templates/repo/AGENTS.mobile.md

    def test_mobile_template_carries_the_mobile_section(self):
        text = (briefs.TEMPLATES / "repo" / "AGENTS.mobile.md").read_text()
        self.assertTrue(text.startswith("## Mobile"), text[:40])
        for term in ("Keystore", "Keychain", "AndroidManifest.xml", "Info.plist",
                     "usesCleartextTraffic", "WebView", "## Verified"):
            self.assertIn(term, text)

    def test_repo_starters_exist_short_and_cover_every_document(self):
        repo = briefs.TEMPLATES / "repo"
        for name, _ in briefs.REPO_DOCS:
            text = (repo / name).read_text()
            self.assertLess(len(text.splitlines()), 40, name)
            self.assertTrue(text.strip(), name)
        self.assertEqual((repo / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertRegex((repo / "REQUIREMENTS.md").read_text(), r"\bR1\b")

    def test_dollar_signs_survive(self):
        b = briefs.build_work_brief(make_task(statement="cost is $5 and $x"), make_repo(), make_cfg())
        self.assertIn("cost is $5 and $x", b)


    def test_spec_line_only_when_the_task_has_a_spec(self):
        self.assertNotIn("Spec:", briefs.build_work_brief(make_task(), make_repo(), make_cfg()))
        with tempfile.TemporaryDirectory() as d:
            wt = Path(d)
            t = make_task(spec="docs/specs/reset.md")
            b = briefs.build_work_brief(t, make_repo(), make_cfg(), worktree=wt)
            self.assertIn("Spec: docs/specs/reset.md (not found in the worktree;", b)
            (wt / "docs" / "specs").mkdir(parents=True)
            (wt / "docs" / "specs" / "reset.md").write_text("SPEC-BODY\n")
            b = briefs.build_work_brief(t, make_repo(), make_cfg(), worktree=wt)
            self.assertIn("Spec: docs/specs/reset.md \u2014 read the parts covering the requirement "
                          "IDs named in the acceptance criteria.", b)
            self.assertNotIn("not found", b)
            self.assertNotIn("SPEC-BODY", b)  # a pointer, never the contents
            self.assertLess(b.index("frob returns 42"), b.index("Spec:"))


class RepoDocsTests(unittest.TestCase):
    ALL = ("AGENTS.md", "CLAUDE.md", "ARCHITECTURE.md", "REQUIREMENTS.md", "VERIFY.md",
           "DECISIONS.md", "PITFALLS.md")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.wt = Path(self._tmp.name)

    def docs(self, *names):
        for n in names:
            (self.wt / n).write_text(f"CONTENT-OF-{n}\n")

    def line(self, brief, name):
        [line] = [x for x in brief.splitlines() if f"`{name}`" in x and x.startswith("- ")]
        return line

    def work(self, cls="feature"):
        return briefs.build_work_brief(make_task(cls=cls), make_repo(), make_cfg(), worktree=self.wt)

    def review(self, cls="feature"):
        return briefs.build_review_brief(make_task(cls=cls), "+d", "ok", make_cfg(), worktree=self.wt)

    def test_lists_only_existing_files(self):
        self.docs("AGENTS.md", "REQUIREMENTS.md", "DECISIONS.md")
        (self.wt / "PITFALLS.md").mkdir()  # not a file
        b = self.work()
        self.assertIn("## Repo documents", b)
        for name in ("AGENTS.md", "REQUIREMENTS.md", "DECISIONS.md"):
            self.line(b, name)
        for name in ("CLAUDE.md", "ARCHITECTURE.md", "VERIFY.md", "PITFALLS.md"):
            self.assertNotIn(name, b)

    def test_every_document_has_a_line_saying_when_to_read_it(self):
        self.docs(*self.ALL)
        b = self.work()
        for name in self.ALL:
            self.assertIn("read", self.line(b, name).lower(), name)

    def test_marks_protected_files_read_only(self):
        self.docs("AGENTS.md", "REQUIREMENTS.md", "DECISIONS.md")
        b = self.work()
        self.assertIn("read-only", self.line(b, "AGENTS.md").lower())
        self.assertIn("read-only", self.line(b, "REQUIREMENTS.md").lower())
        self.assertNotIn("read-only", self.line(b, "DECISIONS.md").lower())
        cfg = dataclasses.replace(make_cfg(), protected_paths=("DECISIONS.md",))
        b = briefs.build_work_brief(make_task(), make_repo(), cfg, worktree=self.wt)
        self.assertNotIn("read-only", self.line(b, "AGENTS.md").lower())
        self.assertIn("read-only", self.line(b, "DECISIONS.md").lower())

    def test_exempt_class_sees_no_read_only_marks(self):
        self.docs("AGENTS.md", "REQUIREMENTS.md")
        self.assertIn("## Repo documents", self.work("docs"))
        self.assertNotIn("read-only", self.work("docs").lower())

    def test_omitted_when_no_document_exists(self):
        for b in (self.work(), self.review(),
                  briefs.build_work_brief(make_task(), make_repo(), make_cfg()),
                  briefs.build_review_brief(make_task(), "+d", "ok", make_cfg())):
            self.assertNotIn("Repo documents", b)

    def test_brief_points_to_files_without_their_contents(self):
        self.docs(*self.ALL)
        for b in (self.work(), self.review()):
            self.assertNotIn("CONTENT-OF-", b)

    def test_section_sits_after_repo_notes(self):
        self.docs("AGENTS.md")
        b = self.work()
        self.assertLess(b.index("Use tabs."), b.index("## Repo documents"))
        self.assertLess(b.index("## Repo documents"), b.index("## Summary of earlier attempts"))

    def test_review_brief_lists_documents_and_checks_requirements(self):
        self.docs("AGENTS.md", "REQUIREMENTS.md", "ARCHITECTURE.md")
        b = self.review()
        self.assertIn("## Repo documents", b)
        for name in ("AGENTS.md", "REQUIREMENTS.md", "ARCHITECTURE.md"):
            self.line(b, name)
        self.assertIn("request changes if it breaks a stated requirement or invariant", b)
        self.assertLess(b.index("## Repo documents"), b.index("## Your answer"))

    def test_review_instruction_names_only_existing_documents(self):
        self.docs("REQUIREMENTS.md")
        b = self.review()
        self.assertIn("against REQUIREMENTS.md", b)
        self.assertNotIn("ARCHITECTURE.md", b)
        for f in self.wt.iterdir():
            f.unlink()
        self.docs("DECISIONS.md")
        self.assertNotIn("stated requirement", self.review())


class ReviewBriefTests(unittest.TestCase):
    def test_contents(self):
        b = briefs.build_review_brief(make_task(), "+added $line", "all ok", make_cfg())
        for s in ("Add the frobnicator", "frob returns 42", "+added $line", "all ok", "approve", "changes"):
            self.assertIn(s, b)

    def test_verify_output_truncated(self):
        b = briefs.build_review_brief(make_task(), "d", "x" * 50_000, make_cfg())
        self.assertLess(len(b), 20_000)

    def test_compress_brief(self):
        b = briefs.build_compress_brief("long text", 500)
        self.assertIn("long text", b)
        self.assertIn("500", b)


class TruncateTests(unittest.TestCase):
    def test_tail(self):
        text = "a" * 9_900 + "b" * 100
        out = briefs.truncate_tail(text, 100)
        self.assertTrue(out.endswith("b" * 100))
        self.assertLess(len(out), 200)
        self.assertNotEqual(out, text)

    def test_short_unchanged(self):
        self.assertEqual(briefs.truncate_tail("abc", 100), "abc")


class VerdictTests(unittest.TestCase):
    def test_bare(self):
        self.assertEqual(briefs.parse_verdict('{"verdict": "approve", "reasons": []}'), (True, []))

    def test_changes(self):
        self.assertEqual(briefs.parse_verdict('{"verdict":"changes","reasons":["a","b"]}'),
                         (False, ["a", "b"]))

    def test_fenced(self):
        text = 'Here:\n```json\n{"verdict": "changes", "reasons": ["bad"]}\n```\nthanks'
        self.assertEqual(briefs.parse_verdict(text), (False, ["bad"]))

    def test_envelope(self):
        inner = '```json\n{"verdict": "approve", "reasons": ["fine"]}\n```'
        env = json.dumps({"type": "result", "result": inner})
        self.assertEqual(briefs.parse_verdict(env), (True, ["fine"]))

    def test_structured_envelope(self):
        env = json.dumps({"result": "", "structured_output": {"verdict": "approve", "reasons": []}})
        self.assertEqual(briefs.parse_verdict(env), (True, []))

    def test_embedded_in_prose(self):
        self.assertEqual(briefs.parse_verdict('ok {"verdict":"approve","reasons":[]} done'), (True, []))

    def test_unparseable(self):
        for bad in ("looks good", "", '{"verdict": "maybe"}', '{"verdict":"changes","reasons":"x"}', "[1]"):
            with self.assertRaises(ValueError, msg=bad):
                briefs.parse_verdict(bad)


class WritingRulesTests(unittest.TestCase):
    SKILL = briefs.REPO_ROOT / "skills" / "unslop" / "SKILL.md"

    def test_rules_are_the_skill_body_without_frontmatter(self):
        rules = briefs.writing_rules()
        self.assertFalse(rules.startswith("---"))
        self.assertNotIn("disable-model-invocation", rules)
        self.assertNotIn("name: unslop", rules)
        self.assertIn("# Unslop", rules)
        self.assertIn("7. No AI vocabulary: additionally, crucial, delve", rules)
        self.assertIn("31. Use the plain word", rules)
        self.assertTrue(self.SKILL.read_text().rstrip().endswith(rules.rstrip().splitlines()[-1]))

    def test_rules_live_only_in_the_vendored_skill(self):
        line = "No AI vocabulary: additionally, crucial, delve"
        root = briefs.REPO_ROOT
        found = [str(f.relative_to(root)) for d in ("machinations", "templates", "docs", "tests")
                 for f in (root / d).rglob("*") if f.is_file() and f.suffix in (".py", ".md")
                 and f.name != "test_briefs.py" and line in f.read_text(errors="replace")]
        self.assertEqual(found, [])


class WorkBriefWritingRulesTests(unittest.TestCase):
    def test_section_present_when_on_and_before_the_handoff_contract(self):
        b = briefs.build_work_brief(make_task(last_failure="boom"), make_repo(), make_cfg())
        self.assertIn("## Writing rules", b)
        section = b[b.index("## Writing rules"):b.index("## Handoff contract")]
        for s in ("Before you write HANDOFF.md", "prose you added or changed in this task",
                  "documentation, comments, docstrings and user-facing text",
                  "Leave prose you did not touch alone",
                  "Do not change code behaviour, identifiers, or text inside code blocks",
                  briefs.writing_rules()):
            self.assertIn(s, section)
        self.assertLess(b.index("## Last failure"), b.index("## Writing rules"))

    def test_section_absent_when_off(self):
        cfg = dataclasses.replace(make_cfg(), unslop_prose=False)
        b = briefs.build_work_brief(make_task(), make_repo(), cfg)
        self.assertNotIn("## Writing rules", b)
        self.assertNotIn("No AI vocabulary", b)
        self.assertIn("## Handoff contract", b)

    def test_review_brief_has_no_writing_rules(self):
        b = briefs.build_review_brief(make_task(), "+d", "ok", make_cfg())
        self.assertNotIn("## Writing rules", b)
        self.assertNotIn("No AI vocabulary", b)


class CodeCleanupTests(unittest.TestCase):
    def test_rules_come_from_the_vendored_skill_without_frontmatter(self):
        rules = briefs.code_cleanup_rules()
        self.assertFalse(rules.startswith("---"))
        self.assertNotIn("name: deslop", rules)
        self.assertIn("Defensive checks or try/catch blocks", rules)
        self.assertIn("Keep behavior unchanged", rules)

    def test_work_brief_has_code_cleanup_before_writing_rules_and_handoff(self):
        b = briefs.build_work_brief(make_task(), make_repo(), make_cfg())
        self.assertIn(briefs.code_cleanup_rules(), b)
        self.assertLess(b.index("## Code cleanup"), b.index("## Writing rules"))
        self.assertLess(b.index("## Writing rules"), b.index("## Handoff contract"))

    def test_work_brief_omits_code_cleanup_when_switched_off(self):
        import dataclasses
        cfg = dataclasses.replace(make_cfg(), deslop_code=False)
        b = briefs.build_work_brief(make_task(), make_repo(), cfg)
        self.assertNotIn("## Code cleanup", b)
        self.assertNotIn("Defensive checks or try/catch blocks", b)
        self.assertIn("## Handoff contract", b)

    def test_review_brief_has_no_code_cleanup(self):
        b = briefs.build_review_brief(make_task(), "+d", "ok", make_cfg())
        self.assertNotIn("## Code cleanup", b)


DRAFT_BODY = ("Task 7 (feature), attempt 1 by codex. Run `mach show 7` for the history and see "
              "https://example.invalid/docs/x.md, (also http://example.invalid/b).\n\n"
              "## Statement\n\nAdd the frobnicator to `src/frob.py`.\n")


class PolishBriefTests(unittest.TestCase):
    def test_brief_carries_draft_rules_and_instructions(self):
        b = briefs.build_polish_brief("Add the frobnicator", DRAFT_BODY)
        for s in ("Add the frobnicator", DRAFT_BODY, briefs.writing_rules(),
                  "Edit only to satisfy the rules",
                  "Keep every fact, number, file name, command, link, heading structure and "
                  "the meaning", "Do not add content",
                  "Keep text inside code spans and code blocks unchanged",
                  "under 72 characters", "Return only the JSON object"):
            self.assertIn(s, b)

    def test_schema(self):
        s = briefs.POLISH_SCHEMA
        self.assertEqual(s["type"], "object")
        self.assertEqual(s["properties"], {"title": {"type": "string"},
                                           "body": {"type": "string"}})
        self.assertEqual(sorted(s["required"]), ["body", "title"])
        self.assertIs(s["additionalProperties"], False)


class ParsePolishTests(unittest.TestCase):
    OBJ = {"title": "New title", "body": "New body"}

    def test_shapes(self):
        obj = json.dumps(self.OBJ)
        shapes = {
            "bare": obj,
            "fenced": f"Here:\n```json\n{obj}\n```\nthanks",
            "result envelope": json.dumps({"type": "result", "result": f"```json\n{obj}\n```"}),
            "structured envelope": json.dumps({"result": "", "structured_output": self.OBJ}),
            "embedded in prose": f"ok {obj} done",
        }
        for name, text in shapes.items():
            with self.subTest(name):
                self.assertEqual(briefs.parse_polish(text), ("New title", "New body"))

    def test_unparseable(self):
        for bad in ("New title", "", '{"title": "x"}', '{"title": 1, "body": "b"}',
                    '{"verdict": "approve", "reasons": []}', "[1]"):
            with self.assertRaises(ValueError, msg=bad):
                briefs.parse_polish(bad)

    def test_verdict_parsing_unchanged(self):
        with self.assertRaises(ValueError):
            briefs.parse_verdict(json.dumps(self.OBJ))


class PolishCheckTests(unittest.TestCase):
    GOOD_BODY = DRAFT_BODY.replace("for the history", "to see the history")

    def check(self, title="Add the frobnicator", body=None):
        return briefs.polish_problem(DRAFT_BODY, title, self.GOOD_BODY if body is None else body)

    def test_good_result_is_accepted(self):
        self.assertIsNone(self.check())
        self.assertIsNone(self.check(title="x" * 100))
        self.assertIsNone(self.check(body=DRAFT_BODY))

    def test_each_check_rejects(self):
        n = len(DRAFT_BODY)
        cases = {
            "empty title": dict(title=""),
            "blank title": dict(title="   "),
            "multi-line title": dict(title="Add the\nfrobnicator"),
            "over-long title": dict(title="x" * 101),
            "empty body": dict(body=""),
            "body too short": dict(body=self.GOOD_BODY[: n // 2 - 1]),
            "body too long": dict(body=self.GOOD_BODY + "x" * (n // 2 + 10)),
            "dropped URL": dict(body=self.GOOD_BODY.replace("https://example.invalid/docs/x.md",
                                                            "the docs page, see the repo")),
            "dropped second URL": dict(body=self.GOOD_BODY.replace("http://example.invalid/b",
                                                                   "http://example.invalid/c")),
            "dropped backticked span": dict(body=self.GOOD_BODY.replace("`mach show 7`",
                                                                        "mach show 7  ")),
            "span edited": dict(body=self.GOOD_BODY.replace("`src/frob.py`", "`src/frob2.py`")),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.assertIsNotNone(self.check(**kw))

    def test_trailing_punctuation_is_not_part_of_a_url(self):
        body = self.GOOD_BODY.replace("x.md, (also http://example.invalid/b).",
                                      "x.md; also http://example.invalid/b!")
        self.assertIsNone(self.check(body=body))

    def test_length_bounds_are_inclusive(self):
        draft = "a" * 100
        self.assertIsNone(briefs.polish_problem(draft, "t", "b" * 50))
        self.assertIsNone(briefs.polish_problem(draft, "t", "b" * 150))
        self.assertIsNotNone(briefs.polish_problem(draft, "t", "b" * 49))
        self.assertIsNotNone(briefs.polish_problem(draft, "t", "b" * 151))


class MiscTests(unittest.TestCase):
    def test_read_handoff(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(briefs.read_handoff(Path(d)), "")
            (Path(d) / "HANDOFF.md").write_text("## Changed\nx\n")
            self.assertEqual(briefs.read_handoff(Path(d)), "## Changed\nx\n")

    def test_resolve_verify(self):
        repo = make_repo()
        self.assertEqual(briefs.resolve_verify(make_task(verify_cmd="@test"), repo), "pytest -q")
        self.assertEqual(briefs.resolve_verify(make_task(verify_cmd="make x"), repo), "make x")
        self.assertIsNone(briefs.resolve_verify(make_task(verify_cmd=None), repo))
        with self.assertRaises(KeyError):
            briefs.resolve_verify(make_task(verify_cmd="@nope"), repo)

    def test_fold_summary(self):
        s = briefs.fold_summary("", "## Changed\nx", 1)
        self.assertEqual(s, "### Attempt 1\n## Changed\nx\n")
        s = briefs.fold_summary(s, "## Changed\ny", 2)
        self.assertIn("### Attempt 1", s)
        self.assertTrue(s.rstrip().endswith("y"))
        self.assertIn("### Attempt 2", s)
        self.assertIn("no handoff", briefs.fold_summary("", "", 3).lower())


if __name__ == "__main__":
    unittest.main()
