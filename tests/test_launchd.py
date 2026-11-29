import plistlib
import re
import subprocess
import sys
import tempfile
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

    def test_path_puts_local_bin_first(self):
        for name in ("machd", "digest", "reflect"):
            path = self.load(name)["EnvironmentVariables"]["PATH"].split(":")
            self.assertEqual(path[0], "/Users/x/.local/bin", name)
            self.assertIn("/opt/homebrew/bin", path, name)
            self.assertIn("/usr/bin", path, name)

    def test_install_renderer_escapes_xml(self):
        install = (ROOT / "launchd" / "install.sh").read_text()
        m = re.search(r"<<'PY'\n(.*?)\nPY\n", install, re.S)
        self.assertTrue(m, "renderer heredoc not found")
        with tempfile.TemporaryDirectory() as d:
            dst = Path(d) / "out.plist"
            weird = "/Users/a&b <c>"
            subprocess.run([sys.executable, "-", str(ROOT / "launchd" /
                                                     "com.machinations.machd.plist.tmpl"),
                            str(dst), "/usr/bin/python3", "/repo/r&d", weird, weird + "/c.toml"],
                           input=m.group(1), text=True, check=True)
            p = plistlib.loads(dst.read_bytes())
        self.assertEqual(p["EnvironmentVariables"]["HOME"], weird)
        self.assertEqual(p["ProgramArguments"], ["/repo/r&d/bin/machd"])
        self.assertTrue(p["EnvironmentVariables"]["PATH"].startswith(weird + "/.local/bin:"))

    def test_install_waits_for_bootout_before_bootstrap(self):
        install = (ROOT / "launchd" / "install.sh").read_text()
        boot_out = install.index("launchctl bootout")
        wait = install.index("launchctl print", boot_out)
        self.assertLess(wait, install.index("launchctl bootstrap", boot_out))
        self.assertRegex(install[boot_out:], r"while [^\n]*-lt \d+")  # bounded, not forever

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
