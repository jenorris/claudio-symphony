#!/usr/bin/env python3
"""Claudio's one input type: a normalized, OpenTelemetry-shaped event.

The sound engine (voice resolution, routing, activity, timeline) reads only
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
TOOL_ATTRS = ("tool.name", "gen_ai.tool.name", "tool_name")
# Explicit lifecycle override: set by otel.span_map (or any adapter) to route a
# span to a named preset event instead of the generic kind/status/root rules.
EVENT_ATTR = "claudio.event"
CWD_ATTR = "claudio.cwd"
RUNTIME_TOOL_ATTR = "claudio.runtime_tool"
HOOK_EVENT_ATTR = "claudio.hook_event"


@dataclass
class SpanEvent:
    name: str
    kind: str = EVENT              # start | end | event (a point-in-time span event)
    status: str = UNSET            # ok | error | unset
    duration_s: Optional[float] = None
    attributes: dict = field(default_factory=dict)
    resource: dict = field(default_factory=dict)
    is_root: bool = False          # no parent span (an agent turn, a request)

    @property
    def session(self) -> str:
        """Claudio session key: the resource's service.name."""
        return str(self.resource.get("service.name") or "")

    @property
    def failed(self) -> bool:
        return self.status == ERROR

    @property
    def cwd(self) -> str:
        return str(self.attributes.get(CWD_ATTR) or "")

    @property
    def tool(self) -> str:
        for key in TOOL_ATTRS:
            value = self.attributes.get(key)
            if value:
                return str(value)
        # A non-root span with no tool attribute is named for its operation.
        if self.kind in (START, END) and not self.is_root and not self.attributes.get(EVENT_ATTR):
            return self.name
        return ""

    @property
    def runtime_tool(self) -> str:
        return str(self.attributes.get(RUNTIME_TOOL_ATTR) or "")


def slot(span: SpanEvent) -> str:
    """The preset event this span plays.

    explicit claudio.event > span event name > start → PreToolUse >
    root end → Stop > error end → PostToolUseFailure > end → PostToolUse.
    """
    explicit = span.attributes.get(EVENT_ATTR)
    if explicit:
        name = hook_events.canonical_event_name(str(explicit))
        return "PostToolUseFailure" if (name == "PostToolUse" and span.failed) else name
    if span.kind == EVENT:
        return hook_events.canonical_event_name(span.name)
    if span.kind == START:
        return "PreToolUse"
    if span.is_root:
        return "Stop"
    return "PostToolUseFailure" if span.failed else "PostToolUse"


def label(span: SpanEvent) -> str:
    """Name used for logs, activity dots, and the session timeline. Hook spans
    keep their original canonical hook name so those views are unchanged."""
    return str(span.attributes.get(HOOK_EVENT_ATTR) or slot(span))
