#!/usr/bin/env python3
"""Roomtone's one input type: a normalized, OpenTelemetry-shaped event.

The sound engine (voice resolution, routing, activity) reads only
``SpanEvent``. Adapters turn their source into it:

* ``hook_adapter``  — agent lifecycle hooks (Claude Code, Codex, Gemini CLI)
* ``otlp_adapter``  — OTLP/HTTP JSON trace batches from any instrumented app

``slot()`` picks the preset ``events.<slot>`` entry a span plays, so the
preset format (events, by_tool, on_failure, event fallbacks) is unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import hook_events

START, END, EVENT = "start", "end", "event"
OK, ERROR, UNSET = "ok", "error", "unset"

# Attribute keys that name the tool a span stands for, most specific first.
TOOL_ATTRS = ("gen_ai.tool.name", "tool.name", "tool_name")
# Session key, most specific first: GenAI conversation, generic session, service.
SESSION_ATTRS = ("gen_ai.conversation.id", "session.id")
# OpenTelemetry GenAI semantic conventions (open-telemetry/semantic-conventions-genai).
GENAI_OP = "gen_ai.operation.name"
GENAI_ROOT = "gen_ai.agent.invocation.root"
# Explicit lifecycle override: set by otel.span_map (or any adapter) to route a
# span to a named preset event instead of the generic kind/status/root rules.
EVENT_ATTR = "roomtone.event"
CWD_ATTR = "roomtone.cwd"
RUNTIME_TOOL_ATTR = "roomtone.runtime_tool"
HOOK_EVENT_ATTR = "roomtone.hook_event"
# Spans from before the rename may still carry the old keys.
LEGACY_ATTRS = {EVENT_ATTR: "claudio.event", CWD_ATTR: "claudio.cwd",
                RUNTIME_TOOL_ATTR: "claudio.runtime_tool", HOOK_EVENT_ATTR: "claudio.hook_event"}


def attr(attributes, key):
    """attributes[key], or the same attribute under its old claudio.* name."""
    value = attributes.get(key)
    return value if value is not None else attributes.get(LEGACY_ATTRS.get(key, ""))


@dataclass
class SpanEvent:
    name: str
    kind: str = EVENT              # start | end | event (a point-in-time span event)
    status: str = UNSET            # ok | error | unset
    duration_s: Optional[float] = None
    attributes: dict = field(default_factory=dict)
    resource: dict = field(default_factory=dict)
    is_root: bool = False          # no parent span (an agent turn, a request)
    time_s: Optional[float] = None # when it happened (epoch s), for tempo; None = now

    def attr(self, key, default=None):
        """Span attribute, falling back to the resource attribute."""
        if key in self.attributes:
            return self.attributes[key]
        return self.resource.get(key, default)

    @property
    def service(self) -> str:
        return str(self.resource.get("service.name") or "")

    @property
    def session(self) -> str:
        """Roomtone session key: gen_ai.conversation.id, else session.id, else
        the resource's service.name."""
        for key in SESSION_ATTRS:
            value = self.attr(key)
            if value:
                return str(value)
        return self.service

    @property
    def operation(self) -> str:
        return str(self.attributes.get(GENAI_OP) or "")

    @property
    def failed(self) -> bool:
        return self.status == ERROR or bool(self.attributes.get("error.type"))

    @property
    def cwd(self) -> str:
        return str(attr(self.attributes, CWD_ATTR) or "")

    @property
    def tool(self) -> str:
        for key in TOOL_ATTRS:
            value = self.attributes.get(key)
            if value:
                return str(value)
        # A non-root span with no tool attribute is named for its operation.
        if (self.kind in (START, END) and not self.is_root
                and not attr(self.attributes, EVENT_ATTR)
                and self.operation in ("", "execute_tool")):
            return self.name
        return ""

    @property
    def runtime_tool(self) -> str:
        return str(attr(self.attributes, RUNTIME_TOOL_ATTR) or "")


def slot(span: SpanEvent) -> str:
    """The preset event this span plays.

    explicit roomtone.event > span event name > start → PreToolUse >
    GenAI execute_tool end → PostToolUse (Failure) even when parentless >
    GenAI invoke_* end → Stop when it is the root invocation, else SubagentStop >
    root end → Stop > error end → PostToolUseFailure > end → PostToolUse.
    """
    explicit = attr(span.attributes, EVENT_ATTR)
    if explicit:
        name = hook_events.canonical_event_name(str(explicit))
        return "PostToolUseFailure" if (name == "PostToolUse" and span.failed) else name
    if span.kind == EVENT:
        return hook_events.canonical_event_name(span.name)
    if span.kind == START:
        return "PreToolUse"
    op = span.operation
    if op == "execute_tool":
        return "PostToolUseFailure" if span.failed else "PostToolUse"
    if op.startswith("invoke_"):
        root = span.attributes.get(GENAI_ROOT)
        return "Stop" if (root is True or (root is None and span.is_root)) else "SubagentStop"
    if span.is_root:
        return "Stop"
    return "PostToolUseFailure" if span.failed else "PostToolUse"


def label(span: SpanEvent) -> str:
    """Name used for logs and activity dots. Hook spans
    keep their original canonical hook name so those views are unchanged."""
    return str(attr(span.attributes, HOOK_EVENT_ATTR) or slot(span))
