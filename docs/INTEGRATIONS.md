# Agent integrations

Claudio natively supports **Claude Code**, **Codex**, and **Gemini CLI**. All
three launch the same short-lived `event.py` process with a JSON object on
stdin; Claudio normalizes the event, detaches audio playback, writes `{}` to
stdout, and exits successfully.

| Agent | Settings file | Turn-finished event | Install |
| --- | --- | --- | --- |
| Claude Code | `~/.claude/settings.json` | `Stop` | `claudio install claude` |
| Codex | `~/.codex/hooks.json` | `Stop` | `claudio install codex` |
| Gemini CLI | `~/.gemini/settings.json` | `AfterAgent` → `Stop` | `claudio install gemini` |

Running `claudio install` with no agent names auto-detects installed agents.
`claudio install all` configures all three. Install and uninstall preserve
unrelated hooks and back up a settings file before changing it.

Codex requires non-managed hooks to be reviewed and trusted. Start a new Codex
session after installation and open `/hooks` once. See the official
[Codex hooks reference](https://learn.chatgpt.com/docs/hooks) for the trust
model and current event schemas.

Gemini's raw names are normalized as follows:

| Gemini CLI | Claudio preset event |
| --- | --- |
| `BeforeAgent` | `UserPromptSubmit` |
| `BeforeTool` | `PreToolUse` |
| `AfterTool` | `PostToolUse` |
| `AfterAgent` | `Stop` |
| `PreCompress` | `PreCompact` |

Common Gemini tool names are normalized too (`read_file` → `Read`,
`run_shell_command` → `Bash`, and so on). Unknown events and tools remain safe:
unknown tools use the event's default voice, while unknown events are recorded
but silent until mapped. See the official
[Gemini CLI hooks reference](https://geminicli.com/docs/hooks/reference/) for
its command-hook contract.

## Plugin installs

The repository contains both legacy `.claude-plugin/plugin.json` metadata and
the current `.codex-plugin/plugin.json` manifest. The shared
`hooks/hooks.json` intentionally uses the event surface supported by both
Claude Code and Codex. Claude's additional `Notification` event is installed
by `claudio install claude`; Codex uses `PermissionRequest` for the equivalent
"needs you" sound.

The bundled hook file omits asynchronous execution because Codex currently
parses but does not run async command hooks. The handler itself stays fast and
the actual player is detached, so the one-second hook cap does not truncate the
sound.

## Generic JSON bridge

Any agent or editor that can run a command and pipe JSON to stdin can trigger
Claudio directly:

```bash
printf '%s\n' '{
  "hook_event_name": "Stop",
  "session_id": "my-agent-session",
  "cwd": "/absolute/project/path"
}' | /absolute/path/to/claudio-symphony/event.py --runtime generic
```

For tool events, add `tool_name`, `tool_input`, and (after execution)
`tool_response`. Claudio never uses hook output to block, rewrite, or continue
an agent: it returns the empty JSON object `{}` and always exits `0`.

The canonical preset events are:

```text
SessionStart, UserPromptSubmit, PreToolUse, PermissionRequest,
PostToolUse, SubagentStart, SubagentStop, Stop, SessionEnd,
Notification, PreCompact, PostCompact
```

Three compatibility fallbacks make old presets immediately useful with newer
events: `PermissionRequest` uses `Notification`, `SubagentStart` uses
`SubagentStop`, and `PostCompact` uses `PreCompact` until an explicit mapping is
saved in the web console, TUI, or CLI.
