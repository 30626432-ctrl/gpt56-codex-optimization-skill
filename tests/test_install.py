import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "install.py"


class InstallerTests(unittest.TestCase):
    def run_installer(self, home, *args):
        return subprocess.run(
            [sys.executable, str(INSTALLER), "--codex-home", str(home), *args],
            text=True,
            capture_output=True,
            check=False,
            env={**os.environ, "CODEX_HOME": str(home)},
        )

    def test_dry_run_does_not_touch_home(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            result = self.run_installer(home)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((home / "hooks.json").exists())
            self.assertFalse((home / "hooks" / "efficiency_guard.py").exists())
            self.assertFalse(json.loads(result.stdout)["applied"])

    def test_apply_preserves_unrelated_hooks_and_enables_feature(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            (home / "hooks.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "SessionStart": [
                                {"hooks": [{"type": "command", "command": "echo keep-me"}]}
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            (home / "config.toml").write_text("[features]\nother = true\n", encoding="utf-8")

            result = self.run_installer(
                home,
                "--apply",
                "--enable-hooks",
                "--python-executable",
                "/usr/bin/python3",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report["applied"])
            self.assertEqual(report["featuresHooksAfter"], True)

            installed = home / "hooks" / "efficiency_guard.py"
            self.assertTrue(installed.is_file())
            self.assertEqual(installed.stat().st_mode & 0o777, 0o700)

            hooks = json.loads((home / "hooks.json").read_text(encoding="utf-8"))["hooks"]
            self.assertIn("echo keep-me", json.dumps(hooks["SessionStart"]))
            for event, mode in {
                "SessionStart": "session",
                "UserPromptSubmit": "prompt",
                "PreToolUse": "pre",
                "PostToolUse": "post",
                "PreCompact": "compact",
            }.items():
                commands = [
                    hook.get("command", "")
                    for entry in hooks[event]
                    for hook in entry.get("hooks", [])
                ]
                owned = [command for command in commands if str(installed) in command]
                self.assertEqual(len(owned), 1, event)
                self.assertTrue(owned[0].endswith(f" {mode}"), owned[0])

            config = (home / "config.toml").read_text(encoding="utf-8")
            self.assertIn("hooks = true", config)
            self.assertTrue(report["backups"])


if __name__ == "__main__":
    unittest.main()
