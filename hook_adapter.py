#!/usr/bin/env python3
"""Adapter 1: agent lifecycle hook payloads → ``spans.SpanEvent``.

Claude Code, Codex, and Gemini CLI hook payloads are first normalized through
``hook_events`` (event and tool aliases), then mapped:

    PreToolUse          → span start  (name = tool)
    PostToolUse         → span end, ok (error when the tool response failed)
    PostToolUseFailure  → span end, error
    Stop                → root span end
    everything else     → span event named for the hook
"""
from __future__ import annotations

import hook_events
import spans


def is_failure(payload):
    resp = payload.get("tool_response")
    if isinstance(resp, dict):
        if (resp.get("is_error") or resp.get("isError") or resp.get("error")
                or resp.get("success") is False):
            return True
        exit_code = resp.get("exit_code", resp.get("exitCode"))
        if isinstance(exit_code, int) and exit_code != 0:
            return True
    if payload.get("tool_error"):
        return True
    return False


def to_span(payload) -> spans.SpanEvent:
    raw_event = payload.get("hook_event_name") or payload.get("event") or "unknown"
    event = hook_events.canonical_event_name(raw_event)
    raw_tool = payload.get("tool_name", "") or ""
    tool = hook_events.canonical_tool_name(raw_tool)
    runtime_tool = payload.get("runtime_tool_name") or (raw_tool if raw_tool != tool else "")

    attributes = {spans.HOOK_EVENT_ATTR: event}
    if tool:
        attributes["gen_ai.tool.name"] = tool
    if runtime_tool:
        attributes[spans.RUNTIME_TOOL_ATTR] = runtime_tool
    if raw_event != event:
        attributes["roomtone.runtime_event"] = raw_event
    if payload.get("cwd"):
        attributes[spans.CWD_ATTR] = payload["cwd"]
    resource = {"service.name": payload.get("session_id", "") or "",
                "roomtone.source": "hook"}

    if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
        attributes[spans.GENAI_OP] = "execute_tool"
    elif event == "Stop":
        attributes[spans.GENAI_OP] = "invoke_agent"
        attributes[spans.GENAI_ROOT] = True

    if event == "PreToolUse":
        kind, status, name, root = spans.START, spans.UNSET, tool or event, False
    elif event == "PostToolUse":
        kind, name, root = spans.END, tool or event, False
        status = spans.ERROR if is_failure(payload) else spans.OK
    elif event == "PostToolUseFailure":
        kind, status, name, root = spans.END, spans.ERROR, tool or event, False
    elif event == "Stop":
        kind, status, name, root = spans.END, spans.OK, "agent.turn", True
    else:
        kind, status, name, root = spans.EVENT, spans.UNSET, event, False

    return spans.SpanEvent(name=name, kind=kind, status=status,
                           attributes=attributes, resource=resource, is_root=root)
