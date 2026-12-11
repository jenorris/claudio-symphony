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

Paging, independent of the mode: a session that is waiting on you (a
permission prompt, a notification, or the agent asking a question) pages
after `page_first_s`: a short rising figure that ends open, like a question.
Pages repeat with gaps growing by `page_growth` up to `page_max_gap_s`, each a
little more insistent, until the session does anything else or
`page_give_up_s` passes. With several sessions waiting, one page covers them
(an extra note says "more than one"). `page_first_s` 0 turns paging off.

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
# Tools that stop and ask you something: their start means "waiting on you".
ASK_TOOLS = frozenset({"AskUserQuestion", "ExitPlanMode"})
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
    "page_first_s": 20.0,    # waiting on you this long: the first page (0 = off)
    "page_growth": 1.5,      # each later gap is this much longer...
    "page_max_gap_s": 120.0, # ...up to this
    "page_gain": 0.8,        # first page, relative to a normal alert
    "page_rise": 1.08,       # each later page is this much louder...
    "page_max_gain": 1.1,    # ...up to this
    "page_spacing_s": 6.0,   # never two pages closer than this, room-wide
    "page_give_up_s": 1800.0,  # still waiting after this long: stop paging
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


class _Wait:
    __slots__ = ("span", "since", "next_at", "gap", "gain", "pages")

    def __init__(self, span, now, s):
        self.span = span
        self.since = now
        self.gap = s["page_first_s"]
        self.next_at = now + self.gap
        self.gain = s["page_gain"]
        self.pages = 0


def waits_on_you(span):
    """True when this event means the session is waiting for the operator."""
    label = spans.label(span)
    return label in PAUSE_EVENTS or (label == "PreToolUse" and span.tool in ASK_TOOLS)


class WorkTracker:
    """Thread-safe. observe() from the receiver, tick() from a timer thread."""

    def __init__(self, cfg, play_echo, drone_on=None, drone_off=None, clock=time.time,
                 play_nudge=None, drone_alive=None, play_page=None, state_file=None):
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
        self.play_page = play_page or (lambda span, gain, waiting: None)
        self.waiting: dict[str, _Wait] = {}
        self.state_file = state_file        # where waiting() is published (None: not at all)
        self._published = None
        self.last_page = 0.0
        self.pages = 0
        self.lock = threading.Lock()
        self.drone_running = False
        self.idle_since = clock()
        self.echoes = 0

    @property
    def mode(self):
        return self.s["mode"]

    def _note_waiting(self, span, sid, label, now):
        """Start or clear this session's wait (call under the lock)."""
        if waits_on_you(span):
            if sid not in self.waiting and self.s["page_first_s"] > 0:
                self.waiting[sid] = _Wait(span, now, self.s)
        elif label not in REFRESH_ONLY:
            self.waiting.pop(sid, None)

    def observe(self, span):
        sid = span.session
        if not sid:
            return
        label = spans.label(span)
        now = self.clock()
        with self.lock:
            self._note_waiting(span, sid, label, now)
        if self.mode == "off":
            return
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
        a full first gap again. Ignored for idle sessions. A working session
        is not waiting on you, so its page stops."""
        with self.lock:
            self.waiting.pop(span.session, None)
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

    def _due_page(self, now):
        """(span, gain, waiting count) for a page due now, or None. One page
        covers every waiting session; the oldest wait's schedule drives it."""
        with self.lock:
            for sid, w in list(self.waiting.items()):
                if now - w.since >= self.s["page_give_up_s"]:
                    del self.waiting[sid]
            if not self.waiting or now - self.last_page < self.s["page_spacing_s"]:
                return None
            w = min(self.waiting.values(), key=lambda x: x.next_at)
            if now < w.next_at:
                return None
            page = (w.span, w.gain, len(self.waiting))
            w.pages += 1
            w.gap = min(self.s["page_max_gap_s"], w.gap * self.s["page_growth"])
            w.next_at = now + w.gap
            w.gain = min(self.s["page_max_gain"], w.gain * self.s["page_rise"])
            for other in self.waiting.values():      # the page covered them too
                if other is not w and other.next_at <= now + self.s["page_spacing_s"]:
                    other.next_at = w.next_at
            self.last_page = now
            return page

    def waiting_now(self):
        """Who waits on you, oldest first: [{session, reason, since, pages}].
        `reason` is the event (PermissionRequest, Notification) or the tool
        that asked (AskUserQuestion, ExitPlanMode)."""
        with self.lock:
            out = []
            for sid, w in sorted(self.waiting.items(), key=lambda kv: kv[1].since):
                label = spans.label(w.span)
                out.append({"session": sid, "reason": w.span.tool if label == "PreToolUse" else label,
                            "since": round(w.since, 1), "pages": w.pages})
            return out

    def publish(self):
        """Write the waiting list to state_file when it changed."""
        if self.state_file is None:
            return
        now_list = self.waiting_now()
        if now_list == self._published:
            return
        try:
            import stateio
            stateio.save_json(self.state_file, {"version": stateio.STATE_VERSION, "updated": self.clock(),
                                                "waiting": now_list}, indent=None, newline=False)
            self._published = now_list
        except Exception:
            pass

    def tick(self):
        now = self.clock()
        self.publish()
        page = self._due_page(now)
        if page:
            try:
                self.play_page(*page)
                self.pages += 1
            except Exception:
                pass
        if self.mode == "off":
            return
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
