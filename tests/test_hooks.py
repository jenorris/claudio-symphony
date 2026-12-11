import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import io
import unittest
from pathlib import Path

import event
import hook_events


def test_cross_runtime_event_and_tool_normalization():
    assert hook_events.canonical_event_name("BeforeAgent") == "UserPromptSubmit"
    assert hook_events.canonical_event_name("AfterAgent") == "Stop"
    assert hook_events.canonical_event_name("BeforeTool") == "PreToolUse"
    assert hook_events.canonical_event_name("AfterTool") == "PostToolUse"
    assert hook_events.canonical_event_name("PreCompress") == "PreCompact"
    assert hook_events.canonical_tool_name("run_shell_command") == "Bash"
    assert hook_events.canonical_tool_name("apply_patch") == "Edit"
    assert hook_events.canonical_tool_name("future_tool") == "future_tool"


def test_new_events_inherit_existing_preset_mappings():
    events = {
        "Notification": {"default": "bell"},
        "SubagentStop": {"default": "chime"},
        "PreCompact": {"default": "bloom"},
    }
    assert hook_events.event_spec(events, "PermissionRequest")["default"] == "bell"
    assert hook_events.event_spec(events, "SubagentStart")["default"] == "chime"
    assert hook_events.event_spec(events, "PostCompact")["default"] == "bloom"
    events["PermissionRequest"] = {"default": "custom"}
    assert hook_events.event_spec(events, "PermissionRequest")["default"] == "custom"


def test_raw_runtime_tool_override_wins_before_normalized_alias():
    preset = {
        "events": {
            "PreToolUse": {
                "default": "default",
                "by_tool": {"apply_patch": "raw", "Edit": "normalized"},
            }
        }
    }
    payload = {"tool_name": "Edit", "runtime_tool_name": "apply_patch"}
    assert event.resolve_voice(preset, "PreToolUse", payload) == "raw"


def test_hook_entry_always_returns_empty_json(monkeypatch, capsys):
    monkeypatch.setattr(event.sys, "stdin", io.StringIO("not-json"))
    assert event.main() == 0
    assert capsys.readouterr().out == "{}\n"

HERE = Path(__file__).resolve().parent.parent


class FailureMappingTests(unittest.TestCase):
    def setUp(self):
        self.preset = {
            "events": {
                "PostToolUse": {
                    "default": "success",
                    "on_failure": "failure",
                    "by_tool": {"Bash": "shell-success"},
                }
            }
        }

    def test_failure_event_uses_existing_on_failure_mapping(self):
        voice = event.resolve_voice(self.preset, "PostToolUseFailure",
                                    {"tool_name": "Bash", "error": "boom"})
        self.assertEqual(voice, "failure")

    def test_success_event_still_uses_tool_override(self):
        voice = event.resolve_voice(self.preset, "PostToolUse", {"tool_name": "Bash"})
        self.assertEqual(voice, "shell-success")

    def test_failure_activity_rolls_up_under_post_tool_use(self):
        self.assertEqual(event.mapping_event_name("PostToolUseFailure"), "PostToolUse")


if __name__ == "__main__":
    unittest.main()
