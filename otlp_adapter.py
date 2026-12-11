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

Volume guard: otel.drop matchers (otel.keep exempts), then sampling and a per-service token
bucket. Failures and spans that play Stop always pass.

Config (config.json "otel" block, all optional): see DEFAULTS.
Protobuf is not decoded: configure exporters with ``encoding: json``.
"""
from __future__ import annotations

import fnmatch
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
import stateio  # noqa: E402

DEFAULTS = {
    "working": {},          # ongoing-effort sound; see working.py
    "port": 4319,              # 4318 is the conventional collector port; stay off it
    "rate_per_s": 4.0,         # sustained spans/s per service.name
    "burst": 8,                # bucket size per service.name
    "sample": 1.0,             # keep probability before the bucket (0..1)
    "span_map": {},            # span name (or glob) → preset event, e.g. {"cursor.turn.end": "Stop"}
    "drop": [],                # [{"attr.key": "value", ...}] — all keys must match; values may be globs
    "keep": [],                # same shape; a kept span skips `drop` (still rate-limited)
    "log_map": {},             # OTLP log event name (or glob) → preset event; unmapped logs are ignored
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


def _time_s(rec, *keys):
    """First usable OTLP *UnixNano timestamp among `keys`, in epoch seconds."""
    for k in keys:
        try:
            v = int(rec.get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v > 0:
            return v / 1e9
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
                mapped = map_name(span_map, name)
                if mapped:
                    attributes[spans.EVENT_ATTR] = mapped
                out.append(spans.SpanEvent(
                    name=name, kind=spans.END, status=_status(sp),
                    duration_s=_duration_s(sp), attributes=attributes,
                    resource=dict(resource), is_root=_is_root(sp),
                    time_s=_time_s(sp, "endTimeUnixNano", "startTimeUnixNano")))
    return out


# ---------- OTLP JSON logs → SpanEvent ----------

SEVERITY_ERROR = 17           # OTLP SeverityNumber ERROR and above


def _log_event_name(rec, attributes) -> str:
    for value in (rec.get("eventName"), attributes.get("event.name")):
        if value:
            return str(value)
    body = _any_value(rec.get("body"))
    return body if isinstance(body, str) and len(body) <= 128 else ""


def _log_failed(rec, attributes) -> bool:
    try:
        if int(rec.get("severityNumber") or 0) >= SEVERITY_ERROR:
            return True
    except (TypeError, ValueError):
        pass
    success = attributes.get("success")
    return success is False or str(success).lower() == "false"


def logs_from_otlp(body, log_map=None) -> list:
    """Flatten an ExportLogsServiceRequest (JSON) into point-in-time SpanEvents.

    Only events named in `log_map` play; everything else is skipped here, since
    logs are far noisier than spans. A failed record (severity ERROR+, or
    success=false) mapped to PostToolUse plays the on_failure voice.
    """
    out = []
    if not isinstance(body, dict) or not log_map:
        return out
    for rl in body.get("resourceLogs") or []:
        if not isinstance(rl, dict):
            continue
        resource = _attrs((rl.get("resource") or {}).get("attributes"))
        resource.setdefault("claudio.source", "otlp-logs")
        for sl in rl.get("scopeLogs") or []:
            for rec in (sl or {}).get("logRecords") or []:
                if not isinstance(rec, dict):
                    continue
                attributes = _attrs(rec.get("attributes"))
                name = _log_event_name(rec, attributes)
                mapped = map_name(log_map, name) if name else None
                if not mapped:
                    continue
                attributes[spans.EVENT_ATTR] = mapped
                out.append(spans.SpanEvent(
                    name=name, kind=spans.EVENT,
                    status=spans.ERROR if _log_failed(rec, attributes) else spans.UNSET,
                    attributes=attributes, resource=dict(resource),
                    time_s=_time_s(rec, "timeUnixNano", "observedTimeUnixNano")))
    return out


# ---------- volume guard ----------

NAME_KEY = "span.name"       # rule key that matches the span name instead of an attribute
_GLOB = set("*?[")


def _value_matches(actual, want) -> bool:
    want = str(want)
    actual = str(actual)
    return fnmatch.fnmatchcase(actual, want) if _GLOB & set(want) else actual == want


def map_name(span_map, name):
    """span_map lookup: exact name first, then the first matching glob key."""
    if not isinstance(span_map, dict):
        return None
    if name in span_map:
        return span_map[name]
    for key, event in span_map.items():
        if _GLOB & set(key) and fnmatch.fnmatchcase(name, key):
            return event
    return None


def rule_matches(span, rule) -> bool:
    """All keys must match. Keys are attributes (span, then resource) or
    `span.name`; values match exactly, or as a glob when they contain *?[."""
    if not isinstance(rule, dict) or not rule:
        return False
    for k, v in rule.items():
        actual = span.name if k == NAME_KEY else span.attributes.get(k, span.resource.get(k))
        if actual is None or not _value_matches(actual, v):
            return False
    return True


def dropped(span, rules, keep=None) -> bool:
    """True when a drop rule matches and no keep rule does."""
    if any(rule_matches(span, r) for r in keep or []):
        return False
    return any(rule_matches(span, r) for r in rules or [])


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


# ---------- tool-call gestures ----------
# A tool's start and end hook spans both arrive when the tool finishes, often
# in one batch. Pair them by gen_ai.tool.call.id so the end sound follows the
# start by a gap that grows (log-compressed) with how long the tool ran, and
# resolves it musically (see event.trigger answer_to).

CALL_ID_ATTR = "gen_ai.tool.call.id"
PAIR_START, PAIR_END = "PreToolUse", "PostToolUse"


def _call_id(span):
    """Pairing key. The desk puts gen_ai.tool.call.id only on the end span,
    so pair by session + tool name (FIFO per tool); fine for sound."""
    tool = span.tool
    return f"{span.session}|{tool}" if span.session and tool else ""


def gesture_gap_s(span):
    """Seconds between a tool's start and end sounds."""
    ms = span.duration_s * 1000.0 if span.duration_s else None
    if ms is None:
        try:
            ms = float(span.attributes.get("duration_ms"))
        except (TypeError, ValueError):
            ms = None
    if ms is None or ms < 0:
        return 0.2
    import math
    return min(0.6, 0.12 + 0.16 * math.log10(1.0 + ms / 50.0))


def order_pairs(events):
    """Move each paired start just ahead of its end, keeping order otherwise.
    Returns (events, {call_id}) for ids with both halves in this batch."""
    starts = {_call_id(s): s for s in events
              if spans.label(s) == PAIR_START and _call_id(s)}
    ends = {_call_id(s) for s in events if spans.label(s) == PAIR_END and _call_id(s)}
    paired = set(starts) & ends     # latest start per key pairs; earlier ones play as-is
    if not paired:
        return events, paired
    out = []
    for s in events:
        cid = _call_id(s)
        if cid in paired and s is starts[cid]:
            continue
        if cid in paired and spans.label(s) == PAIR_END:
            out.append(starts[cid])
        out.append(s)
    return out, paired


class Receiver:
    """Request-independent state: config, limiter, counters, sink."""

    def __init__(self, cfg, sink, limiter=None, tracker=None, tempo=None, conductor=None):
        self.cfg = cfg
        self.sink = sink
        self.tracker = tracker      # working.WorkTracker, or None
        self.tempo = tempo          # tempo.TempoTracker, or None
        self.conductor = conductor  # conductor.Conductor, or None
        self.limiter = limiter or RateLimiter(cfg["rate_per_s"], cfg["burst"], cfg["sample"])
        self.stats = {"received": 0, "played": 0, "dropped": 0, "limited": 0, "errors": 0}
        self.port = int(cfg.get("port") or 0)
        self.recent_calls = {}   # pair key -> (MIDI pitch, time) for cross-batch answers

    def ingest(self, body, signal="traces") -> dict:
        events = (logs_from_otlp(body, self.cfg.get("log_map")) if signal == "logs"
                  else spans_from_otlp(body, self.cfg.get("span_map")))
        events, paired = order_pairs(events)
        calls = {}      # call id -> MIDI pitch its start sound played
        if events:
            self.stats["last_received"] = time.time()
        for span in events:
            self.stats["received"] += 1
            if dropped(span, self.cfg.get("drop"), self.cfg.get("keep")):
                self.stats["dropped"] += 1
                continue
            if self.tempo is not None:
                self.tempo.observe(span.time_s)
            if self.conductor is not None:
                self.conductor.observe(span)
            if self.tracker is not None:
                import working
                if spans.label(span) == working.PULSE_EVENT:
                    self.tracker.pulse(span)
                    continue
                self.tracker.observe(span)
            if not self.limiter.allow(span):
                self.stats["limited"] += 1
                continue
            try:
                key = _call_id(span)
                lab = spans.label(span)
                if key in paired and lab == PAIR_START:
                    calls[key] = self.sink(span)
                elif key in paired and lab == PAIR_END:
                    self.sink(span, extra_delay_s=gesture_gap_s(span),
                              answer_to=calls.get(key))
                elif key and lab == PAIR_START:
                    self._remember(key, self.sink(span))
                elif key and lab == PAIR_END and key in self.recent_calls:
                    pitch, _ = self.recent_calls.pop(key)
                    if pitch is None:
                        self.sink(span)
                    else:
                        self.sink(span, answer_to=pitch)
                else:
                    self.sink(span)
                self.stats["played"] += 1
            except Exception:
                self.stats["errors"] += 1
        return self.stats

    def _remember(self, key, pitch, keep_s=600.0, cap=256):
        now = time.time()
        self.recent_calls[key] = (pitch, now)
        if len(self.recent_calls) > cap:
            for k, (_, t) in list(self.recent_calls.items()):
                if now - t > keep_s or len(self.recent_calls) > cap:
                    del self.recent_calls[k]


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
            return self._send(404, {"error": "POST OTLP/JSON to /v1/traces or /v1/logs"})

        def do_OPTIONS(self):
            return self._send(403, {"error": "cross-origin requests are not allowed"})

        def do_POST(self):
            if not self._valid_host():
                return self._send(421, {"error": "invalid Host header"})
            if self.headers.get("Origin"):
                return self._send(403, {"error": "browser requests are not allowed"})
            path = urllib.parse.urlsplit(self.path).path
            signals = {"/v1/traces": "traces", "/v1/logs": "logs"}
            if path not in signals:
                return self._send(404, {"error": "only /v1/traces and /v1/logs are served"})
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
            receiver.ingest(body, signals[path])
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
            "version": stateio.STATE_VERSION,
            "pid": os.getpid(), "port": receiver.port, "updated": time.time(),
            **receiver.stats}))
    except Exception:
        pass


def _drone_on():
    """Start the active preset's drone if it has one. Returns True if running."""
    import audio, paths, preset_store, config_store, room_state
    if room_state.muted():
        return False
    p = preset_store.load(config_store.active_preset(paths.CONFIG_FILE))
    if not (p or {}).get("drone"):
        return False
    if _drone_alive():
        return True
    try: (paths.STATE_DIR / "drone.stop").unlink()
    except Exception: pass
    audio.spawn_python(str(Path(__file__).resolve().parent / "drone.py"), detached=True)
    return True


def _drone_alive():
    import audio, paths
    try:
        return audio.pid_alive(int((paths.STATE_DIR / "drone.pid").read_text().strip()))
    except Exception:
        return False


def _drone_off():
    import audio, paths
    try:
        audio.terminate_pid(int((paths.STATE_DIR / "drone.pid").read_text().strip()))
        (paths.STATE_DIR / "drone.stop").write_text("1")
    except Exception:
        pass
    audio.stop_drone()


def _nudge(gain, seconds, step=0):
    """All sessions went quiet: swell the drone (see working.py). Each later
    swell in the same quiet stretch sits a fourth lower."""
    import drone
    drone.play_nudge(gain, seconds, shift=-5 * step)


def make_conductor():
    import conductor, config_store, event, paths, tempo
    read_overlay, update_overlay = conductor.file_overlay()
    cfg = config_store.load()
    if conductor.settings(cfg)["enabled"]:
        moved = conductor.adopt_config(config_store.update, read_overlay, update_overlay)
        if moved:
            event.log(f"conductor: moved {moved} from config.json to its overlay")
    c = conductor.Conductor(
        cfg,
        load_config=config_store.load,
        read_overlay=read_overlay,
        update_overlay=update_overlay,
        read_tempo=lambda: tempo.read_live(paths.STATE_DIR / "tempo.json"),
        state_file=paths.STATE_DIR / "conductor.json",
        log=event.log)
    conductor.current = c
    return c


def _start_bed(tracker):
    """The backing bed (bed.py): one mixer thread that idles until
    config.json bed.enabled. Optional: without numpy the receiver still runs."""
    try:
        import bed
        import conductor
        import orchestra
    except Exception as e:
        print(f"bed unavailable: {e}", flush=True)
        return None

    def signals():
        o, c = orchestra.current, conductor.current
        return {"intensity": o.intensity() if o else 0.0,
                "quiet_s": o.quiet_s() if o else 0.0,
                "waiting": len(tracker.waiting),
                "tense": bool(c is not None and c.tense())}

    b = bed.Bed(signals, log=lambda msg: print(msg, flush=True))
    b.start()
    _route_notes(b)
    return b


def _route_notes(b):
    """Play the receiver's notes on the bed's mixer (notemix.py) instead of a
    process per note: one player, one clock, one limiter. Needs SoX `play`;
    config.json {"audio": {"mixer": false}} keeps the old per-note players."""
    import shutil
    import audio
    import config_store
    a = config_store.load().get("audio")
    if isinstance(a, dict) and a.get("mixer") is False:
        print("notes: one player per note (audio.mixer off)", flush=True)
        return
    if not (shutil.which("play") or os.path.exists("/opt/homebrew/bin/play")):
        print("notes: one player per note (SoX play not found)", flush=True)
        return
    b.notes_inline = True
    audio.SINK = b
    print("notes: in-process mixer", flush=True)


def serve(port=None):
    import config_store
    import event
    cfg = settings(config_store.load())
    if port:
        cfg["port"] = int(port)
    import working
    import paths as _paths_mod
    tracker = working.WorkTracker(cfg, event.play_echo, _drone_on, _drone_off,
                                  play_nudge=_nudge, drone_alive=_drone_alive,
                                  play_page=event.play_page,
                                  state_file=_paths_mod.STATE_DIR / "paging.json")
    tracker.start()
    import paths, tempo
    cond = make_conductor()
    cond.start()
    import orchestra
    orchestra.current = orchestra.Orchestra()
    _start_bed(tracker)
    receiver = Receiver(cfg, event.handle_span, tracker=tracker,
                        tempo=tempo.TempoTracker(paths.STATE_DIR / "tempo.json"),
                        conductor=cond)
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
    import paths as _paths
    _paths.startup()
    argv = list(sys.argv[1:] if argv is None else argv)
    port = None
    if "--port" in argv:
        port = argv[argv.index("--port") + 1]
    return serve(port)


if __name__ == "__main__":
    sys.exit(main())
