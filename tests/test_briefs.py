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
        b = briefs.build_work_brief(make_task(), make_repo(), make_cfg())
        self.assertNotIn("Last failure", b)
        b = briefs.build_work_brief(make_task(last_failure="boom " * 5000), make_repo(), make_cfg())
        self.assertIn("Last failure", b)
        self.assertLess(len(b), 6000 + 6000)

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
