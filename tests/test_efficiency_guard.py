import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/efficiency_guard.py"


class EfficiencyGuardWireTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = os.environ.copy()
        self.env.update(
            {
                "CODEX_EFFICIENCY_GUARD_HOME": self.tmp.name,
                "CODEX_EFFICIENCY_GUARD_NOW": "1000",
                "CODEX_EFFICIENCY_GUARD_TOOL_LIMIT": "3",
                "CODEX_EFFICIENCY_GUARD_MAX_UNCHANGED_POLLS": "3",
                "CODEX_EFFICIENCY_GUARD_MAX_RESPONSE_BYTES": "256",
            }
        )

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, mode, payload, expected=0):
        result = subprocess.run(
            ["/usr/bin/python3", str(SCRIPT), mode],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else None

    @staticmethod
    def pre(command, tool_use_id="call-1", session="s1", turn="t1"):
        return {
            "session_id": session,
            "turn_id": turn,
            "cwd": "/tmp/project",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_use_id": tool_use_id,
            "tool_input": {"command": command},
        }

    @staticmethod
    def post(command, response, tool_use_id="call-1", session="s1", turn="t1"):
        return {
            "session_id": session,
            "turn_id": turn,
            "cwd": "/tmp/project",
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_use_id": tool_use_id,
            "tool_input": {"command": command},
            "tool_response": response,
        }

    def assert_denied(self, output, phrase):
        specific = output["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PreToolUse")
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn(phrase, specific["permissionDecisionReason"])

    def test_duplicate_read_only_command_is_blocked_until_mutation(self):
        test_cmd = "python3 -m pytest -q tests/test_api.py"
        self.assertIsNone(self.run_hook("pre", self.pre(test_cmd)))
        self.assertIsNone(
            self.run_hook("post", self.post(test_cmd, {"output": "1 passed", "exit_code": 0}))
        )

        duplicate = self.run_hook("pre", self.pre(test_cmd, "call-2"))
        self.assert_denied(duplicate, "重复只读调用")

        patch_cmd = "printf x >> app.py"
        self.assertIsNone(self.run_hook("pre", self.pre(patch_cmd, "call-3")))
        self.assertIsNone(
            self.run_hook("post", self.post(patch_cmd, {"output": "", "exit_code": 0}, "call-3"))
        )
        self.assertIsNone(self.run_hook("pre", self.pre(test_cmd, "call-4")))

    def test_override_marker_allows_a_justified_repeat(self):
        cmd = "git status --short"
        self.run_hook("pre", self.pre(cmd))
        self.run_hook("post", self.post(cmd, {"output": "", "exit_code": 0}))
        allowed = self.run_hook(
            "pre", self.pre(cmd + " # codex-efficiency-override: external state changed", "call-2")
        )
        self.assertIsNone(allowed)

    def test_polling_stops_after_unchanged_streak(self):
        for index in range(3):
            payload = self.pre("poll", f"poll-{index}")
            payload["tool_name"] = "functions.write_stdin"
            payload["tool_input"] = {"session_id": 77, "chars": "", "yield_time_ms": 30000}
            self.assertIsNone(self.run_hook("pre", payload))

            post = dict(payload)
            post["hook_event_name"] = "PostToolUse"
            post["tool_response"] = {
                "output": "",
                "session_id": 77,
                "wall_time_seconds": index + 1,
            }
            self.assertIsNone(self.run_hook("post", post))

        blocked = self.pre("poll", "poll-4")
        blocked["tool_name"] = "functions.write_stdin"
        blocked["tool_input"] = {"session_id": 77, "chars": "", "yield_time_ms": 30000}
        self.assert_denied(self.run_hook("pre", blocked), "连续 3 次")

    def test_changed_poll_output_resets_streak(self):
        for index, output in enumerate(["", "", "new output", "new output"]):
            pre = self.pre("poll", f"poll-{index}")
            pre["tool_name"] = "functions.wait"
            pre["tool_input"] = {"cell_id": "cell-a", "yield_time_ms": 30000}
            self.assertIsNone(self.run_hook("pre", pre))
            post = dict(pre)
            post["hook_event_name"] = "PostToolUse"
            post["tool_response"] = {"output": output, "wall_time_seconds": index}
            self.assertIsNone(self.run_hook("post", post))

    def test_turn_tool_budget_is_hard(self):
        for index in range(3):
            cmd = f"printf {index} >> file.txt"
            self.run_hook("pre", self.pre(cmd, f"call-{index}"))
            self.run_hook("post", self.post(cmd, {"output": "", "exit_code": 0}, f"call-{index}"))
        denied = self.run_hook("pre", self.pre("ls", "call-4"))
        self.assert_denied(denied, "工具调用硬上限")

    def test_oversized_response_is_spilled_and_replaced(self):
        cmd = "cat huge.log"
        self.run_hook("pre", self.pre(cmd))
        output = self.run_hook(
            "post", self.post(cmd, {"output": "x" * 1024, "exit_code": 0})
        )
        self.assertEqual(output["decision"], "block")
        self.assertIn("已落盘", output["reason"])
        spills = list((Path(self.tmp.name) / "spills" / "s1").glob("*.json"))
        self.assertEqual(len(spills), 1)

    def test_compact_writes_state_packet_and_session_injects_path(self):
        prompt = {
            "session_id": "s1",
            "turn_id": "t1",
            "cwd": "/tmp/project",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "fix the failing API test",
        }
        self.run_hook("prompt", prompt)
        compact = {
            "session_id": "s1",
            "turn_id": "t1",
            "cwd": "/tmp/project",
            "hook_event_name": "PreCompact",
            "trigger": "auto",
        }
        self.run_hook("compact", compact)
        packet = Path(self.tmp.name) / "state-packets" / "s1.md"
        self.assertTrue(packet.exists())
        self.assertIn("fix the failing API test", packet.read_text())

        start = {
            "session_id": "s1",
            "cwd": "/tmp/project",
            "hook_event_name": "SessionStart",
            "source": "compact",
        }
        output = self.run_hook("session", start)
        context = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn(str(packet), context)


if __name__ == "__main__":
    unittest.main()
