import plistlib
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VALUES = {
    "PYTHON": "/opt/homebrew/bin/python3",
    "REPO": "/repo/root",
    "HOME": "/Users/x",
    "CONFIG": "/Users/x/.machinations/config.toml",
}


def render(text: str) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda m: VALUES[m.group(1)], text)


class LaunchdTest(unittest.TestCase):
    def load(self, name):
        raw = (ROOT / "launchd" / f"com.machinations.{name}.plist.tmpl").read_text()
        out = render(raw)
        self.assertNotIn("{{", out)
        return plistlib.loads(out.encode())

    def test_machd(self):
        p = self.load("machd")
        self.assertEqual(p["Label"], "com.machinations.machd")
        self.assertTrue(p["KeepAlive"])
        self.assertTrue(p["RunAtLoad"])
        self.assertEqual(p["ProgramArguments"], ["/repo/root/bin/machd"])
        self.assertEqual(p["EnvironmentVariables"]["MACH_CONFIG"], VALUES["CONFIG"])
        self.assertTrue(p["StandardOutPath"].startswith("/Users/x/.machinations/logs/"))

    def test_digest(self):
        p = self.load("digest")
        self.assertEqual(p["ProgramArguments"],
                         ["/opt/homebrew/bin/python3", "-m", "machinations.digest"])
        self.assertEqual(p["WorkingDirectory"], "/repo/root")
        self.assertEqual(p["StartCalendarInterval"], {"Hour": 8, "Minute": 0})
        self.assertEqual(p["EnvironmentVariables"]["MACH_CONFIG"], VALUES["CONFIG"])

    def test_reflect(self):
        p = self.load("reflect")
        self.assertEqual(p["ProgramArguments"],
                         ["/opt/homebrew/bin/python3", "-m", "machinations.reflect"])
        self.assertEqual(p["WorkingDirectory"], "/repo/root")
        self.assertEqual(p["StartCalendarInterval"], {"Weekday": 1, "Hour": 9, "Minute": 0})

    def test_scripts_parse_and_are_safe(self):
        for name in ("install.sh", "uninstall.sh"):
            path = ROOT / "launchd" / name
            subprocess.run(["sh", "-n", str(path)], check=True)
            text = path.read_text()
            self.assertNotIn("sudo", text)
        install = (ROOT / "launchd" / "install.sh").read_text()
        self.assertIn("launchctl bootstrap", install)
        self.assertIn("[ ! -e", install)  # existing config is not overwritten


if __name__ == "__main__":
    unittest.main()
