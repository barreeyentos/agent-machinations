"""The repo root is a plugin for Claude Code, Codex and Antigravity. These tests keep the
manifests valid JSON and in agreement with each other and with skills/."""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLAUDE = ROOT / ".claude-plugin" / "plugin.json"
CLAUDE_MARKET = ROOT / ".claude-plugin" / "marketplace.json"
CODEX = ROOT / ".codex-plugin" / "plugin.json"
CODEX_MARKET = ROOT / ".agents" / "plugins" / "marketplace.json"
AGY = ROOT / ".antigravity-plugin" / "plugin.json"


def load(path: Path) -> dict:
    return json.loads(path.read_text())


class PluginManifestTests(unittest.TestCase):
    def test_plugin_manifests_share_name_and_version(self):
        manifests = [load(p) for p in (CLAUDE, CODEX, AGY)]
        self.assertEqual({m["name"] for m in manifests}, {"machinations"})
        self.assertEqual(len({m["version"] for m in manifests}), 1)
        for m in manifests:
            self.assertRegex(m["version"], r"^\d+\.\d+\.\d+$")
            self.assertTrue(m["description"])

    def test_marketplaces_list_the_plugin_at_the_repo_root(self):
        claude = load(CLAUDE_MARKET)
        [entry] = claude["plugins"]
        self.assertEqual(entry["name"], "machinations")
        self.assertEqual(entry["source"], "./")
        self.assertEqual(entry["version"], load(CLAUDE)["version"])
        codex = load(CODEX_MARKET)
        [entry] = codex["plugins"]
        self.assertEqual(entry["name"], "machinations")
        self.assertEqual(entry["source"], {"source": "local", "path": "./"})

    def test_codex_skills_path_exists_and_holds_skills(self):
        skills = ROOT / load(CODEX)["skills"]
        self.assertTrue(skills.is_dir())
        self.assertTrue(list(skills.glob("*/SKILL.md")))

    def test_manifests_carry_no_local_paths_or_email(self):
        for path in (CLAUDE, CLAUDE_MARKET, CODEX, CODEX_MARKET, AGY):
            text = path.read_text()
            self.assertNotIn("/Users/", text, path.name)
            self.assertNotIn("@", text.replace("machinations@machinations", ""), path.name)

    def test_manifests_name_the_license_in_the_license_file(self):
        self.assertTrue((ROOT / "LICENSE").read_text().startswith("MIT License"))
        for path in (CLAUDE, CODEX, AGY):
            self.assertEqual(load(path)["license"], "MIT", path.name)

if __name__ == "__main__":
    unittest.main()
