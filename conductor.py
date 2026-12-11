#!/usr/bin/env python3
"""The conductor: lets the music follow the work so nobody has to drive it.

Fast layer, per event (in memory, read by event.py while it picks a pitch):
- Tool motifs: each common tool owns its own three-note shape over the scale
  (pentatonic under chords). Repeat calls walk the shape and sequence it, so
  a workflow such as Read, Read, Edit, Bash is a phrase you learn to hear.
- Turn cadences: a prompt opens on the chord root; a turn ends home on the
  tonic, or on the fifth (a half cadence) while things are going wrong.
- Outcome harmony: failures raise `tension`; successes and time let it fall.
  While tension is high the room holds the dominant (V); when it falls, the
  room lands on the tonic for one chord and the progression restarts there.
- Loudness: common events are soft and rare ones loud, and a crowded room
  plays its tool events softer.

Slow layer, per section (written to the overlay, room_state.OVERLAY_FILE):
a section starts when work returns after a quiet spell, at a calm turn end
after a long active stretch, or at a calm turn end once the day part turns,
so sections are tens of minutes long. Each one picks a mood, moves the key
around a home orbit (I, V, I, IV; the relative minor when dark), and picks a
progression or, every `modal_every` sections, a scale, from the day part's
material (daypart.py) unless the mood is dark. The day part also leans the
motifs' register and stretches or tightens chord length. Sections never reseat sessions, and an empty room keeps its family
(rooms.allocate). Each session walks the tool motifs from its own scale
degree, so back-to-back sessions on one instrument still sound distinct. Continuously: chord length follows the live tempo only
when there is a real groove, and the beat grid changes with hysteresis.

Every decision is a row in a rule table: a named signal test and the move it
makes. `decide()` evaluates a table against a plain dict of signals, so the
rules can be read, tested and ported without the sample engine or any files.

The conductor writes only its own overlay. A key the user sets in
config.json is held and wins over the overlay (see room_state.effective).

Config (config.json "conductor"): {"enabled": true, ...}; see DEFAULTS.
Turning it off freezes the overlay where it is; the dominant hold stops.
"""
from __future__ import annotations

import json
import math
import threading
import time
import zlib

import daypart
import music
import room_state
import spans
import stateio

DEFAULTS = {
    "enabled": True,
    "return_after_s": 180.0,   # quiet this long, then activity: maybe a new section
    "section_min_s": 600.0,    # a section lasts at least this long (wall clock)
    "section_active_s": 1200.0,  # active time before a calm turn end starts a section
    "modal_every": 3,          # every Nth section: scale only, no chords
    "bars": 4,                 # chord length in bars of 4 beats at the live tempo
    "fail_tension": 0.3,       # tension added by a failure
    "ok_relief": 0.05,         # tension removed by a success
    "half_life_s": 90.0,       # tension halves this fast on its own
    "tense_at": 0.5,           # tension at or above this sits on the dominant
}

ACTIVE_GAP_CAP_S = 180.0    # a longer gap counts this much toward active time
LIVE_SESSION_S = 600.0      # a session seen this recently is live
GROOVE_ON, GROOVE_OFF = 0.45, 0.30   # hysteresis band for tempo-following
GRID_DWELL_S = 60.0         # the grid holds at least this long
CALM_SETTLE_S = 30.0        # groove below GROOVE_OFF this long: chords settle
SETTLED_STEP_S = 12.0
STEP_APPLY_WINDOW_S = 3.0   # a new chord length starts at a chord boundary

# Moods choose material. Bright when the work flows, dark under failures.
PROGRESSIONS = {
    "bright": ["pop", "doo_wop", "canon"],
    "neutral": ["lofi", "pop", "doo_wop"],
    "dark": ["andalusian"],              # minor material: dark means the minor, not a darker major
}
SCALES = {
    "bright": ["A_major", "A_lydian"],
    "neutral": ["A_pent", "A_yo", "A_dorian"],
    "dark": ["A_aeolian", "A_dorian", "A_minor_pent"],
}
PENTATONIC = ("A_pent", "A_yo", "A_minor_pent")   # safe under stacked seats
KEY_ORBIT = (0, -5, 0, 5)   # root_offset per section: I, V, I, IV (off A)
DARK_KEY = 0                # dark stays on A and turns to A minor (the Andalusian)
TONIC, TONIC_PC, FIFTH_PC = "A", 9, 4   # samples are picked in A; offsets shift after
DOMINANT = "E"              # V of A; root_offset transposes it with the room
MOTIF_SHAPES = [(0, 1, 2), (2, 1, 0), (0, 2, 1), (0, -1, 1),
                (0, 2, 4), (0, 1, -1), (0, -2, -1), (0, 1, 3)]
TOOL_SHAPES = {             # common tools get distinct shapes; others hash
    "Shell": 0, "Bash": 0, "Read": 1, "Edit": 2, "Write": 3, "MultiEdit": 3,
    "Grep": 4, "Glob": 5, "Agent": 6, "Task": 6, "WebFetch": 7, "WebSearch": 7,
}
MOTIF_DEGREES = 5           # a session's motifs start 0..4 pool steps up
MOTIF_RESET_S = 30.0        # a tool's motif restarts after this long unused
FAIL_SLOTS = frozenset({"PostToolUseFailure"})
OK_SLOTS = frozenset({"PostToolUse"})
TOOL_SLOTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure"})

current = None              # the receiver's Conductor, or None in other processes


def settings(cfg):
    out = dict(DEFAULTS)
    c = (cfg or {}).get("conductor") or {}
    if isinstance(c, dict):
        for k, v in c.items():
            if k not in DEFAULTS:
                continue
            try:
                out[k] = bool(v) if k == "enabled" else type(DEFAULTS[k])(v)
            except (TypeError, ValueError):
                pass
    return out


def fifth_move(offset, up=True):
    """Root offset a fifth up (or a fourth up = fifth down), kept in -6..+5."""
    return ((int(offset) + (7 if up else 5) + 6) % 12) - 6


def fold_offset(semitones):
    """Same pitch class, kept in -6..+5, so stacked key and seat offsets never
    stretch a sample by more than a tritone."""
    return ((int(semitones) + 6) % 12) - 6


def _pick(options, avoid, seed):
    choices = [o for o in options if o != avoid] or list(options)
    return choices[seed % len(choices)]


def chord_step_s(bpm, bars):
    return round(max(4.0, min(24.0, bars * 4 * 60.0 / float(bpm))), 1)


def nearest_step(step_s, current_s):
    """The octave of `step_s` (x1, x2, /2) closest to the current chord length,
    so a tempo estimate that jumps an octave does not halve or double chords."""
    options = [round(max(4.0, min(24.0, v)), 1) for v in (step_s, step_s * 2, step_s / 2)]
    cur = max(1e-6, float(current_s or SETTLED_STEP_S))
    return min(options, key=lambda v: (abs(math.log(v / cur)), v))


def scales_for(mood, live_sessions, options=None):
    """Modal material: with two or more sessions playing at once, only
    pentatonic scales stay consonant when their lines stack."""
    options = options or SCALES[mood]
    if live_sessions >= 2:
        options = [n for n in options if n in PENTATONIC] or ["A_pent"]
    return options


# ---------- the rule tables (pure: signals in, moves out) ----------
#
# Each row: (name, when(signals) -> bool, then(signals) -> moves dict).

EVENT_RULES = [         # per event, first match: how the melody is steered
    ("a prompt opens on the chord root",
     lambda s: s["slot"] == "UserPromptSubmit",
     lambda s: {"steer": ("cadence", "open")}),
    ("a turn ends on the fifth while things are going wrong",
     lambda s: s["slot"] == "Stop" and s["tense"],
     lambda s: {"steer": ("cadence", "half")}),
    ("a turn ends home on the tonic",
     lambda s: s["slot"] == "Stop",
     lambda s: {"steer": ("cadence", "home")}),
    ("each tool walks its own motif",
     lambda s: s["slot"] == "PreToolUse" and bool(s["tool"]),
     lambda s: {"steer": ("motif", s["tool"], s["motif_step"], s.get("motif_degree", 0),
                          s.get("register", 0))}),
]

HARMONY_RULES = [       # continuously, first match: a chord to hold
    ("trouble holds the dominant until the work resolves",
     lambda s: s["tense"],
     lambda s: {"chord_override": DOMINANT}),
    ("when it resolves, the room lands on the tonic for one chord",
     lambda s: s["releasing"],
     lambda s: {"chord_override": TONIC}),
]

SECTION_TRIGGER_RULES = [   # per event, first match: does a new section start?
    ("work returns after a quiet spell",
     lambda s: s["quiet_s"] >= s["return_after_s"] and s["section_age_s"] >= s["section_min_s"],
     lambda s: {"section": True}),
    ("the day part turns at a calm turn end",
     lambda s: s["slot"] == "Stop" and not s["tense"] and s.get("part_changed", False),
     lambda s: {"section": True}),
    ("a long stretch ends at a calm turn end",
     lambda s: s["slot"] == "Stop" and not s["tense"]
     and s["section_active_s"] >= s["section_active_min_s"],
     lambda s: {"section": True}),
]

MOOD_RULES = [          # per section, first match: the section's mood
    ("failures make it dark", lambda s: s["tension"] >= 0.4, lambda s: {"mood": "dark"}),
    ("a clean stretch makes it bright",
     lambda s: s["tension"] < 0.1 and s["failures"] == 0, lambda s: {"mood": "bright"}),
    ("otherwise neutral", lambda s: True, lambda s: {"mood": "neutral"}),
]

SECTION_RULES = [       # per section, all matches: how the room changes
    ("the key orbits home: I, V, I, IV",
     lambda s: s["mood"] != "dark",
     lambda s: {"root_offset": KEY_ORBIT[s["section"] % len(KEY_ORBIT)]}),
    ("a dark section turns to the minor on the same tonic",
     lambda s: s["mood"] == "dark",
     lambda s: {"root_offset": DARK_KEY}),
    ("every Nth section drops the chords for a scale",
     lambda s: s["modal"],
     lambda s: {"progression_enabled": False,
                "scale": _pick(scales_for(s["mood"], s["live_sessions"], s.get("scales")),
                               s["scale"], s["section"])}),
    ("other sections pick a progression for the mood",
     lambda s: not s["modal"],
     lambda s: {"progression_enabled": True,
                "preset": _pick(s.get("progressions") or PROGRESSIONS[s["mood"]],
                                s["progression"], s["section"])}),
]

TEMPO_RULES = [         # each tick, all matches
    ("chords follow the tempo only when there is a groove",
     lambda s: bool(s.get("bpm")) and s["groove"] >= GROOVE_ON,
     lambda s: {"step_s": nearest_step(chord_step_s(s["bpm"], s["bars"])
                                       * s.get("chord_scale", 1.0), s["step_s"])}),
    ("without a groove, chords settle at 12 s (stretched by the day part)",
     lambda s: s["calm_s"] >= CALM_SETTLE_S,
     lambda s: {"step_s": round(max(4.0, min(24.0, SETTLED_STEP_S * s.get("chord_scale", 1.0))), 1)}),
    ("a steady groove tightens the grid to eighths",
     lambda s: s["groove"] >= GROOVE_ON and s["grid_age_s"] >= GRID_DWELL_S,
     lambda s: {"grid": 0.5}),
    ("a ragged groove loosens the grid to quarters",
     lambda s: s["groove"] <= GROOVE_OFF and s["grid_age_s"] >= GRID_DWELL_S,
     lambda s: {"grid": 1.0}),
]

LOUDNESS_RULES = [      # per event, first match: level relative to the voice
    ("tool starts are the softest: they are the commonest",
     lambda s: s["event"] == "PreToolUse", lambda s: {"gain": 0.7}),
    ("tool ends and subagent ends sit in the middle",
     lambda s: s["event"] in ("PostToolUse", "PostToolUseFailure", "SubagentStop"),
     lambda s: {"gain": 0.8}),
    ("the agent asking for you is the loudest",
     lambda s: s["event"] in ("Notification", "PermissionRequest"),
     lambda s: {"gain": 1.15}),
    ("turn starts and ends are full level", lambda s: True, lambda s: {"gain": 1.0}),
]

DENSITY_RULES = [       # per event, first match: a crowded room plays softer
    ("a crowded room plays its tool events softer",
     lambda s: s["notes_per_min"] > 30 and s["event"] in ("PreToolUse", "PostToolUse"),
     lambda s: {"scale": 0.85}),
]


def decide(table, signals, first=False):
    """Merge the moves of every matching row (or only the first match)."""
    moves = {}
    for _name, when, then in table:
        if when(signals):
            moves.update(then(signals))
            if first:
                break
    return moves


def mood_for(tension, failures=0):
    return decide(MOOD_RULES, {"tension": tension, "failures": failures}, first=True)["mood"]


def event_loudness(event_name, notes_per_min=None):
    """Level for an event from LOUDNESS_RULES x DENSITY_RULES. Density comes
    from the live conductor when there is one."""
    if notes_per_min is None:
        notes_per_min = current.notes_per_min() if current is not None else 0.0
    sig = {"event": event_name, "notes_per_min": notes_per_min}
    return (decide(LOUDNESS_RULES, sig, first=True)["gain"]
            * decide(DENSITY_RULES, sig, first=True).get("scale", 1.0))


# ---------- pitch steering (pure; event.py calls these) ----------

def motif_shape(tool):
    i = TOOL_SHAPES.get(str(tool))
    if i is None:
        i = (zlib.crc32(str(tool).encode()) >> 8) % len(MOTIF_SHAPES)
    return MOTIF_SHAPES[i % len(MOTIF_SHAPES)]


def session_degree(session):
    """The session's motif degree, 0..MOTIF_DEGREES-1, stable for its life:
    the same tool shape starts on a different scale step per session, so the
    tool stays recognisable and the session is the key it is played in."""
    if not session:
        return 0
    return zlib.crc32(str(session).encode()) % MOTIF_DEGREES


def motif_target(tool, step, pool, degree=0, register=0):
    """MIDI for step `step` of `tool`'s motif over `pool` (sorted MIDIs),
    started `degree` pool steps up (the session's, see session_degree) and
    leaned `register` sixths of the pool up or down (the day part's). The
    three-note cell climbs one pool step on each repeat (a sequence), then
    returns, so a tool called many times in a row does not loop one cell."""
    if not pool:
        return None
    h = zlib.crc32(str(tool).encode())
    lo, hi = len(pool) // 5, max(len(pool) // 5 + 1, len(pool) - len(pool) // 5)
    band = pool[lo:hi] or pool
    shape = motif_shape(tool)
    base = lo + (h + int(degree or 0)) % len(band) + int(register or 0) * max(1, len(pool) // 6)
    i = base + shape[step % len(shape)] + (step // len(shape)) % 3
    return pool[max(0, min(len(pool) - 1, i))]


def cadence_target(kind, pool, roots, near=None):
    """'open': the chord root low in the pool; 'home': the tonic nearest
    `near` (the chord root when the tonic is not in the pool); 'half': the
    key's fifth (else the chord's fifth)."""
    if not pool or not roots:
        return None
    pcs = {m % 12 for m in pool}
    if kind == "home":
        pc = TONIC_PC if TONIC_PC in pcs else roots[0]
    elif kind == "half":
        pc = FIFTH_PC if FIFTH_PC in pcs else (roots[1] if len(roots) > 1 else roots[0])
    else:
        pc = roots[0]
    hits = [m for m in pool if m % 12 == pc]
    if not hits:
        return None
    if kind == "open":
        low = [m for m in hits if m >= pool[len(pool) // 4]] or hits
        return low[0]
    ref = near if near is not None else pool[len(pool) // 2]
    return min(hits, key=lambda m: (abs(m - ref), m))


def in_mode(label, prog):
    """A held chord label in the progression's mode: the tonic of a minor
    progression is Am, not A (no Picardy third mid-song). V stays major."""
    steps = (prog or {}).get("steps") or [] if isinstance(prog, dict) else []
    if label == TONIC and "Am" in steps and TONIC not in steps:
        return "Am"
    return label


def tonic_t0(prog, now):
    """t0 that puts a progression on its tonic chord (or its first) now."""
    steps = prog.get("steps") or []
    idx = steps.index(TONIC) if TONIC in steps else 0
    return now - idx * float(prog.get("step_s", 8) or 8)


class Conductor:
    """Thread-safe. observe() per kept event; tick() from a timer thread."""

    def __init__(self, cfg=None, *, load_config=None, read_overlay=None,
                 update_overlay=None, read_tempo=None, state_file=None,
                 clock=time.time, log=None):
        self.s = settings(cfg)
        self.load_config = load_config or (lambda: cfg or {})
        self.read_overlay = read_overlay or (lambda: {})
        self.update_overlay = update_overlay
        self.read_tempo = read_tempo or (lambda: None)
        self.state_file = state_file
        self.clock = clock
        self.log = log or (lambda msg: None)
        self.lock = threading.Lock()
        now = clock()
        self.tension = 0.0
        self.tension_at = now
        self.turns = 0
        self.section = 0
        self.mood = "neutral"
        self.last_activity = None
        self.section_started = now
        self.section_active = 0.0   # active seconds this section (gaps capped)
        self.section_failures = 0
        self.sessions = {}          # session -> last seen
        self.onsets = []            # event times in the last minute (density)
        self.motifs = {}            # (session, tool) -> (step, last time)
        self.pending_section = False
        self.was_tense = False
        self.release_until = 0.0
        self.calm_since = None
        self.grid_changed_at = now
        self.part = daypart.part(now)

    # ----- fast layer -----

    def _decayed(self, now):
        dt = max(0.0, now - self.tension_at)
        return self.tension * (0.5 ** (dt / max(1.0, self.s["half_life_s"])))

    def observe(self, span):
        if not self.s["enabled"]:
            return
        slot = spans.slot(span)
        now = self.clock()
        with self.lock:
            t = self._decayed(now)
            failed = slot in FAIL_SLOTS or (span.failed and slot not in ("Stop", "SessionEnd"))
            if failed:
                t = min(1.0, t + self.s["fail_tension"])
                self.section_failures += 1
            elif slot in OK_SLOTS:
                t = max(0.0, t - self.s["ok_relief"])
            elif slot == "Stop" and t < self.s["tense_at"]:
                t = 0.0             # a clean turn end resolves what's left
            self.tension, self.tension_at = t, now
            quiet = now - self.last_activity if self.last_activity is not None else 0.0
            if self.last_activity is not None:
                self.section_active += min(quiet, ACTIVE_GAP_CAP_S)
            self.last_activity = now
            if span.session:
                self.sessions[span.session] = now
            self.onsets = [x for x in self.onsets if now - x < 60.0] + [now]
            if slot == "Stop":
                self.turns += 1
            if decide(SECTION_TRIGGER_RULES, {
                    "slot": slot, "tense": t >= self.s["tense_at"],
                    "quiet_s": quiet,
                    "return_after_s": self.s["return_after_s"],
                    "section_age_s": now - self.section_started,
                    "section_min_s": self.s["section_min_s"],
                    "section_active_s": self.section_active,
                    "section_active_min_s": self.s["section_active_s"],
                    "part_changed": daypart.part(now) != self.part}, first=True):
                self.pending_section = True

    def notes_per_min(self):
        now = self.clock()
        with self.lock:
            return float(sum(1 for x in self.onsets if now - x < 60.0))

    def live_sessions(self):
        now = self.clock()
        with self.lock:
            return sum(1 for at in self.sessions.values() if now - at < LIVE_SESSION_S)

    def tense(self):
        with self.lock:
            return self.s["enabled"] and self._decayed(self.clock()) >= self.s["tense_at"]

    def chord_override(self):
        """Chord label to hold instead of the progression, or None."""
        return decide(HARMONY_RULES, {"tense": self.tense(),
                                      "releasing": self.clock() < self.release_until},
                      first=True).get("chord_override")

    def _motif_step(self, session, tool):
        now = self.clock()
        key = (session, tool)
        with self.lock:
            step, last = self.motifs.get(key, (-1, 0.0))
            step = 0 if now - last > MOTIF_RESET_S else step + 1
            self.motifs[key] = (step, now)
            if len(self.motifs) > 512:
                for k, (_, at) in list(self.motifs.items()):
                    if now - at > MOTIF_RESET_S:
                        del self.motifs[k]
        return step

    def steer(self, span):
        """Pitch intent for this event: ('motif', tool, step), ('cadence',
        kind), or None to leave the melody to the Markov picker."""
        if not self.s["enabled"]:
            return None
        slot, tool = spans.slot(span), span.tool
        signals = {"slot": slot, "tool": tool, "tense": self.tense(),
                   "motif_step": (self._motif_step(span.session, tool)
                                  if slot == "PreToolUse" and tool else None),
                   "motif_degree": session_degree(span.session),
                   "register": daypart.profile(self.clock())["register"]}
        return decide(EVENT_RULES, signals, first=True).get("steer")

    # ----- slow layer -----

    def tick(self):
        try:
            self.s = settings(self.load_config())     # pick up console changes
        except Exception:
            pass
        if not self.s["enabled"] or self.update_overlay is None:
            return
        now = self.clock()
        with self.lock:
            run_section, self.pending_section = self.pending_section, False
            tension = self._decayed(now)
            failures = self.section_failures
        live = self.read_tempo() or {}
        groove = float(live.get("groove") or 0.0)
        changes = {}
        if run_section:
            with self.lock:
                self.section += 1
                self.mood = mood_for(tension, failures)
                section, mood = self.section, self.mood
                self.section_started, self.section_active = now, 0.0
                self.section_failures = 0
                self.part = daypart.part(now)
            changes.update(self._section_changes(section, mood))
        # Harmony: when the hold lifts, land on the tonic for one chord, then
        # restart the progression on its tonic.
        tense = self.tense()
        if self.was_tense and not tense:
            self.release_until = now + self._step_s()
        elif self.release_until and now >= self.release_until:
            self.release_until = 0.0
            changes["restart_on_tonic"] = True
        self.was_tense = tense
        # Tempo: hysteresis on groove, octave-stable chord length.
        if groove < GROOVE_OFF:
            self.calm_since = self.calm_since or now
        else:
            self.calm_since = None
        changes.update(decide(TEMPO_RULES, {
            "bpm": live.get("bpm"), "groove": groove, "bars": self.s["bars"],
            "step_s": self._step_s(),
            "calm_s": now - self.calm_since if self.calm_since else 0.0,
            "grid_age_s": now - self.grid_changed_at,
            "chord_scale": daypart.profile(now)["chord_scale"]}))
        changes["chord_override"] = self.chord_override()
        applied = self._apply(changes)
        if "grid" in applied:
            self.grid_changed_at = now
        if applied:
            self.log(f"conductor: {applied}")
        self._write_state(tension, groove)

    def _room(self):
        return room_state.effective(self.load_config(), self.read_overlay())

    def _step_s(self):
        try:
            return float((self._room().get("progression") or {}).get("step_s", 8) or 8)
        except Exception:
            return 8.0

    def _section_changes(self, section, mood):
        room = self._room()
        every = int(self.s["modal_every"])
        prof = daypart.profile(self.clock())
        dark = mood == "dark"
        return decide(SECTION_RULES, {
            "progressions": None if dark else prof["progressions"],
            "scales": None if dark else prof["scales"],
            "section": section, "mood": mood, "live_sessions": self.live_sessions(),
            "scale": room.get("scale_override"),
            "progression": (room.get("progression") or {}).get("preset"),
            "modal": every > 0 and section % every == 0})

    def _apply(self, changes):
        """Write `changes` into the overlay. Keys the user holds in
        config.json are skipped. Returns the moves that changed something."""
        applied = {}
        now = self.clock()
        raw = self.load_config()
        hold = room_state.held(raw)
        base = room_state.effective(raw, self.read_overlay())

        def mutate(ov):
            if "progression" not in ov:
                ov["progression"] = dict(base["progression"])
            prog = ov["progression"]
            q = ov.setdefault("quant", {})
            if "root_offset" in changes and "root_offset" not in hold \
                    and ov.get("root_offset") != changes["root_offset"]:
                ov["root_offset"] = applied["root_offset"] = changes["root_offset"]
            if "scale" in changes and "scale_override" not in hold \
                    and ov.get("scale_override") != changes["scale"]:
                ov["scale_override"] = applied["scale"] = changes["scale"]
            if "progression" not in hold:
                if "progression_enabled" in changes and bool(prog.get("enabled")) != changes["progression_enabled"]:
                    prog["enabled"] = applied["chords"] = changes["progression_enabled"]
                    prog["t0"] = now
                if "preset" in changes and prog.get("preset") != changes["preset"]:
                    prog["preset"] = applied["preset"] = changes["preset"]
                    prog["steps"] = list(music.PROGRESSIONS[changes["preset"]])
                    prog["t0"] = tonic_t0(prog, now)   # start on the tonic chord
                if changes.get("restart_on_tonic") and prog.get("enabled"):
                    prog["t0"] = tonic_t0(prog, now)
                    applied["tonic"] = True
                if "step_s" in changes:
                    old = float(prog.get("step_s", 8) or 8)
                    new = changes["step_s"]
                    idx, _ = music.chord_step(prog, now)
                    t0 = float(prog.get("t0") or 0)
                    chord_start = t0 + math.floor((now - t0) / old) * old
                    # Change length only right after a chord starts, keeping
                    # that chord: no restarted clocks, no skipped chords.
                    if abs(new - old) / old > 0.1 and now - chord_start <= STEP_APPLY_WINDOW_S:
                        prog["step_s"] = applied["step_s"] = new
                        prog["t0"] = chord_start - (idx or 0) * new
            if "grid" in changes and "quant.grid" not in hold \
                    and float(q.get("grid", 0.5)) != changes["grid"]:
                q["grid"] = applied["grid"] = changes["grid"]
            ov["chord_override"] = changes.get("chord_override")
            ov["updated"] = now
            return ov

        self.update_overlay(mutate)
        return applied

    # ----- status -----

    def snapshot(self):
        with self.lock:
            return {"enabled": self.s["enabled"], "section": self.section, "mood": self.mood,
                    "tension": round(self._decayed(self.clock()), 2), "turns": self.turns,
                    "updated": self.clock()}

    def _write_state(self, tension, groove):
        if not self.state_file:
            return
        snap = self.snapshot()
        snap["groove"] = round(groove, 2)
        try:
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(snap))
            tmp.replace(self.state_file)
        except Exception:
            pass

    def start(self, interval=2.0):
        def loop():
            while True:
                time.sleep(interval)
                try:
                    self.tick()
                except Exception as e:
                    self.log(f"conductor tick failed: {e}")
        t = threading.Thread(target=loop, name="claudio-conductor", daemon=True)
        t.start()
        return t


def adopt_config(update_config, read_overlay, update_overlay):
    """One-time move of conducted keys from config.json into a new overlay.
    Before the overlay existed the conductor wrote these into config.json;
    left there they would read as held by the user and freeze the conductor.
    Does nothing once an overlay exists. Returns the keys it moved."""
    if read_overlay():
        return []
    moved = {}

    def take(cfg):
        for k in room_state.CONDUCTED:
            if k in cfg:
                moved[k] = cfg.pop(k)
        q = cfg.get("quant")
        if isinstance(q, dict) and "grid" in q:
            moved["quant"] = {"grid": q.pop("grid")}
        return cfg

    update_config(take)
    if moved:
        update_overlay(lambda ov: dict(moved, **ov))
    return sorted(moved)


def file_overlay():
    """(read, update) for the shared overlay file."""
    return (room_state.overlay,
            lambda m: stateio.update_json(room_state.OVERLAY_FILE, {}, m))


def read_status(state_file, now=None, stale_s=30.0):
    try:
        snap = json.loads(state_file.read_text())
    except Exception:
        return None
    now = time.time() if now is None else now
    return snap if now - float(snap.get("updated") or 0) <= stale_s else None
