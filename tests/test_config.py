import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from machinations.config import ConfigError, Rung, default_config_path, load_config

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config.example.toml"

MINIMAL = """
home = "{home}"

[vendors.claude]
bin = "claude"
[vendors.codex]
bin = "codex"

[repos.self]
path = "{home}/repo"

[routing]
feature = [{{vendor = "codex", model = "m", effort = "low"}}]
review = [{{vendor = "claude", model = "m", effort = "low"}}]
compress = [{{vendor = "claude", model = "m", effort = "low"}}]
"""


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text: str) -> Path:
        p = self.dir / "config.toml"
        p.write_text(text)
        return p

    def test_example_file_loads(self):
        cfg = load_config(EXAMPLE)
        self.assertEqual(set(cfg.vendors), {"claude", "codex", "agy"})
        for cls in ("feature", "bugfix", "docs", "research", "reflect", "review", "compress"):
            self.assertIn(cls, cfg.routing)
            self.assertTrue(all(isinstance(r, Rung) for r in cfg.routing[cls]))
        self.assertEqual(cfg.risky_classes, frozenset({"infra"}))
        self.assertEqual(cfg.review_only_classes, frozenset({"docs", "research"}))
        self.assertEqual(cfg.env_allow, ["PATH", "HOME", "USER", "LANG", "TMPDIR", "SHELL"])
        self.assertEqual(cfg.max_attempts, 3)
        self.assertEqual(cfg.review_wait_limit_s, 86400)
        self.assertTrue(cfg.home.is_absolute())
        self.assertIn("self", cfg.repos)

    def test_minimal_file_gets_defaults(self):
        cfg = load_config(self.write(MINIMAL.format(home=self.dir)))
        self.assertEqual(cfg.home, self.dir)
        self.assertEqual(cfg.db_path, self.dir / "mach.db")
        repo = cfg.repos["self"]
        self.assertEqual((repo.name, repo.path, repo.default_branch), ("self", self.dir / "repo", "main"))
        self.assertEqual((repo.verify, repo.writable_caches, repo.notes), ({}, [], ""))
        self.assertEqual(cfg.vendors["codex"].bin, "codex")
        self.assertEqual(cfg.routing["feature"], [Rung("codex", "m", "low")])
        self.assertEqual((cfg.max_workers, cfg.tick_seconds), (3, 30))

    def test_protected_paths_defaults(self):
        cfg = load_config(self.write(MINIMAL.format(home=self.dir)))
        self.assertEqual(cfg.protected_paths,
                         ("AGENTS.md", "CLAUDE.md", "REQUIREMENTS.md", "VERIFY.md"))
        self.assertEqual(cfg.protected_exempt_classes, frozenset({"docs", "reflect"}))
        example = load_config(EXAMPLE)
        self.assertEqual((example.protected_paths, example.protected_exempt_classes),
                         (cfg.protected_paths, cfg.protected_exempt_classes))

    def test_protected_paths_overrides(self):
        text = ('protected_paths = ["docs/*.md", "SPEC.md"]\n'
                'protected_exempt_classes = ["infra"]\n' + MINIMAL)
        cfg = load_config(self.write(text.format(home=self.dir)))
        self.assertEqual(cfg.protected_paths, ("docs/*.md", "SPEC.md"))
        self.assertEqual(cfg.protected_exempt_classes, frozenset({"infra"}))
        empty = load_config(self.write(("protected_paths = []\n" + MINIMAL).format(home=self.dir)))
        self.assertEqual(empty.protected_paths, ())

    def test_protected_matches_patterns_unless_class_exempt(self):
        cfg = load_config(self.write(('protected_paths = ["AGENTS.md", "docs/*.md"]\n'
                                      + MINIMAL).format(home=self.dir)))
        paths = ["AGENTS.md", "sub/AGENTS.md", "agents.md", "docs/a.md", "src/x.py"]
        self.assertEqual(cfg.protected("feature", paths), ["AGENTS.md", "docs/a.md"])
        self.assertEqual(cfg.protected("docs", paths), [])
        off = load_config(self.write(("protected_paths = []\n" + MINIMAL).format(home=self.dir)))
        self.assertEqual(off.protected("feature", paths), [])

    def test_protected_paths_must_be_string_lists(self):
        for line in ('protected_paths = "AGENTS.md"', "protected_paths = [1]",
                     'protected_exempt_classes = "docs"'):
            with self.assertRaises(ConfigError, msg=line):
                load_config(self.write((line + "\n" + MINIMAL).format(home=self.dir)))

    def test_writing_cleanup_defaults_on(self):
        cfg = load_config(self.write(MINIMAL.format(home=self.dir)))
        self.assertIs(cfg.unslop_prose, True)
        self.assertIs(cfg.polish_pr_text, True)
        self.assertNotIn("polish", cfg.routing)  # optional; the compress ladder stands in
        example = load_config(EXAMPLE)
        self.assertIs(example.unslop_prose, True)
        self.assertIs(example.polish_pr_text, True)
        self.assertEqual(example.routing["polish"], example.routing["compress"])

    def test_code_cleanup_switch(self):
        self.assertIs(load_config(self.write(MINIMAL.format(home=self.dir))).deslop_code, True)
        self.assertIs(load_config(EXAMPLE).deslop_code, True)
        off = load_config(self.write(("deslop_code = false\n" + MINIMAL).format(home=self.dir)))
        self.assertIs(off.deslop_code, False)
        with self.assertRaises(ConfigError):
            load_config(self.write(('deslop_code = "yes"\n' + MINIMAL).format(home=self.dir)))

    def test_writing_cleanup_overrides(self):
        text = "unslop_prose = false\npolish_pr_text = false\n" + MINIMAL
        text = text.replace("compress = ", 'polish = [{{vendor = "codex", model = "p", '
                                           'effort = "low"}}]\ncompress = ')
        cfg = load_config(self.write(text.format(home=self.dir)))
        self.assertIs(cfg.unslop_prose, False)
        self.assertIs(cfg.polish_pr_text, False)
        self.assertEqual(cfg.routing["polish"], [Rung("codex", "p", "low")])

    def test_writing_cleanup_switches_must_be_booleans(self):
        for line in ('unslop_prose = "no"', "polish_pr_text = 0"):
            with self.assertRaises(ConfigError, msg=line):
                load_config(self.write((line + "\n" + MINIMAL).format(home=self.dir)))

    def test_missing_review_route_raises(self):
        text = MINIMAL.format(home=self.dir).replace("review = ", "nope = ")
        with self.assertRaises(ConfigError):
            load_config(self.write(text))

    def test_missing_compress_route_raises(self):
        text = MINIMAL.format(home=self.dir).replace("compress = ", "nope = ")
        with self.assertRaises(ConfigError):
            load_config(self.write(text))

    def test_rung_with_unknown_vendor_raises(self):
        text = MINIMAL.format(home=self.dir).replace('vendor = "codex"', 'vendor = "gemini"')
        with self.assertRaises(ConfigError):
            load_config(self.write(text))

    def test_vendor_with_no_run_budget_raises(self):
        for block in ("max_runs_per_window = 3\nreserve_fraction = 0.7",
                      "max_runs_per_window = 0", "reserve_fraction = 1.0"):
            text = MINIMAL.replace('bin = "codex"', 'bin = "codex"\n' + block)
            with self.assertRaises(ConfigError, msg=block) as cm:
                load_config(self.write(text.format(home=self.dir)))
            self.assertIn("codex", str(cm.exception))
        ok = MINIMAL.replace('bin = "codex"', 'bin = "codex"\nmax_runs_per_window = 4\n'
                                              'reserve_fraction = 0.7')
        self.assertEqual(load_config(self.write(ok.format(home=self.dir))).vendors["codex"]
                         .max_runs_per_window, 4)

    def test_bad_toml_raises_config_error(self):
        with self.assertRaises(ConfigError):
            load_config(self.write("this is = = not toml"))

    def test_default_config_path(self):
        with mock.patch.dict(os.environ, {"MACH_CONFIG": str(self.dir / "c.toml")}):
            self.assertEqual(default_config_path(), self.dir / "c.toml")
        env = {k: v for k, v in os.environ.items() if k != "MACH_CONFIG"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(default_config_path(), Path.home() / ".machinations" / "config.toml")


if __name__ == "__main__":
    unittest.main()
