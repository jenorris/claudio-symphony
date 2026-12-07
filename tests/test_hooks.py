import io
import json
import shlex
import stat
import unittest
from pathlib import Path

import cli
import event
import hook_events


def isolate_agent_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "CLAUDE_SETTINGS", tmp_path / ".claude" / "settings.json")
    monkeypatch.setattr(cli, "CODEX_HOOKS", tmp_path / ".codex" / "hooks.json")
    monkeypatch.setattr(cli, "GEMINI_SETTINGS", tmp_path / ".gemini" / "settings.json")
    monkeypatch.setattr(cli, "EVENT_PATH", str(tmp_path / "Claudio Symphony" / "event.py"))


def handler_blocks(data, event):
    return data["hooks"][event]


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


def test_codex_install_is_idempotent_and_preserves_other_hooks(monkeypatch, tmp_path):
    isolate_agent_settings(monkeypatch, tmp_path)
    cli.CODEX_HOOKS.parent.mkdir(parents=True)
    cli.CODEX_HOOKS.write_text(json.dumps({
        "hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": "echo keep-me"}]}]
        }
    }))
    cli.CODEX_HOOKS.chmod(0o600)

    path, added = cli.install_runtime("codex")
    assert path == cli.CODEX_HOOKS
    assert set(added) == set(hook_events.CODEX_EVENTS)
    data = json.loads(path.read_text())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list((path.parent / "backups").glob("hooks.json.claudio-*"))
    assert set(data["hooks"]) == set(hook_events.CODEX_EVENTS)
    assert "Notification" not in data["hooks"]
    assert data["hooks"]["Stop"][0]["hooks"][0]["command"] == "echo keep-me"

    claudio_handlers = [
        handler
        for blocks in data["hooks"].values()
        for block in blocks
        for handler in block.get("hooks", [])
        if cli.handler_is_claudio(handler, "codex")
    ]
    assert len(claudio_handlers) == len(hook_events.CODEX_EVENTS)
    assert all(handler["timeout"] == 1 for handler in claudio_handlers)
    assert all("async" not in handler for handler in claudio_handlers)
    assert all(cli.MARKER not in handler for handler in claudio_handlers)
    assert all(shlex.split(handler["command"])[1] == cli.EVENT_PATH
               for handler in claudio_handlers)

    _, added_again = cli.install_runtime("codex")
    assert added_again == []
    data_again = json.loads(path.read_text())
    assert len(data_again["hooks"]["Stop"]) == 2

    _, removed = cli.uninstall_runtime("codex")
    assert set(removed) == set(hook_events.CODEX_EVENTS)
    remaining = json.loads(path.read_text())
    assert remaining["hooks"] == {
        "Stop": [{"hooks": [{"type": "command", "command": "echo keep-me"}]}]
    }


def test_runtime_specific_hook_shapes(monkeypatch, tmp_path):
    isolate_agent_settings(monkeypatch, tmp_path)

    claude_path, _ = cli.install_runtime("claude")
    claude = json.loads(claude_path.read_text())
    claude_handler = handler_blocks(claude, "Notification")[0]["hooks"][0]
    assert claude_handler["async"] is True
    assert claude_handler["timeout"] == 1
    assert claude_handler[cli.MARKER] is True

    gemini_path, _ = cli.install_runtime("gemini")
    gemini = json.loads(gemini_path.read_text())
    assert set(gemini["hooks"]) == set(hook_events.GEMINI_EVENTS)
    gemini_handler = handler_blocks(gemini, "AfterAgent")[0]["hooks"][0]
    assert gemini_handler["name"] == cli.GEMINI_MARKER
    assert gemini_handler["timeout"] == 1000
    assert "--runtime gemini" in gemini_handler["command"]


def test_shared_plugin_hooks_are_codex_compatible():
    root = Path(__file__).resolve().parents[1]
    data = json.loads((root / "hooks" / "hooks.json").read_text())
    assert set(data["hooks"]) == set(hook_events.PLUGIN_EVENTS)
    assert "Notification" not in data["hooks"]
    for blocks in data["hooks"].values():
        for block in blocks:
            assert "matcher" not in block
            for handler in block["hooks"]:
                assert handler["type"] == "command"
                assert handler["timeout"] == 1
                assert "async" not in handler


def test_hook_entry_always_returns_empty_json(monkeypatch, capsys):
    monkeypatch.setattr(event.sys, "stdin", io.StringIO("not-json"))
    assert event.main() == 0
    assert capsys.readouterr().out == "{}\n"

HERE = Path(__file__).resolve().parent.parent


class HookManifestTests(unittest.TestCase):
    def test_bootstrap_never_installs_python_packages(self):
        source = (HERE / "bin" / "bootstrap.py").read_text()
        self.assertNotIn("subprocess", source)
        self.assertNotIn("PIP_MARK", source)
        self.assertIn("did not install anything automatically", source)

    def test_manual_claude_installer_includes_failure_event(self):
        self.assertIn("PostToolUseFailure", cli.HOOK_EVENTS)
        self.assertIn("PostToolUseFailure", cli.RUNTIME_EVENTS["claude"])
        self.assertNotIn("PostToolUseFailure", hook_events.PLUGIN_EVENTS)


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
