"""Shared lifecycle-event vocabulary for Claudio's agent integrations.

Claude Code and Codex mostly use the same event names. Gemini CLI uses a few
different names for equivalent moments; those are normalized before routing so
one preset continues to sound the same in every supported agent.
"""

# The order used by the CLI, TUI, and web console. ``Notification`` is kept as
# a first-class event because Claude Code and Gemini CLI emit it; Codex's
# ``PermissionRequest`` falls back to that mapping in existing presets.
ALL_EVENTS = [
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "SessionEnd",
    "Notification",
    "PreCompact",
    "PostCompact",
]

# PostToolUseFailure is Claude-only; it reuses PostToolUse's ``on_failure``
# mapping (see music.mapping_event_name) rather than appearing as its own row.
CLAUDE_EVENTS = list(ALL_EVENTS) + ["PostToolUseFailure"]

# Codex's currently supported command-hook events. Notification is deliberately
# absent: Codex reports approval pauses as PermissionRequest instead.
CODEX_EVENTS = [event for event in ALL_EVENTS if event != "Notification"]

# Gemini names the same lifecycle moments differently. These are the raw names
# written to ~/.gemini/settings.json; event.py normalizes them on receipt.
GEMINI_EVENTS = [
    "SessionStart",
    "BeforeAgent",
    "BeforeTool",
    "AfterTool",
    "AfterAgent",
    "SessionEnd",
    "Notification",
    "PreCompress",
]

# hooks/hooks.json is shared by Claude Code and Codex plugin installations, so
# it uses the common Codex-compatible surface. Claude's extra Notification
# event remains available through a manual Claude install.
PLUGIN_EVENTS = list(CODEX_EVENTS)

RUNTIME_EVENT_ALIASES = {
    "BeforeAgent": "UserPromptSubmit",
    "BeforeTool": "PreToolUse",
    "AfterTool": "PostToolUse",
    "AfterAgent": "Stop",
    "PreCompress": "PreCompact",
}

# New lifecycle events inherit a musically equivalent legacy mapping until a
# preset explicitly customizes them. This avoids rewriting every shipped preset
# and makes the new integrations audible immediately.
EVENT_FALLBACKS = {
    "PermissionRequest": "Notification",
    "SubagentStart": "SubagentStop",
    "PostCompact": "PreCompact",
}

# Tool names are also normalized where another runtime has a clear equivalent.
# Unknown tools keep their original names and simply use the event's default
# voice, so new runtime tools remain forward-compatible.
TOOL_ALIASES = {
    "apply_patch": "Edit",
    "read_file": "Read",
    "read_many_files": "Read",
    "list_directory": "Read",
    "write_file": "Write",
    "replace": "Edit",
    "run_shell_command": "Bash",
    "search_file_content": "Grep",
    "grep_search": "Grep",
    "glob": "Glob",
}


def canonical_event_name(name):
    """Return Claudio's canonical name for a runtime event."""
    return RUNTIME_EVENT_ALIASES.get(name, name)


def canonical_tool_name(name):
    """Return the closest Claude-style tool name used by shipped presets."""
    return TOOL_ALIASES.get(name, name)


def event_spec(events, event_name):
    """Return an explicit event mapping or its musical compatibility fallback."""
    if not isinstance(events, dict):
        return None
    spec = events.get(event_name)
    if spec is not None:
        return spec
    fallback = EVENT_FALLBACKS.get(event_name)
    return events.get(fallback) if fallback else None
