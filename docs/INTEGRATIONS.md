# Integrations

Claudio plays one normalized, OpenTelemetry-shaped event (`spans.SpanEvent`).
Two adapters produce it:

| Adapter | Entry point | Use it for |
| --- | --- | --- |
| OTLP receiver (`otlp_adapter.py`) | `claudio otel start` / `claudio otel install`, `POST http://127.0.0.1:4319/v1/traces` and `/v1/logs` (log events play only when listed in `otel.log_map`) | The supported input: an OpenTelemetry collector or any OTLP/HTTP JSON exporter |
| Hook payload (`hook_adapter.py`) | `event.py` reading JSON on stdin | Bridges and one-off scripts that already have an agent hook payload |

Claudio does not install hooks into agent settings. It does not ship a Claude
Code or Codex plugin either. Wire your agents to OpenTelemetry, send their
traces to a collector, and add Claudio as one exporter. Setup, mapping, volume
guard and configuration are in the README:
[OpenTelemetry input](../README.md#-opentelemetry-input).

## OTLP receiver

- Accepts `Content-Type: application/json`, optionally gzip-encoded. Protobuf
  is not decoded, so set the exporter's `encoding: json`.
- Binds 127.0.0.1 only. Allowed `Host` headers are loopback names plus
  `host.docker.internal`, for a collector in Docker Desktop or OrbStack.
  Browser `Origin` headers are rejected. Bodies are capped at 4 MB by
  default, and the cap is checked again after decompression.
- Spans that follow the
  [GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai)
  map with no configuration:

  | Span | Preset event |
  | --- | --- |
  | `gen_ai.operation.name=execute_tool` | `PostToolUse`; the tool slot is `gen_ai.tool.name`; `error.type` or ERROR status plays `on_failure` |
  | `gen_ai.operation.name=invoke_agent`, root | `Stop` |
  | `gen_ai.operation.name=invoke_agent`, nested | `SubagentStop` |
  | any span named in `otel.span_map` | the named event |
  | other span with a parent / without one | `PostToolUse` / `Stop` |

- Session key: `gen_ai.conversation.id`, else `session.id`, else the
  resource's `service.name`. Preset rules can match span or resource
  attributes (`claudio rule add '*' <preset> --attr key=value`).

## Hook payload bridge

Any program that has an agent lifecycle payload can pipe it to `event.py`:

```bash
printf '%s\n' '{
  "hook_event_name": "Stop",
  "session_id": "my-agent-session",
  "cwd": "/absolute/project/path"
}' | /absolute/path/to/claudio-symphony/event.py --runtime generic
```

For tool events, add `tool_name` and, after execution, `tool_response`.
`event.py` always prints `{}` and exits `0`. It never blocks, rewrites or
continues an agent.

`hook_adapter.py` maps payloads to spans:

- `PreToolUse` → span start
- `PostToolUse` → span end, ok (error when the tool response failed)
- `PostToolUseFailure` → span end, error
- `Stop` → root span end
- every other hook → a span event named for the hook

Gemini CLI and common tool names are normalized first:

| Gemini CLI | Claudio preset event |
| --- | --- |
| `BeforeAgent` | `UserPromptSubmit` |
| `BeforeTool` | `PreToolUse` |
| `AfterTool` | `PostToolUse` |
| `AfterAgent` | `Stop` |
| `PreCompress` | `PreCompact` |

Tools map the same way (`read_file` → `Read`, `run_shell_command` → `Bash`,
`apply_patch` → `Edit`, and so on). Unknown tools use the event's default
voice. Unknown events are recorded but stay silent until mapped.

## Preset events

```text
SessionStart, UserPromptSubmit, PreToolUse, PermissionRequest,
PostToolUse, SubagentStart, SubagentStop, Stop, SessionEnd,
Notification, PreCompact, PostCompact
```

Three fallbacks let older presets play newer events until you save an
explicit mapping in the web console, TUI or CLI:

- `PermissionRequest` uses `Notification`.
- `SubagentStart` uses `SubagentStop`.
- `PostCompact` uses `PreCompact`.
