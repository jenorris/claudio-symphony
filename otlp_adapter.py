#!/usr/bin/env python3
"""Adapter 2: OTLP/HTTP JSON traces → ``spans.SpanEvent``, plus the receiver.

One long-lived process (``claudio otel start``) listens on 127.0.0.1 for
``POST /v1/traces`` with ``Content-Type: application/json`` (optionally
gzip-encoded) and plays each finished span through ``event.handle_span``.

Mapping (span end only; OTLP exports spans when they finish):
    otel.span_map[name]  → that preset event (e.g. "cursor.turn.end": "Stop")
    gen_ai.operation.name execute_tool → PostToolUse (even when parentless)
    gen_ai.operation.name invoke_*     → Stop (root invocation) / SubagentStop
    root span            → Stop
    error status or error.type → PostToolUse's on_failure voice
    other spans          → PostToolUse; tool slot = tool.name attr or span name
    gen_ai.conversation.id > session.id > service.name → Claudio session

Volume guard: otel.drop matchers, then sampling and a per-service token
bucket. Failures and spans that play Stop always pass.

Config (config.json "otel" block, all optional): see DEFAULTS.
Protobuf is not decoded: configure exporters with ``encoding: json``.
"""
from __future__ import annotations

import json
import os
import random
import signal
import sys
import time
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import spans  # noqa: E402

DEFAULTS = {
    "port": 4319,              # 4318 is the conventional collector port; stay off it
    "rate_per_s": 4.0,         # sustained spans/s per service.name
    "burst": 8,                # bucket size per service.name
    "sample": 1.0,             # keep probability before the bucket (0..1)
    "span_map": {},            # span name → preset event, e.g. {"cursor.turn.end": "Stop"}
    "drop": [],                # [{"attr.key": "value", ...}] — all keys must match
    "max_body_bytes": 4 * 1024 * 1024,
    "allowed_hosts": ["127.0.0.1", "localhost", "::1", "[::1]", "host.docker.internal"],
}
BIND = "127.0.0.1"
ALWAYS_PASS_SLOTS = {"Stop"}


def settings(cfg=None) -> dict:
    """Merge the config.json "otel" block over DEFAULTS."""
    out = json.loads(json.dumps(DEFAULTS))
    block = (cfg or {}).get("otel") if isinstance(cfg, dict) else None
    if isinstance(block, dict):
        out.update({k: v for k, v in block.items() if k in DEFAULTS})
    return out


# ---------- OTLP JSON → SpanEvent ----------

def _any_value(v):
    if not isinstance(v, dict):
        return v
    if "stringValue" in v: return v["stringValue"]
    if "boolValue" in v: return bool(v["boolValue"])
    if "intValue" in v:
        try: return int(v["intValue"])
        except (TypeError, ValueError): return v["intValue"]
    if "doubleValue" in v: return v["doubleValue"]
    if "arrayValue" in v:
        return [_any_value(x) for x in (v["arrayValue"] or {}).get("values", [])]
    if "kvlistValue" in v:
        return _attrs((v["kvlistValue"] or {}).get("values", []))
    return None


def _attrs(items) -> dict:
    out = {}
    for kv in items or []:
        if isinstance(kv, dict) and isinstance(kv.get("key"), str):
            out[kv["key"]] = _any_value(kv.get("value"))
    return out


def _status(span) -> str:
    code = (span.get("status") or {}).get("code")
    if code in (2, "2", "STATUS_CODE_ERROR"):
        return spans.ERROR
    if code in (1, "1", "STATUS_CODE_OK"):
        return spans.OK
    return spans.UNSET


def _duration_s(span):
    try:
        return max(0.0, (int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"])) / 1e9)
    except (KeyError, TypeError, ValueError):
        return None


def _is_root(span) -> bool:
    parent = span.get("parentSpanId") or ""
    return not str(parent).strip("0")


def spans_from_otlp(body, span_map=None) -> list:
    """Flatten an ExportTraceServiceRequest (JSON) into SpanEvents."""
    out = []
    span_map = span_map or {}
    if not isinstance(body, dict):
        return out
    for rs in body.get("resourceSpans") or []:
        if not isinstance(rs, dict):
            continue
        resource = _attrs((rs.get("resource") or {}).get("attributes"))
        resource.setdefault("claudio.source", "otlp")
        for ss in (rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []):
            for sp in (ss or {}).get("spans") or []:
                if not isinstance(sp, dict):
                    continue
                name = str(sp.get("name") or "span")
                attributes = _attrs(sp.get("attributes"))
                mapped = span_map.get(name)
                if mapped:
                    attributes[spans.EVENT_ATTR] = mapped
                out.append(spans.SpanEvent(
                    name=name, kind=spans.END, status=_status(sp),
                    duration_s=_duration_s(sp), attributes=attributes,
                    resource=dict(resource), is_root=_is_root(sp)))
    return out


# ---------- volume guard ----------

def dropped(span, rules) -> bool:
    """True when any rule's keys all match the span's attributes (or resource)."""
    for rule in rules or []:
        if not isinstance(rule, dict) or not rule:
            continue
        if all(str(span.attributes.get(k, span.resource.get(k))) == str(v)
               for k, v in rule.items()):
            return True
    return False


class RateLimiter:
    """Per-service token bucket behind a sampling gate.

    Failures and Stop-slot spans (turn/request ends) always pass and do not
    spend tokens, so the moments that matter are never thinned out.
    """

    def __init__(self, rate_per_s=4.0, burst=8, sample=1.0, rng=None, clock=time.monotonic):
        self.rate = max(0.0, float(rate_per_s))
        self.burst = max(1.0, float(burst))
        self.sample = min(1.0, max(0.0, float(sample)))
        self.rng = rng or random.Random()
        self.clock = clock
        self._buckets = {}      # service → (tokens, last_ts)

    def allow(self, span) -> bool:
        if span.failed or spans.slot(span) in ALWAYS_PASS_SLOTS:
            return True
        if self.sample < 1.0 and self.rng.random() >= self.sample:
            return False
        now = self.clock()
        key = span.service
        tokens, last = self._buckets.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        if tokens >= 1.0:
            self._buckets[key] = (tokens - 1.0, now)
            return True
        self._buckets[key] = (tokens, now)
        return False


# ---------- receiver ----------

class HTTPInputError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def read_body(headers, rfile, max_bytes) -> bytes:
    """Read a bounded body, inflating gzip/deflate without exceeding max_bytes."""
    try:
        n = int(headers.get("Content-Length", 0) or 0)
    except ValueError:
        raise HTTPInputError(400, "invalid Content-Length")
    if n < 0 or n > max_bytes:
        raise HTTPInputError(413, "request body too large")
    raw = rfile.read(n)
    enc = (headers.get("Content-Encoding") or "identity").strip().lower()
    if enc in ("", "identity"):
        return raw
    if enc not in ("gzip", "deflate"):
        raise HTTPInputError(415, f"unsupported Content-Encoding: {enc}")
    d = zlib.decompressobj(zlib.MAX_WBITS | 32)     # auto-detect gzip/zlib header
    try:
        out = d.decompress(raw, max_bytes + 1)
    except zlib.error:
        raise HTTPInputError(400, "invalid compressed body")
    if len(out) > max_bytes or d.unconsumed_tail:
        raise HTTPInputError(413, "decompressed body too large")
    return out


class Receiver:
    """Request-independent state: config, limiter, counters, sink."""

    def __init__(self, cfg, sink, limiter=None):
        self.cfg = cfg
        self.sink = sink
        self.limiter = limiter or RateLimiter(cfg["rate_per_s"], cfg["burst"], cfg["sample"])
        self.stats = {"received": 0, "played": 0, "dropped": 0, "limited": 0, "errors": 0}
        self.port = int(cfg.get("port") or 0)

    def ingest(self, body) -> dict:
        for span in spans_from_otlp(body, self.cfg.get("span_map")):
            self.stats["received"] += 1
            if dropped(span, self.cfg.get("drop")):
                self.stats["dropped"] += 1
                continue
            if not self.limiter.allow(span):
                self.stats["limited"] += 1
                continue
            try:
                self.sink(span)
                self.stats["played"] += 1
            except Exception:
                self.stats["errors"] += 1
        return self.stats


def make_handler(receiver):
    allowed = {h.strip("[]") for h in receiver.cfg["allowed_hosts"]}
    max_bytes = int(receiver.cfg["max_body_bytes"])

    class Handler(BaseHTTPRequestHandler):
        server_version = "claudio-otlp"

        def log_message(self, *args):
            pass

        def _send(self, status, obj):
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _valid_host(self):
            try:
                parsed = urllib.parse.urlsplit("//" + self.headers.get("Host", ""))
                return (parsed.hostname in allowed
                        and (parsed.port or 80) == self.server.server_port)
            except ValueError:
                return False

        def do_GET(self):
            return self._send(404, {"error": "POST OTLP/JSON to /v1/traces"})

        def do_OPTIONS(self):
            return self._send(403, {"error": "cross-origin requests are not allowed"})

        def do_POST(self):
            if not self._valid_host():
                return self._send(421, {"error": "invalid Host header"})
            if self.headers.get("Origin"):
                return self._send(403, {"error": "browser requests are not allowed"})
            if urllib.parse.urlsplit(self.path).path != "/v1/traces":
                return self._send(404, {"error": "only /v1/traces is served"})
            ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return self._send(415, {"error": "Content-Type must be application/json "
                                                 "(set the exporter's encoding: json)"})
            try:
                body = json.loads(read_body(self.headers, self.rfile, max_bytes) or b"{}")
            except HTTPInputError as e:
                return self._send(e.status, {"error": e.message})
            except (UnicodeDecodeError, ValueError):
                return self._send(400, {"error": "invalid JSON"})
            receiver.ingest(body)
            write_status(receiver)
            return self._send(200, {"partialSuccess": {}})

    return Handler


# ---------- process ----------

def _paths():
    import paths
    return paths.STATE_DIR / "otel.pid", paths.STATE_DIR / "otel.json"


def write_status(receiver):
    try:
        _, status_file = _paths()
        status_file.write_text(json.dumps({
            "pid": os.getpid(), "port": receiver.port, "updated": time.time(),
            **receiver.stats}))
    except Exception:
        pass


def serve(port=None):
    import config_store
    import event
    cfg = settings(config_store.load())
    if port:
        cfg["port"] = int(port)
    receiver = Receiver(cfg, event.handle_span)
    server = HTTPServer((BIND, int(cfg["port"])), make_handler(receiver))
    receiver.port = server.server_port
    pid_file, _ = _paths()
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()))
    write_status(receiver)

    def _stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _stop)
    print(f"claudio otlp receiver on http://{BIND}:{receiver.port}/v1/traces", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try: pid_file.unlink()
        except Exception: pass
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    port = None
    if "--port" in argv:
        port = argv[argv.index("--port") + 1]
    return serve(port)


if __name__ == "__main__":
    sys.exit(main())
