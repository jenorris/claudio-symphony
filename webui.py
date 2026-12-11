#!/usr/bin/env python3
"""
Claudio Symphony — local status page (pure stdlib, no deps).

One page that answers "what is playing, and why?" at a glance, plus the few
controls you need during a working day: sound on/off, volume, the backing bed
and its style, weather, and the next room. Everything else lives in the CLI.

The page reads the same state files the receiver writes (state/bed.json,
otel.json, paging.json, sessions.json, weather.json) and writes only through
config_store, so it can never disagree with what you hear.

Security: binds 127.0.0.1 only, checks the Host header, rejects foreign
Origins, and requires a per-start random cookie on every /api/ call.

Run:  python3 webui.py [--port 8788] [--open]
  or: claudio web
"""
import os, sys, json, time, secrets, urllib.parse
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import audio  # noqa: E402
import config_store  # noqa: E402
import music  # noqa: E402
import paths  # noqa: E402
import preset_store  # noqa: E402
import rooms as rooms_mod  # noqa: E402
import session_names  # noqa: E402
import stateio  # noqa: E402

STATE = paths.STATE_DIR
CONFIG = paths.CONFIG_FILE
SESSIONS_FILE = paths.SESSIONS_FILE
WEB = paths.WEB_DIR
AUTH_COOKIE = "claudio_session"
AUTH_TOKEN = secrets.token_urlsafe(32)
MAX_JSON_BODY = 16 * 1024
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
STALE_S = 10.0                       # receiver state older than this: not running
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}
STATIC = {"status.css": "text/css; charset=utf-8", "status.js": "text/javascript; charset=utf-8",
          "live.js": "text/javascript; charset=utf-8", "score.js": "text/javascript; charset=utf-8",
          "room.js": "text/javascript; charset=utf-8"}
IN_RECEIVER = False                  # True when the receiver hosts this server: the live stream works
TOKEN_FILE = STATE / "console.token"
STREAM_PING_S = 15.0


# ---------- helpers ----------

def load_json(p, default):
    return stateio.load_json(p, default)

def load_config():
    return config_store.load(CONFIG)

def update_config(mutator):
    return config_store.update(mutator, CONFIG)

def safe_child(root, relative):
    """Resolve ``relative`` below ``root`` or return None on traversal."""
    try:
        root = Path(root).resolve()
        candidate = (root / urllib.parse.unquote(str(relative))).resolve()
        candidate.relative_to(root)
        return candidate
    except (OSError, ValueError):
        return None

def preset_path(name):
    return preset_store.preset_path(name)

def load_preset(name):
    return preset_store.load(name)

def clamp(x, lo, hi):
    return max(lo, min(hi, x))


# ---------- music naming ----------

SCALE_LABELS = {
    "A_major": "major (Ionian)", "A_pent": "major pentatonic", "A_lydian": "Lydian",
    "A_lydian_pent": "Lydian pentatonic", "A_dorian": "Dorian", "A_aeolian": "natural minor (Aeolian)",
    "A_in_sen": "in-sen", "A_phrygian": "Phrygian", "A_yo": "yo", "A_minor_pent": "minor pentatonic",
    "A_hijaz": "Hijaz (Phrygian dominant)",
}

note_name = music.note_name
chord_name = music.chord_name



# ---------- the status document ----------

def label_in_key(label, offset, key_pc):
    """A chord label written in A ("F#m") -> its name in the room's key."""
    if label not in music.CHORDS:
        return str(label)
    pcs, root = music.CHORDS[label]
    return chord_name([(root + offset) % 12, [(p + offset) % 12 for p in pcs]], key_pc)


def key_mode(prog, scale):
    """What to call the key: the chord cycle's mode while chords play (they
    outrank a scale override), else the scale's name."""
    if prog.get("enabled") and prog.get("steps"):
        steps = prog["steps"]
        return "minor" if "Am" in steps and "A" not in steps else "major"
    return SCALE_LABELS.get(scale, scale) if scale else None


def _age(ts, now):
    try:
        return round(now - float(ts), 1)
    except (TypeError, ValueError):
        return None

def sessions_list(now, waiting):
    doc = load_json(SESSIONS_FILE, {}) or {}
    ttl = config_store.session_ttl_s(load_config())
    out = []
    for sid, rec in (doc.get("active") or {}).items():
        seen = float(rec.get("last_seen", 0) or 0)
        if now - seen > ttl or rec.get("ended"):
            continue
        seat = rec.get("room_seat") or {}
        cwd = rec.get("cwd") or ""
        w = waiting.get(sid)
        out.append({
            "name": session_names.slug(sid),
            "project": cwd.rstrip("/").split("/")[-1] if cwd else None,
            "preset": rec.get("preset_resolved"),
            "role": seat.get("role"),
            "quiet_s": round(now - seen, 1),
            "waiting": ({"reason": w.get("reason"), "for_s": _age(w.get("since"), now),
                         "pages": w.get("pages", 0)} if w else None),
        })
    out.sort(key=lambda s: (s["waiting"] is None, s["quiet_s"]))
    return out

def status():
    import bed as bed_mod
    import weather as wx
    now = time.time()
    cfg = load_config()
    otel = load_json(STATE / "otel.json", {}) or {}
    bed = load_json(STATE / "bed.json", {}) or {}
    room = load_json(STATE / "conductor-room.json", {}) or {}
    paging = load_json(STATE / "paging.json", {}) or {}
    wxs = load_json(STATE / "weather.json", {}) or {}
    sessions_doc = load_json(SESSIONS_FILE, {}) or {}

    receiver_age = _age(otel.get("updated"), now)
    running = receiver_age is not None and receiver_age < STALE_S
    import conductor
    import room_state
    offset = conductor.fold_offset(room_state.root_offset(cfg))
    key_pc = (9 + offset) % 12
    scale = room.get("scale_override")
    prog = room.get("progression") or {}
    bed_cfg = bed_mod.settings(cfg)
    bed_fresh = running and _age(bed.get("updated"), now) is not None and _age(bed.get("updated"), now) < STALE_S
    deck = max(bed.get("decks") or [{}], key=lambda d: d.get("weight", 0)) if bed.get("decks") else {}
    song = bed.get("song") or {}
    waiting = {w.get("session"): w for w in (paging.get("waiting") or []) if isinstance(w, dict)}
    obs = wxs.get("obs") or {}
    room_doc = sessions_doc.get("room") or {}

    return {
        "version": 1,
        "now": now,
        "sound": {"on": not bool(cfg.get("muted")), "volume": float(cfg.get("master_gain", 0.5))},
        "receiver": {"running": running, "port": otel.get("port"),
                     "received": otel.get("received", 0), "played": otel.get("played", 0),
                     "last_span_s": _age(otel.get("last_received"), now)},
        "key": {"tonic": note_name(key_pc, key_pc), "scale": key_mode(prog, scale)},
        "progression": ([label_in_key(x, offset, key_pc) for x in prog.get("steps") or []]
                        if prog.get("enabled") else []),
        "bed": {
            "enabled": bed_cfg["enabled"], "style": bed_cfg["style"], "styles": list(bed_mod.STYLES),
            "playing": bool(bed.get("playing")) and bed_fresh,
            "part": deck.get("part"), "deck_style": deck.get("style"), "bpm": deck.get("bpm"),
            "chord": chord_name(bed.get("chord"), key_pc),
            "bar": song.get("bar"), "bars": song.get("bars"), "section": song.get("section"),
            "form": [" ".join(label_in_key(x, offset, key_pc) for x in str(sec).split())
                     for sec in song.get("sections") or []],
            "instruments": "SoundFont" if bed.get("soundfont") else "built-in synth",
            "focus": bool((bed.get("focus") or {}).get("focus")),
        },
        "weather": {"enabled": wx.settings(cfg)["enabled"],
                    "now": (wx.describe(obs.get("weather_code")) if obs else None),
                    "temp_c": obs.get("temperature_2m")},
        "room": {"family": room_doc.get("family"), "part": room_doc.get("part")},
        "sessions": sessions_list(now, waiting),
        "waiting": len(waiting),
    }


# ---------- controls ----------

def _set_bed(values):
    return update_config(lambda c: c.setdefault("bed", {}).update(values))

def act(path, b):
    """Apply one control. Returns the response body, or raises KeyError/ValueError."""
    if path == "/api/sound":
        on = bool(b["on"])
        update_config(lambda c: c.update(muted=not on))
        if not on:
            audio.stop_all()                 # silence tails already playing, as `claudio off` does
        return {"ok": True}
    if path == "/api/volume":
        v = round(clamp(float(b["volume"]), 0.0, 1.0), 3)
        update_config(lambda c: c.update(master_gain=v))
        return {"ok": True}
    if path == "/api/bed":
        import bed as bed_mod
        values = {}
        if "enabled" in b:
            values["enabled"] = bool(b["enabled"])
        if "style" in b:
            if b["style"] not in bed_mod.STYLES:
                raise ValueError("unknown style")
            values["style"] = b["style"]
        if not values:
            raise ValueError("nothing to change")
        _set_bed(values)
        return {"ok": True}
    if path == "/api/weather":
        on = bool(b["enabled"])
        update_config(lambda c: c.setdefault("weather", {}).update(enabled=on))
        return {"ok": True}
    if path == "/api/room/next":
        out = {}
        def mutate(doc):
            out["family"] = rooms_mod.next_room(
                doc, rooms_mod.load(), preset_store.list_names(), time.time(),
                config_store.session_ttl_s(load_config()))
        stateio.update_json(SESSIONS_FILE, {"active": {}}, mutate)
        return {"ok": bool(out.get("family")), "family": out.get("family")}
    return None


# ---------- HTTP ----------

class HTTPInputError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Handler(BaseHTTPRequestHandler):
    server_version = "Claudio/1"
    def log_message(self, *a): pass

    def _send(self, code, body, ctype="application/json", set_cookie=False):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        if set_cookie:
            self.send_header("Set-Cookie", f"{AUTH_COOKIE}={AUTH_TOKEN}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype, set_cookie=False):
        try:
            data = Path(path).read_bytes()
        except OSError:
            return self._send(404, {"error": "not found"})
        return self._send(200, data, ctype, set_cookie=set_cookie)

    def _json_body(self):
        ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            raise HTTPInputError(415, "Content-Type must be application/json")
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            raise HTTPInputError(400, "invalid Content-Length")
        if n < 0 or n > MAX_JSON_BODY:
            raise HTTPInputError(413, "request body too large")
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except (UnicodeDecodeError, ValueError):
            raise HTTPInputError(400, "invalid JSON")
        if not isinstance(body, dict):
            raise HTTPInputError(400, "JSON body must be an object")
        return body

    def _valid_host(self):
        try:
            parsed = urllib.parse.urlsplit("//" + self.headers.get("Host", ""))
            return parsed.hostname in LOOPBACK_HOSTS and (parsed.port or 80) == self.server.server_port
        except ValueError:
            return False

    def _path(self):
        """The request path, with the versioned /api/v1/ prefix folded onto /api/."""
        path = urllib.parse.urlparse(self.path).path
        return "/api/" + path[len("/api/v1/"):] if path.startswith("/api/v1/") else path

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), AUTH_TOKEN):
            return True
        try:
            value = SimpleCookie(self.headers.get("Cookie", "")).get(AUTH_COOKIE)
            return value is not None and secrets.compare_digest(value.value, AUTH_TOKEN)
        except Exception:
            return False

    def _origin_allowed(self):
        raw = self.headers.get("Origin")
        if not raw:
            return True     # non-browser clients still need the unguessable cookie
        try:
            origin = urllib.parse.urlsplit(raw)
            return (origin.scheme == "http" and origin.hostname in LOOPBACK_HOSTS
                    and (origin.port or 80) == self.server.server_port)
        except ValueError:
            return False

    def do_OPTIONS(self):
        return self._send(403, {"error": "cross-origin requests are not allowed"})

    def do_GET(self):
        path = self._path()
        if not self._valid_host():
            return self._send(421, {"error": "invalid Host header"})
        if path in ("/", "/index.html"):
            return self._file(WEB / "status.html", "text/html; charset=utf-8", set_cookie=True)
        if path.startswith("/static/"):
            name = urllib.parse.unquote(path[len("/static/"):])
            f = safe_child(WEB, name)
            if f is None or name not in STATIC:
                return self._send(404, {"error": "not found"})
            return self._file(f, STATIC[name])
        if path.startswith("/api/"):
            if not self._authorized():
                return self._send(403, {"error": "authorization required"})
            if path == "/api/status":
                try:
                    return self._send(200, status() | {"live": IN_RECEIVER})
                except Exception:
                    return self._send(500, {"error": "could not read state"})
            if path == "/api/song":
                return self._send(200, song_now())
            if path == "/api/stream":
                if not IN_RECEIVER:
                    return self._send(503, {"error": "the live stream runs in the receiver: claudio otel start"})
                return self._stream()
        return self._send(404, {"error": "not found"})

    def _stream(self):
        """Server-sent events from live.BUS until the client goes away. Opens
        with `hello` (server time and the current song and wait list), then
        every event as `event: <kind>` / `data: <json>`, with a ping comment
        when idle so proxies and the browser keep the connection."""
        import live
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        seq = live.BUS.last
        try:
            last_id = int(self.headers.get("Last-Event-ID") or 0)
            if 0 < last_id <= seq:
                seq = last_id
        except ValueError:
            pass

        def send(kind, data, eid=None):
            msg = (f"id: {eid}\n" if eid else "") + f"event: {kind}\ndata: {json.dumps(data)}\n\n"
            self.wfile.write(msg.encode())
            self.wfile.flush()
        try:
            wait = live.BUS.latest.get("wait")
            send("hello", {"now": time.time(), "song": song_now(),
                           "waiting": wait["waiting"] if wait else []})
            while True:
                events = live.BUS.since(seq, timeout=STREAM_PING_S)
                if not events:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                for ev in events:
                    seq = ev["seq"]
                    send(ev["kind"], {k: v for k, v in ev.items() if k not in ("seq", "kind")}, seq)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_POST(self):
        path = self._path()
        if not self._valid_host():
            return self._send(421, {"error": "invalid Host header"})
        if not self._authorized():
            return self._send(403, {"error": "authorization required"})
        if not self._origin_allowed():
            return self._send(403, {"error": "cross-origin request rejected"})
        try:
            b = self._json_body()
        except HTTPInputError as e:
            return self._send(e.status, {"error": e.message})
        try:
            out = act(path, b)
        except KeyError as e:
            return self._send(400, {"error": f"missing {e}"})
        except (TypeError, ValueError) as e:
            return self._send(400, {"error": str(e) or "bad value"})
        except Exception:
            return self._send(500, {"error": "could not apply the change"})
        if out is None:
            return self._send(404, {"error": "not found"})
        return self._send(200, out)


def song_now():
    """The bed's song as the score view draws it, or {"playing": False}."""
    try:
        import bed
        b = bed.current
        if IN_RECEIVER and b is not None:
            return b.song_snapshot()
    except Exception:
        pass
    return {"playing": False}


class _Server(ThreadingHTTPServer):
    daemon_threads = True            # streams end with the receiver


def serve_in_receiver(port=8788, log=print):
    """Host the console inside the receiver, so the live stream sees the
    mixer. Writes the per-start bearer token to TOKEN_FILE (mode 600) for
    non-browser clients. Retries the port every 30 s if something holds it."""
    import threading
    global IN_RECEIVER
    IN_RECEIVER = True
    try:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(AUTH_TOKEN)
    except OSError as e:
        log(f"console: cannot write token: {e}")

    def run():
        while True:
            try:
                srv = _Server(("127.0.0.1", int(port)), Handler)
            except OSError as e:
                log(f"console: port {port} busy ({e.strerror}); retrying in 30 s")
                time.sleep(30)
                continue
            log(f"console on http://127.0.0.1:{srv.server_port}/")
            srv.serve_forever()
    t = threading.Thread(target=run, name="claudio-console", daemon=True)
    t.start()
    return t


def main():
    paths.startup()
    port, do_open = 8788, False
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--port" and i + 1 < len(args):
            port = int(args[i + 1])
        if a == "--open":
            do_open = True
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"Claudio status → {url}  (Ctrl-C to stop)")
    if do_open:
        audio.open_url(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
