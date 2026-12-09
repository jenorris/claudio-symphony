#!/usr/bin/env python3
"""The conductor: lets the music follow the work so nobody has to drive it.

Fast layer, per event (in memory, read by event.py while it picks a pitch):
- Tool motifs: each tool owns a three-note shape over the live pitch pool
  (chord tones, or the scale). Repeat calls walk the shape, so a workflow
  such as Read, Read, Edit, Bash is a phrase you learn to hear.
- Turn cadences: a prompt opens on the root; a turn ends home on the root,
  or on the fifth (a half cadence) while things are going wrong.
- Outcome harmony: failures raise `tension`; successes and time let it fall.
  While tension is high the room sits on the dominant (V), and it resolves
  when the work does.

Slow layer, per section (written to the overlay, room_state.OVERLAY_FILE):
a section ends every `section_turns` turns, or when work resumes after
`return_after_s` of quiet. Each new section picks a mood from tension and
groove, then moves the key a fifth, picks a progression (or, every
`modal_every` sections, drops the chords for a scale), and advances the room
in room mode. Continuously: chord length is `bars` bars at the live tempo,
and the beat grid loosens to quarters when the groove is ragged.

Every decision is a row in a rule table (EVENT_RULES, MOOD_RULES,
SECTION_RULES, TEMPO_RULES): a named signal test and the move it makes.
`decide()` evaluates a table against a plain dict of signals, so the rules
can be read, tested and ported without the sample engine or any files.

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

import music
import room_state
import spans
import stateio

DEFAULTS = {
    "enabled": True,
    "section_turns": 6,        # turns (Stops) per section
    "return_after_s": 180.0,   # quiet this long, then activity: new section
    "modal_every": 3,          # every Nth section: scale only, no chords
    "bars": 4,                 # chord length in bars of 4 beats at the live tempo
    "fail_tension": 0.3,       # tension added by a failure
    "ok_relief": 0.05,         # tension removed by a success
    "half_life_s": 90.0,       # tension halves this fast on its own
    "tense_at": 0.5,           # tension at or above this sits on the dominant
}

# Moods choose material. Bright when the work flows, dark under failures.
PROGRESSIONS = {
    "bright": ["pop", "doo_wop", "canon"],
    "neutral": ["lofi", "pop", "doo_wop"],
    "dark": ["andalusian", "lofi"],
}
SCALES = {
    "bright": ["A_lydian_pent", "A_major", "A_lydian"],
    "neutral": ["A_pent", "A_yo", "A_dorian"],
    "dark": ["A_aeolian", "A_dorian", "A_in_sen"],
}
DOMINANT = "E"              # V of A; root_offset transposes it with the room
MOTIF_SHAPES = [(0, 1, 2), (0, 2, 1), (0, -1, 1), (0, 2, 4),
                (0, 1, -1), (2, 1, 0), (0, -2, -1), (0, 1, 3)]
MOTIF_RESET_S = 30.0        # a tool's motif restarts after this long unused
FAIL_SLOTS = frozenset({"PostToolUseFailure"})
OK_SLOTS = frozenset({"PostToolUse"})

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


def _pick(options, avoid, seed):
    choices = [o for o in options if o != avoid] or list(options)
    return choices[seed % len(choices)]


def chord_step_s(bpm, bars):
    return round(max(4.0, min(24.0, bars * 4 * 60.0 / float(bpm))), 1)


def grid_for(groove):
    return 0.5 if groove >= 0.35 else 1.0


# ---------- the rule tables (pure: signals in, moves out) ----------
#
# Each row: (name, when(signals) -> bool, then(signals) -> moves dict).

EVENT_RULES = [         # per event, first match: how the melody is steered
    ("a prompt opens on the root",
     lambda s: s["slot"] == "UserPromptSubmit",
     lambda s: {"steer": ("cadence", "open")}),
    ("a turn ends on the fifth while things are going wrong",
     lambda s: s["slot"] == "Stop" and s["tense"],
     lambda s: {"steer": ("cadence", "half")}),
    ("a turn ends home on the root",
     lambda s: s["slot"] == "Stop",
     lambda s: {"steer": ("cadence", "home")}),
    ("each tool walks its own motif",
     lambda s: s["slot"] == "PreToolUse" and bool(s["tool"]),
     lambda s: {"steer": ("motif", s["tool"], s["motif_step"])}),
]

HARMONY_RULES = [       # continuously, first match: a chord to hold
    ("trouble holds the dominant until the work resolves",
     lambda s: s["tense"],
     lambda s: {"chord_override": DOMINANT}),
]

MOOD_RULES = [          # per section, first match: the section's mood
    ("failures make it dark", lambda s: s["tension"] >= 0.4, lambda s: {"mood": "dark"}),
    ("a steady groove with little trouble makes it bright",
     lambda s: s["groove"] >= 0.4 and s["tension"] < 0.2, lambda s: {"mood": "bright"}),
    ("otherwise neutral", lambda s: True, lambda s: {"mood": "neutral"}),
]

SECTION_RULES = [       # per section, all matches: how the room changes
    ("the key moves a fifth: up, or down when dark",
     lambda s: True,
     lambda s: {"root_offset": fifth_move(s["root_offset"], up=s["mood"] != "dark")}),
    ("every Nth section drops the chords for a scale",
     lambda s: s["modal"],
     lambda s: {"progression_enabled": False,
                "scale": _pick(SCALES[s["mood"]], s["scale"], s["section"])}),
    ("other sections pick a progression for the mood",
     lambda s: not s["modal"],
     lambda s: {"progression_enabled": True,
                "preset": _pick(PROGRESSIONS[s["mood"]], s["progression"], s["section"])}),
]

TEMPO_RULES = [         # each tick with a live tempo, all matches
    ("chords last `bars` bars at the live tempo",
     lambda s: bool(s.get("bpm")),
     lambda s: {"step_s": chord_step_s(s["bpm"], s["bars"])}),
    ("a ragged groove loosens the grid to quarters",
     lambda s: bool(s.get("bpm")),
     lambda s: {"grid": grid_for(s["groove"])}),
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


def mood_for(tension, groove):
    return decide(MOOD_RULES, {"tension": tension, "groove": groove}, first=True)["mood"]


# ---------- pitch steering (pure; event.py calls these) ----------

def motif_target(tool, step, pool):
    """MIDI for step `step` of `tool`'s motif over `pool` (sorted MIDIs)."""
    if not pool:
        return None
    h = zlib.crc32(str(tool).encode())
    lo, hi = len(pool) // 5, max(len(pool) // 5 + 1, len(pool) - len(pool) // 5)
    band = pool[lo:hi] or pool
    shape = MOTIF_SHAPES[(h >> 8) % len(MOTIF_SHAPES)]
    base = lo + h % len(band)
    i = base + shape[step % len(shape)]
    return pool[max(0, min(len(pool) - 1, i))]


def cadence_target(kind, pool, roots, near=None):
    """'open': the root low in the pool; 'home': the root nearest `near`;
    'half': the fifth (roots[1]) nearest `near`."""
    if not pool or not roots:
        return None
    pc = roots[1] if kind == "half" and len(roots) > 1 else roots[0]
    hits = [m for m in pool if m % 12 == pc]
    if not hits:
        return None
    if kind == "open":
        low = [m for m in hits if m >= pool[len(pool) // 4]] or hits
        return low[0]
    ref = near if near is not None else pool[len(pool) // 2]
    return min(hits, key=lambda m: (abs(m - ref), m))


class Conductor:
    """Thread-safe. observe() per kept event; tick() from a timer thread."""

    def __init__(self, cfg=None, *, load_config=None, read_overlay=None,
                 update_overlay=None, read_tempo=None, next_room=None, state_file=None,
                 clock=time.time, log=None):
        self.s = settings(cfg)
        self.load_config = load_config or (lambda: cfg or {})
        self.read_overlay = read_overlay or (lambda: {})
        self.update_overlay = update_overlay
        self.read_tempo = read_tempo or (lambda: None)
        self.next_room = next_room or (lambda: None)
        self.state_file = state_file
        self.clock = clock
        self.log = log or (lambda msg: None)
        self.lock = threading.Lock()
        self.tension = 0.0
        self.tension_at = clock()
        self.turns = 0
        self.section = 0
        self.mood = "neutral"
        self.last_activity = None
        self.motifs = {}            # (session, tool) -> (step, last time)
        self.pending_section = False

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
            if slot in FAIL_SLOTS or (span.failed and slot not in ("Stop", "SessionEnd")):
                t = min(1.0, t + self.s["fail_tension"])
            elif slot in OK_SLOTS:
                t = max(0.0, t - self.s["ok_relief"])
            elif slot == "Stop" and t < self.s["tense_at"]:
                t = 0.0             # a clean turn end resolves what's left
            self.tension, self.tension_at = t, now
            if (self.last_activity is not None
                    and now - self.last_activity >= self.s["return_after_s"]):
                self.pending_section = True
            self.last_activity = now
            if slot == "Stop":
                self.turns += 1
                if self.turns % max(1, int(self.s["section_turns"])) == 0:
                    self.pending_section = True

    def tense(self):
        with self.lock:
            return self.s["enabled"] and self._decayed(self.clock()) >= self.s["tense_at"]

    def chord_override(self):
        """Chord label to hold instead of the progression, or None."""
        return decide(HARMONY_RULES, {"tense": self.tense()}, first=True).get("chord_override")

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
                                  if slot == "PreToolUse" and tool else None)}
        return decide(EVENT_RULES, signals, first=True).get("steer")

    # ----- slow layer -----

    def tick(self):
        try:
            self.s = settings(self.load_config())     # pick up console changes
        except Exception:
            pass
        if not self.s["enabled"] or self.update_overlay is None:
            return
        with self.lock:
            run_section, self.pending_section = self.pending_section, False
            tension = self._decayed(self.clock())
        live = self.read_tempo() or {}
        groove = float(live.get("groove") or 0.0)
        changes = {}
        if run_section:
            with self.lock:
                self.section += 1
                self.mood = mood_for(tension, groove)
                section, mood = self.section, self.mood
            changes.update(self._section_changes(section, mood))
            if self.next_room():
                changes["room"] = "next"
        changes.update(decide(TEMPO_RULES, {"bpm": live.get("bpm"), "groove": groove,
                                            "bars": self.s["bars"]}))
        changes["chord_override"] = self.chord_override()
        applied = self._apply(changes)
        if applied:
            self.log(f"conductor: {applied}")
        self._write_state(tension, groove)

    def _section_changes(self, section, mood):
        room = room_state.effective(self.load_config(), self.read_overlay())
        every = int(self.s["modal_every"])
        return decide(SECTION_RULES, {
            "section": section, "mood": mood,
            "root_offset": room.get("root_offset") or 0,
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
                    prog["t0"] = now        # a new progression starts on its I
                if "step_s" in changes:
                    old = float(prog.get("step_s", 8) or 8)
                    new = changes["step_s"]
                    if abs(new - old) / old > 0.1:
                        # keep the current chord: restart its clock at the new length
                        idx, _ = music.chord_step(prog, now)
                        prog["step_s"] = applied["step_s"] = new
                        prog["t0"] = now - (idx or 0) * new
            if "grid" in changes and "quant.grid" not in hold \
                    and float(q.get("grid", 0.5)) != changes["grid"]:
                q["grid"] = applied["grid"] = changes["grid"]
            if "room" in changes:
                applied["room"] = "next"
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
