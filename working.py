#!/usr/bin/env python3
"""Sound for ongoing effort.

OTLP only delivers finished spans, so a long model turn or tool run is silent
until it ends. This module infers a "working" state per session from the
lifecycle events the receiver already sees (a turn starts on any activity and
ends on Stop/SessionEnd; a permission prompt or notification pauses it because
the agent is waiting on you) and fills quiet stretches:

- "echo":  replay the session's last sound, quieter each time, with growing gaps.
- "drone": hold the active preset's drone bed while any session is working.
- "both":  echo and drone.
- "off":   nothing.

Independently of the mode (except "off"), when every session has gone quiet for
`nudge_after_s`, the drone bed swells once from silence to `nudge_gain` and
back over `nudge_s` seconds: a nudge to get back to work, not a bed that
lingers. If the quiet goes on, it builds: up to `nudge_repeats` more swells,
each gap `nudge_growth` times longer, each a fourth lower and quieter. It
re-arms only when a session becomes busy again. 0 turns it off.

Config (config.json, under "otel"): {"working": {"mode": "echo", ...}}; see
DEFAULTS for the knobs.
"""
from __future__ import annotations

import threading
import time

import spans

# log_map target meaning "the agent is mid-turn" (e.g. Claude Code's api_request
# log event). It plays no sound of its own: it echoes a busy session right away.
PULSE_EVENT = "Working"
END_EVENTS = frozenset({"Stop", "SessionEnd"})
PAUSE_EVENTS = frozenset({"PermissionRequest", "Notification"})
# Can arrive after the turn's Stop (batched export), so they may extend a busy
# turn but never start one.
REFRESH_ONLY = frozenset({"SubagentStop", "PreCompact", "PostCompact", "SessionStart"})
# Only tool sounds are echoed; other events keep a session busy silently.
ECHO_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure"})
MODES = ("echo", "drone", "both", "off")

DEFAULTS = {
    "mode": "echo",
    "first_gap_s": 8.0,      # quiet this long before the first echo
    "gap_growth": 1.6,       # each later gap is this much longer...
    "max_gap_s": 45.0,       # ...up to this
    "echo_gain": 0.35,       # first echo, relative to a normal event
    "echo_decay": 0.8,       # each later echo is this much quieter...
    "min_gain": 0.06,        # ...down to this
    "give_up_s": 300.0,      # quiet this long: assume the turn died, stop
    "drone_linger_s": 10.0,  # keep the drone this long after the last session idles
    "nudge_after_s": 180.0,  # all sessions quiet this long: one drone swell (0 = off)
    "nudge_gain": 0.1,       # peak gain of the swell
    "nudge_s": 12.0,         # swell length, silence -> peak -> silence
    "nudge_repeats": 2.0,    # further swells if the quiet goes on
    "nudge_growth": 2.0,     # each wait is this much longer than the last
}


def settings(cfg):
    out = dict(DEFAULTS)
    w = (cfg or {}).get("working") or {}
    if isinstance(w, dict):
        for k, v in w.items():
            if k == "mode":
                if v in MODES:
                    out["mode"] = v
            elif k in DEFAULTS:
                try:
                    out[k] = float(v)
                except (TypeError, ValueError):
                    pass
    return out


class _Busy:
    __slots__ = ("span", "last", "next_at", "gap", "gain")

    def __init__(self, span, now, s):
        self.span = span
        self.last = now
        self.gap = s["first_gap_s"]
        self.next_at = now + self.gap
        self.gain = s["echo_gain"]


class WorkTracker:
    """Thread-safe. observe() from the receiver, tick() from a timer thread."""

    def __init__(self, cfg, play_echo, drone_on=None, drone_off=None, clock=time.time,
                 play_nudge=None, drone_alive=None):
        self.s = settings(cfg)
        self.play_echo = play_echo          # (span, gain) -> None
        self.drone_on = drone_on or (lambda: None)
        self.drone_off = drone_off or (lambda: None)
        # The drone exits on its own (mute, preset change, idle). Without this
        # check the tracker would think it still runs and never restart it.
        self.drone_alive = drone_alive or (lambda: True)
        self.play_nudge = play_nudge or (lambda gain, seconds, step: None)
        self.nudge_armed = False            # set by activity, spent by the swells
        self.nudge_step = 0                 # swells played this quiet stretch
        self.nudge_due = 0.0                # idle seconds at which the next one plays
        self.nudges = 0
        self.clock = clock
        self.busy: dict[str, _Busy] = {}
        self.lock = threading.Lock()
        self.drone_running = False
        self.idle_since = clock()
        self.echoes = 0

    @property
    def mode(self):
        return self.s["mode"]

    def observe(self, span):
        if self.mode == "off":
            return
        sid = span.session
        if not sid:
            return
        label = spans.label(span)
        now = self.clock()
        with self.lock:
            if label in END_EVENTS or label in PAUSE_EVENTS:
                self.busy.pop(sid, None)
            elif label in REFRESH_ONLY and sid not in self.busy:
                pass
            else:
                prior = self.busy.get(sid)
                echo = span if label in ECHO_EVENTS else (prior.span if prior else None)
                self.busy[sid] = _Busy(echo, now, self.s)
                self.nudge_armed = True
                self.nudge_step = 0
                self.nudge_due = self.s["nudge_after_s"]
            if not self.busy:
                self.idle_since = now

    def pulse(self, span):
        """Proof of ongoing work: echo now if the session is busy, then wait
        a full first gap again. Ignored for idle sessions."""
        if self.mode not in ("echo", "both"):
            return
        now = self.clock()
        with self.lock:
            b = self.busy.get(span.session)
            if b is None:
                return
            b.last = now
            gain = b.gain
            b.gain = max(self.s["min_gain"], b.gain * self.s["echo_decay"])
            b.gap = self.s["first_gap_s"]
            b.next_at = now + b.gap
            last = b.span
        if last is None:
            return
        try:
            self.play_echo(last, gain)
            self.echoes += 1
        except Exception:
            pass

    def tick(self):
        if self.mode == "off":
            return
        now = self.clock()
        due = []
        with self.lock:
            for sid, b in list(self.busy.items()):
                if now - b.last >= self.s["give_up_s"]:
                    del self.busy[sid]
                    if not self.busy:
                        self.idle_since = now
                    continue
                if now >= b.next_at:
                    if b.span is not None:
                        due.append((b.span, b.gain))
                    b.gap = min(self.s["max_gap_s"], b.gap * self.s["gap_growth"])
                    b.next_at = now + b.gap
                    b.gain = max(self.s["min_gain"], b.gain * self.s["echo_decay"])
            any_busy = bool(self.busy)
            idle_for = 0.0 if any_busy else now - self.idle_since
            nudge = (not any_busy and self.nudge_armed
                     and self.s["nudge_after_s"] > 0
                     and idle_for >= self.nudge_due)
            if nudge:
                step = self.nudge_step
                wait = self.s["nudge_after_s"] * self.s["nudge_growth"] ** (step + 1)
                self.nudge_step += 1
                self.nudge_due = idle_for + wait
                if self.nudge_step > int(self.s["nudge_repeats"]):
                    self.nudge_armed = False
        if self.mode in ("echo", "both"):
            for span, gain in due:
                try:
                    self.play_echo(span, gain)
                    self.echoes += 1
                except Exception:
                    pass
        if self.mode in ("drone", "both"):
            if self.drone_running and not self.drone_alive():
                self.drone_running = False
            if any_busy and not self.drone_running:
                self.drone_running = bool(self.drone_on())
            elif not any_busy and self.drone_running and idle_for >= self.s["drone_linger_s"]:
                self.drone_off()
                self.drone_running = False
        if nudge:
            try:
                self.play_nudge(self.s["nudge_gain"] * 0.8 ** step, self.s["nudge_s"], step)
                self.nudges += 1
            except Exception:
                pass

    def start(self, interval=1.0):
        def loop():
            while True:
                time.sleep(interval)
                try:
                    self.tick()
                except Exception:
                    pass
        t = threading.Thread(target=loop, name="claudio-working", daemon=True)
        t.start()
        return t
