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
        self.assertLess(len(briefs.PRACTICES_PATH.read_text().splitlines()), 40)

    def test_dollar_signs_survive(self):
        b = briefs.build_work_brief(make_task(statement="cost is $5 and $x"), make_repo(), make_cfg())
        self.assertIn("cost is $5 and $x", b)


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
