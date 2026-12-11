#!/usr/bin/env python3
"""The bed: an always-playing backing track that follows the work.

Agent events are accents; the bed is the room they happen in. It is
generated, not sampled: for the live chord (the conductor's progression,
its dominant hold, the room key) each family renders four loopable layers,

  pad      sustained chord, always on, the floor of the room
  bass     the root on each bar, the fifth answering
  motion   an arpeggio in the family's instrument (marimba, harp, keys, ...)
  sparkle  sparse high chord tones with an echo

and one long-running mixer blends them into a single player process.
The loops play a 16-bar song in AABA form (see "the song" below): the
harmony moves bar by bar inside the loop, and the notes follow its clock. The
**attention track** (room intensity, how long the room has been quiet,
whether a session waits on you, the conductor's tension) sets each layer's
level, with slow attack and release, so the music ebbs and swells with the
work. The **day** blends too: around each day-part boundary two families
play at once and crossfade over half an hour (daypart.blend), instead of
switching on the hour.

Styles (config bed.style):

  ambient  the four layers above, in each family's instrument
  lofi     Rhodes comping in jazz voicings (7ths and 9ths), an upright bass,
           a sparse melody in the family's instrument, swung boom-bap drums
           (`beat`) and vinyl dust (`dust`), all low-passed and saturated,
           with a slow tape wobble applied live
  village  a cozy, bouncy band: oom-pah pizzicato (bass on 1 and 3, chord
           stabs on 2 and 4), a hummable melody in the family's lead
           instrument (glockenspiel, ocarina, marimba, harp, toy piano),
           glockenspiel twinkles and a soft shaker with a woodblock
  cafe     bossa nova: a nylon guitar comping the clave in rootless 7th and
           9th voicings, an upright bass on root and fifth with the bossa
           pickups, a soft pad, a lyrical melody in the family's lead (vibes,
           flute, Rhodes), and brushes with a rim click on the clave
  pulse    minimalist, for deep focus: a one-bar mallet cell and its twin,
           which slowly drifts out of phase with it a 16th at a time (live,
           in the mixer), over pulsing 8th-note chords and a long bass
  auto     village in the morning, cafe at midday, ambient in the
           afternoon, lofi in the evening and at night; the day blend
           crossfades one into the next. Focus mode: after a long busy
           stretch auto crossfades into pulse, and back when it calms

The drums are an attention cue of their own: they come in as the work picks
up and stop while a session waits on you.

Weather (weather.py, off by default) lays two textures over any style and
tints the whole bed: `rain` (a generated hiss and patter; the drums soften),
`snow` (sparse high chimes on the key's 2nd and 5th; the drums and
motion soften), and temperature as timbre, a live tilt EQ (cold: crisp and
bright; warm: round and dark). The mood eases over minutes, never jumps.

Stems loop seamlessly by construction: every partial and LFO is tuned to a
whole number of cycles per loop (the pitch error is under 0.05 Hz), note
tails wrap into the loop head, and the reverb is a circular convolution.
All layers of a deck share one sample clock, so a chord change crossfades
without losing the beat.

Instruments are built in (additive synthesis) unless FluidSynth and a
SoundFont are installed (soundfont.py), in which case the pitched layers
and the drums play on real sampled instruments and kits.

Off by default: config.json {"bed": {"enabled": true, "gain": 0.5, "style": "auto"}}, or
`roomtone bed on`. Mute, master volume and the room key apply. Needs numpy
and SoX's `play` (Homebrew: `brew install sox`).
"""
from __future__ import annotations

import collections
import math
import queue
import shutil
import subprocess
import threading
import time
import zlib

import numpy as np

import config_store
import conductor
import live
import daypart
import music
import notemix
import paths
import room_state
import soundfont
import rooms as rooms_mod
import stateio
import synth
import weather as weather_mod

SR = synth.SR
BEATS = 16                      # one loop = 4 bars of 4 beats
LAYERS = ("pad", "bass", "motion", "sparkle")          # the ambient style
STYLE_LAYERS = {"ambient": LAYERS, "lofi": ("pad", "bass", "motion", "beat", "dust"),
                "village": ("pad", "bass", "motion", "sparkle", "beat"),
                "pulse": ("pad", "bass", "motion", "phase"),
                "cafe": ("bass", "motion", "sparkle", "beat")}   # no pad: a bossa trio, guitar holds the chords
ALL_LAYERS = ("pad", "bass", "motion", "sparkle", "beat", "dust", "phase")
WEATHER_LAYERS = ("rain", "snow")                       # over every style, one of each
CHORDLESS = frozenset({"beat", "dust"})                 # same stem under every chord
STYLES = ("ambient", "lofi", "village", "pulse", "cafe", "auto")
KEYED_STYLES = frozenset({"lofi", "village", "pulse", "cafe"})   # stems follow the room key
# Level match between styles at the same bed gain. Measured equal within
# about 0.5 dB (busy: ambient -23.6, lofi -24 dBFS RMS at gain 0.6), so both
# are 1.0; the trim stays so a new style can be matched without touching gain.
# Measured busy at gain 0.6 with 16-bar songs: ambient -24.2, cafe -24.2,
# village -24.6 (with its trim), lofi -25.2 and pulse -26.8 before theirs.
STYLE_TRIM = {"ambient": 1.0, "lofi": 1.12, "village": 1.35,   # village: plucked, gappy
              "pulse": 1.1,    # pulse: one swelling bass per chord now, not per two bars
              "cafe": 1.0}
# On top of STYLE_TRIM when the SoundFont plays. Busy at gain 0.6 before
# these: village -25.6, cafe -28.0, ambient -26.6, lofi -24.4, pulse -24.3
# (target -24.2, the additive styles' level).
SOUNDFONT_TRIM = {"village": 1.17, "cafe": 1.55, "ambient": 1.32}
# Per layer, so the kits sit where the built-in drums were balanced: the
# Jazz kit stem is 2.4 dB denser than the built-in lofi drums, the bank's
# shaker 3.2 dB thinner than the built-in one.
SOUNDFONT_LAYER_TRIM = {("lofi", "beat"): 0.76, ("village", "beat"): 1.44}
AUTO_STYLE = {"morning": "village", "midday": "cafe", "afternoon": "ambient",
              "evening": "lofi", "night": "lofi"}
BLOCK = 2048                    # frames per mix block (46 ms)
CONTROL_EVERY = 8               # blocks between control ticks (~0.37 s)
CHORD_XF_S = {"pad": 2.5, "bass": 0.4, "motion": 0.25, "sparkle": 1.5, "beat": 0.05, "dust": 0.05,
              "phase": 0.25}
LAYER_MIX = {"pad": 0.55, "bass": 0.5, "motion": 0.42, "sparkle": 0.3, "beat": 0.5, "dust": 0.14,
             "phase": 0.36, "rain": 0.9, "snow": 0.6}
WX_TAU_S = 150.0                    # weather mood smoothing (~10 min to settle)
WX_LOOP_S = {"rain": 20.0, "snow": 36.0}
WX_XF_S = 3.0                       # snow follows a key change this fast
# Temperature as timbre: a tilt around `pivot_hz`. temp -1 (cold) lifts the
# highs by high_db and thins the lows by low_db; +1 (warm) the reverse.
# trim_db keeps the level even (the bed's energy sits below the pivot).
TILT = {"pivot_hz": 700.0, "low_db": 2.0, "high_db": 3.0, "trim_db": 1.2, "taps": 96}
TAU_UP_S, TAU_DOWN_S = 3.0, 6.0     # layer level smoothing
TAU_DECK_S = 8.0                    # day-blend weight smoothing
TAU_MASTER_S = 0.4                  # master (mute, volume) smoothing
CACHE_STEMS = 16                # float16 stereo; a 16-bar song stem is 5-9 MB
STEM_PEAK = 0.7                 # every stem is normalised to this peak
DEFAULTS = {"enabled": False, "gain": 0.5, "style": "ambient", "soundfont": True}

# Lofi: tempo per day part, 16th-note swing (0.5 = straight), the tone
# (low-pass cutoffs, drive) and the live tape wobble.
LOFI = {
    "bpm": {"morning": 84, "midday": 86, "afternoon": 82, "evening": 78, "night": 72},
    "swing": 0.58,
    "cutoff_hz": 3400.0, "drum_cutoff_hz": 5200.0, "drive": 1.5,
    "wobble_cents": 6.0, "wobble_hz": 0.45, "flutter_hz": 0.13,
}
STATUS_FILE = paths.STATE_DIR / "bed.json"

# Family colour: pad brightness, reverb, and the motion instrument with its
# rhythm (8th-note steps per note: 1 = every 8th, 2 = quarters, 4 = halves).
FAMILY = {
    "wood":    {"bright": 0.35, "wet": 0.30, "pluck": "marimba", "every": 1, "decay": 3.0},
    "bells":   {"bright": 0.50, "wet": 0.40, "pluck": "bell",    "every": 2, "decay": 4.5},
    "strings": {"bright": 0.55, "wet": 0.35, "pluck": "harp",    "every": 1, "decay": 4.0},
    "keys":    {"bright": 0.40, "wet": 0.30, "pluck": "ep",      "every": 2, "decay": 3.5},
    "air":     {"bright": 0.30, "wet": 0.45, "pluck": "flute",   "every": 4, "decay": 5.0},
    "sparse":  {"bright": 0.25, "wet": 0.50, "pluck": "sine",    "every": 4, "decay": 5.5},
}
# (harmonic ratio, amplitude, decay seconds) per pluck partial
PLUCKS = {
    "marimba": ((1.0, 1.0, 0.45), (4.0, 0.22, 0.08), (10.0, 0.05, 0.02)),
    "bell":    ((1.0, 1.0, 1.6), (2.0, 0.45, 1.0), (3.0, 0.22, 0.6), (4.2, 0.18, 0.35)),
    "harp":    ((1.0, 1.0, 1.1), (2.0, 0.5, 0.7), (3.0, 0.28, 0.45), (4.0, 0.14, 0.3)),
    "ep":      ((1.0, 1.0, 1.3), (2.0, 0.28, 0.7), (7.0, 0.04, 0.12)),
    "flute":   ((1.0, 1.0, 0.9), (2.0, 0.18, 0.7), (3.0, 0.08, 0.5)),
    "sine":    ((1.0, 1.0, 1.8),),
    "toypiano": ((1.0, 1.0, 0.7), (2.0, 0.35, 0.4), (3.0, 0.2, 0.25), (5.4, 0.12, 0.08)),
    "glock":   ((1.0, 1.0, 1.0), (2.76, 0.35, 0.45), (5.4, 0.15, 0.2)),
    "pizz":    ((1.0, 1.0, 0.28), (2.0, 0.45, 0.16), (3.0, 0.22, 0.1)),
    "vibes":   ((1.0, 1.0, 1.5), (4.0, 0.12, 0.25)),
    "nylon":   ((1.0, 1.0, 0.8), (2.0, 0.55, 0.45), (3.0, 0.3, 0.28), (4.0, 0.16, 0.18),
                (5.0, 0.08, 0.1)),
}

# Village: tempo per day part, a hint of swing, and the lead instrument each
# family plays the melody on.
VILLAGE = {
    "bpm": {"morning": 96, "midday": 100, "afternoon": 94, "evening": 88, "night": 80},
    "swing": 0.53,
    "lead": {"wood": "marimba", "bells": "glock", "strings": "harp", "keys": "toypiano",
             "air": "flute", "sparse": "toypiano"},
}
# Melody rhythm cells: 8th-note onsets within one bar (0..7).


def settings(cfg=None):
    out = dict(DEFAULTS)
    b = (cfg if isinstance(cfg, dict) else config_store.load()).get("bed")
    if isinstance(b, dict):
        if "enabled" in b:
            out["enabled"] = bool(b["enabled"])
        try:
            out["gain"] = max(0.0, min(1.0, float(b.get("gain", out["gain"]))))
        except (TypeError, ValueError):
            pass
        if b.get("style") in STYLES:
            out["style"] = b["style"]
        if "soundfont" in b:
            out["soundfont"] = bool(b["soundfont"])
    return out


# Cafe: tempo per day part (straight 8ths; bossa is not swung), the clave
# the guitar and rim click play (8th-note indices over two bars), and the
# melody instrument by family.
CAFE = {
    "bpm": {"morning": 120, "midday": 126, "afternoon": 122, "evening": 112, "night": 104},
    "clave8": (0, 3, 6, 10, 13),    # bossa clave: the son clave with its last stroke a half beat late
    "lead": {"wood": "vibes", "bells": "vibes", "strings": "flute", "keys": "ep",
             "air": "flute", "sparse": "vibes"},
    "cutoff_hz": 6000.0,
}

# Pulse: tempo per day part, the cell, the phasing schedule, and the voice the
# drifting twin plays on, by family. The leading voice is always marimba.
PULSE = {
    "bpm": {"morning": 104, "midday": 108, "afternoon": 104, "evening": 96, "night": 92},
    "cell16": 16,           # one bar of 16ths; the twin drifts by one 16th at a time
    "onsets": 10,           # notes in the cell
    "hold_loops": 3,        # loops locked at each offset ...
    "glide_loops": 1,       # ... then a crossfade to the next 16th
    "phase": {"wood": "marimba", "bells": "vibes", "keys": "vibes", "strings": "harp",
              "air": "flute", "sparse": "sine"},
}
# Focus mode (auto): a long busy stretch brings in pulse; a calm spell lets it go.
FOCUS = {"busy_at": 0.4, "calm_at": 0.25, "enter_s": 1200.0, "leave_s": 300.0, "calm_grace_s": 180.0}


def style_for(part, style, focus=False):
    """The style a day part plays: `style`, or, for auto, AUTO_STYLE (pulse
    while focus mode is on)."""
    if style == "auto":
        return "pulse" if focus else AUTO_STYLE.get(part, "ambient")
    return style


def focus_step(state, intensity, now):
    """Advance focus mode. `state` = {"focus", "busy_since", "calm_since"}.
    Focus starts after FOCUS enter_s of intensity >= busy_at (dips below
    calm_at shorter than calm_grace_s do not reset the stretch) and ends
    after leave_s below calm_at. Returns the new state."""
    st = dict(state or {})
    st.setdefault("focus", False)
    i = float(intensity)
    if i >= FOCUS["busy_at"]:
        st["calm_since"] = None
        st["busy_since"] = st.get("busy_since") or now
    elif i < FOCUS["calm_at"]:
        st["calm_since"] = st.get("calm_since") or now
        calm = now - st["calm_since"]
        if not st["focus"] and calm >= FOCUS["calm_grace_s"]:
            st["busy_since"] = None
        if st["focus"] and calm >= FOCUS["leave_s"]:
            st["focus"], st["busy_since"] = False, None
    if not st["focus"] and st.get("busy_since") and now - st["busy_since"] >= FOCUS["enter_s"]:
        st["focus"] = True
    return st


def deck_bpm(part, style):
    if style == "lofi":
        return LOFI["bpm"][part]
    if style == "village":
        return VILLAGE["bpm"][part]
    if style == "pulse":
        return PULSE["bpm"][part]
    if style == "cafe":
        return CAFE["bpm"][part]
    return daypart.PROFILES[part]["bed_bpm"]


# ---------------- the attention track (pure) ----------------

EBB_AFTER_S = 180.0     # quiet this long and the bed starts to ebb ...
EBB_OVER_S = 600.0      # ... over this long ...
EBB_FLOOR = 0.3         # ... down to this (it never goes silent)


def _smoothstep(e0, e1, x):
    t = max(0.0, min(1.0, (x - e0) / (e1 - e0)))
    return t * t * (3 - 2 * t)


BEAT_FLOOR = {"lofi": 0.45, "cafe": 0.3}     # a steady groove whenever lofi plays (0 = drums follow the work only)


def levels(intensity=0.0, quiet_s=0.0, waiting=0, tense=False, beat_floor=0.0, wx=None):
    """Target level of each layer (before LAYER_MIX) from the attention
    signals. The pad is the floor; bass, motion, the drums and sparkle
    enter as the room works harder. While a session waits on you the drums
    stop and the motion and bass lean back, so the page is heard; while
    things go wrong the sparkle rests. A long quiet ebbs everything toward
    EBB_FLOOR; the vinyl dust stays, softly. Weather (`wx`, weather.mood):
    rain and snow textures, under which the drums (and, in snow, the
    motion) soften."""
    i = max(0.0, min(1.0, float(intensity)))
    q = max(0.0, float(quiet_s) - EBB_AFTER_S)
    ebb = max(EBB_FLOOR, 1.0 - (q / EBB_OVER_S) * (1.0 - EBB_FLOOR))
    wait = waiting > 0
    wx = wx or {}
    wet, snow, storm = (max(0.0, min(1.0, float(wx.get(k, 0.0)))) for k in ("wet", "snow", "storm"))
    calm = max(0.0, 1.0 - 0.45 * wet - 0.35 * snow)
    out = {
        "pad": (0.6 + 0.4 * i) * ebb * (0.8 if wait else 1.0),
        "bass": _smoothstep(0.05, 0.3, i) * ebb * (0.7 if wait else 1.0),
        "motion": _smoothstep(0.25, 0.55, i) * (0.35 if wait else 1.0),
        "sparkle": 0.0 if tense else _smoothstep(0.5, 0.85, i),
        # the drums keep `beat_floor` (eased only a little by a long quiet),
        # swell with the work, and always stop while a session waits on you
        "beat": 0.0 if wait else max(beat_floor * max(ebb, 0.7), _smoothstep(0.1, 0.4, i) * ebb),
        "dust": 0.5 * max(ebb, 0.6),
        "phase": _smoothstep(0.15, 0.45, i) * ebb * (0.35 if wait else 1.0),
        "rain": min(1.0, 0.75 * wet + 0.25 * storm) * max(ebb, 0.6),
        "snow": snow * max(ebb, 0.6),
    }
    out["beat"] *= calm
    out["motion"] *= 1.0 - 0.25 * snow
    return out


# ---------------- harmony (what the bed plays now) ----------------

def chord_spec(cfg=None, now=None):
    """(root pc, sorted pcs) of the live chord, in the room's key. With no
    chord (a modal section) the scale's tonic triad; with neither, A major."""
    pcs, roots, _ = room_state.chord(cfg, now)
    if pcs:
        root = roots[0]
    else:
        spcs, sroots, _ = room_state.scale(None, cfg)
        if spcs:
            root = sroots[0]
            third = (root + 4) % 12 if (root + 4) % 12 in spcs else (root + 3) % 12
            pcs = [root, third, (root + 7) % 12]
        else:
            root, pcs = 9, [9, 1, 4]
    off = conductor.fold_offset(room_state.root_offset(cfg))
    return (root + off) % 12, tuple(sorted((p + off) % 12 for p in pcs))


def _in_range(pc, lo, hi):
    return [m for m in range(lo, hi + 1) if m % 12 == pc]


def voicing(layer, chord):
    """MIDI notes a layer uses for `chord` = (root pc, pcs)."""
    root, pcs = chord
    if layer == "pad":
        base = _in_range(root, 48, 59)[0]
        upper = sorted(_in_range(pc, 55, 66)[0] for pc in pcs)
        return [base] + upper
    if layer == "bass":
        r = _in_range(root, 36, 47)[0]
        return [r, r + 7]
    if layer == "motion":
        return sorted(m for pc in pcs for m in _in_range(pc, 57, 79))
    return sorted(m for pc in pcs for m in _in_range(pc, 76, 93))


def song_scale(song):
    """The pitch classes a song's chords use: its key's scale as heard (A
    major for the major progressions; A minor plus G♯ for the Andalusian)."""
    return frozenset(p for bar in song for _, pcs in bar for p in pcs)


def lofi_chord(chord, key_pc=9, scale=None):
    """Rootless jazz voicing (3rd, 5th, 7th, then a tension, from MIDI 55 up)
    for `chord`, with every added note taken from `scale` (default: the key's
    major scale), so colour never leaves the key. Minor chords get a minor
    7th; major chords a major 7th when the key has it, else a dominant 7th
    (so the V is dominant without being told). The tension is the 9th when
    the key has it, else the 11th on a minor chord (C♯m11 in A, not a
    Lydian D♯), else the ♭9 on a dominant (E7♭9 in A minor), else none."""
    root, pcs = chord
    if scale is None:
        scale = {(key_pc + i) % 12 for i in (0, 2, 4, 5, 7, 9, 11)}
    minor = (root + 3) % 12 in pcs
    seventh = 10 if minor or (root + 11) % 12 not in scale else 11
    tension = next((t for t in ((2,) + ((5,) if minor else (1,) if seventh == 10 else ()))
                    if (root + t) % 12 in scale), None)
    order = [(root + (3 if minor else 4)) % 12, (root + 7) % 12, (root + seventh) % 12]
    if tension is not None:
        order.append((root + tension) % 12)
    out, lo = [], 55
    for pc in order[:3]:                        # 3rd, 5th, 7th stacked close
        m = next(x for x in range(lo, lo + 12) if x % 12 == pc)
        out.append(m)
        lo = m + 1
    for pc in order[3:]:                        # the tension tucks inside the octave above the 3rd
        out.append(next(x for x in range(out[0] + 1, out[0] + 13) if x % 12 == pc))
    return sorted(out)


# ---------------- the song (what the bed plays, bar by bar) ----------------
#
# The bed plays a 16-bar song in AABA form: the day's progression one chord
# per bar (two per bar for 8-chord progressions) for A, a bridge for B. The
# loop is the whole song, so the harmony moves inside it, and the notes take
# their chords from the bed's own clock (Bed.label_at), so a change lands on
# the bed's bar line. A song is a tuple of bars; a bar is a tuple of chords;
# a chord is (root pc, pcs).

SONG_FORM = "AABA"
# Progressions each style draws from (the day of the year picks one); styles
# not listed use their day part's progressions.
STYLE_PROGRESSIONS = {"lofi": ("lofi",), "cafe": ("lofi", "doo_wop"),
                      "village": ("pop", "doo_wop", "canon")}
# The B section: a contrasting run that turns back toward the tonic.
# Each B leaves the A section's last chord and ends on V or a chord that falls a fifth into A's first.
BRIDGES = {"pop": ("F#m", "C#m", "D", "E"), "doo_wop": ("D", "E", "C#m", "E"),
           "canon": ("D", "C#m", "Bm", "E"), "lofi": ("D", "E", "C#m", "F#m"),
           "andalusian": ("C", "G", "Dm", "E")}
LATENCY_FRAMES = 2 * 16384      # pipe + player buffer: how far the mixer runs ahead of the ear
WATCHDOG_S = 0.5                # how often the watchdog checks the output device and the pipe
WRITE_STALL_S = 3.0             # a pipe write blocked this long (normal: < 1 s) means the player is stuck
LIMIT_CEIL = 0.8                # the shared limiter: bed plus notes never peak above this ...
LIMIT_ATTACK = 64               # ... reaching it within this many frames ...
LIMIT_RELEASE_S = 0.4           # ... and letting go this slowly; tanh is the last safety
MELODY_LAYER = {"village": "motion", "cafe": "sparkle", "lofi": "motion"}
current = None                  # the receiver's playing Bed (room_state.chord asks it)


def as_song(x):
    """A song from a song, a single chord (four bars of it), or None."""
    if x is None:
        return None
    if isinstance(x[0], int):
        return ((x,),) * 4
    return x


def chord_at(song, bar, beat=0):
    chords = song[bar % len(song)]
    return chords[min(len(chords) - 1, int(beat) * len(chords) // 4)]


def song_plan(part, style, raw, now):
    """(A labels, B labels, name) for a day part and style: the user's held
    progression if they hold one, else the style's (or the part's) choice
    for today."""
    prog = raw.get("progression") if isinstance(raw, dict) else None
    if not isinstance(prog, dict):            # a dark section's minor progression from the conductor
        ov = room_state.overlay().get("progression")
        if isinstance(ov, dict) and ov.get("enabled") and ov.get("preset") in conductor.PROGRESSIONS["dark"]:
            prog = ov
    if isinstance(prog, dict):
        a = tuple(x for x in (prog.get("steps") or []) if x in music.CHORDS) if prog.get("enabled") else ()
        a = a or ("A",)
        b = BRIDGES.get(prog.get("preset")) or (a[2:] + a[:2] if len(a) >= 4 else a)
        return a, tuple(b), prog.get("preset") or "custom"
    names = STYLE_PROGRESSIONS.get(style) or tuple(daypart.PROFILES[part]["progressions"])
    name = names[time.localtime(now).tm_yday % len(names)]
    return tuple(music.PROGRESSIONS[name]), BRIDGES.get(name, tuple(music.PROGRESSIONS[name])), name


def _section(labels):
    """Four bars of `labels`: one chord per bar, two per bar for eight, each
    held two bars for two, and so on."""
    labels = tuple(labels)
    if len(labels) >= 4:
        per = math.ceil(len(labels) / 4)
        return tuple(tuple(labels[i * per:(i + 1) * per]) or (labels[-1],) for i in range(4))
    return tuple((labels[i * len(labels) // 4],) for i in range(4))


def song_labels(a, b):
    return tuple(bar for part in SONG_FORM for bar in _section(a if part == "A" else b))


def song_chords(labels, offset=0):
    """Chord labels (in A) -> a song in the room key (`offset` semitones)."""
    def one(label):
        pcs, root = music.CHORDS[label]
        return (root + offset) % 12, tuple(sorted((p + offset) % 12 for p in pcs))
    return tuple(tuple(one(x) for x in bar) for bar in labels)


def song_for(part, style, cfg=None, now=None):
    """(labels, song) the bed plays now for a deck: the 16-bar song, or four
    bars of one chord while the conductor holds the dominant (or lands on
    the tonic)."""
    now = time.time() if now is None else now
    raw = room_state.load(cfg)
    hold = room_state._dominant_hold(raw, now)
    if hold in music.CHORDS:
        labels = ((hold,),) * 4
    else:
        a, b, _ = song_plan(part, style, raw, now)
        labels = song_labels(a, b)
    off = conductor.fold_offset(room_state.root_offset(cfg))
    return labels, song_chords(labels, off)


def melody_seed(part, style, family, labels, now):
    """Same seed all day for a part's song: you hear the same tune each time
    the part comes round, and learn it."""
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    return zlib.crc32(repr(("melody", day, part, style, family, labels)).encode())


# Melody styles: rhythm cells (8th-note onsets in a bar), register, and how
# the pitch pool is built from a bar's chord.
MELODY = {
    "village": {"cells": ((0, 2, 4, 6), (0, 1, 2, 4, 6), (0, 3, 4, 6), (0, 2, 3, 4), (0, 2, 4, 5, 6)),
                "bridge": ((0, 4), (0, 3, 6), (0, 2, 4)), "lo": 67, "hi": 86, "center": 76},
    "cafe":    {"cells": ((1, 4, 6), (0, 3, 6), (1, 3, 6), (2, 5, 7)),
                "bridge": ((1, 5), (0, 3), (2, 6)), "lo": 69, "hi": 88, "center": 79},
    "lofi":    {"cells": ((0, 3), (2, 5, 6), (1, 4), (0, 2, 5)),
                "bridge": ((0,), (2, 6), (1, 5)), "lo": 64, "hi": 81, "center": 72},
}


def _melody_pool(kind, chord, key_pc, scale=None):
    spec = MELODY[kind]
    root, pcs = chord
    if scale is None:
        scale = {(key_pc + i) % 12 for i in (0, 2, 4, 5, 7, 9, 11)}
    if kind == "village":                       # the key's pentatonic, in the song's mode
        want = pentatonic(key_pc, scale)
    elif kind == "cafe":                        # the chord's colour tones
        want = {m % 12 for m in lofi_chord(chord, key_pc, scale)}
    else:                                       # chord tones and the 9th, when the key has it
        want = set(pcs) | ({(root + 2) % 12} & set(scale))
    return [m for m in range(spec["lo"], spec["hi"] + 1) if m % 12 in want]


def song_melody(song, key_pc, seed, kind):
    """A 16-bar AABA melody as [(8th index 0..127, MIDI, length in 8ths)],
    phrased in two 8-bar periods so it rests twice, not four times.
    A1: a one-bar motif, the motif again a step lower (a sequence), a freer
    bar, and a bar that keeps moving (short notes) into a pickup to A2.
    A2: the same three bars, then the first rest: a long note on the
    chord's 5th or 3rd (never its root or the tonic), so it pauses without
    ending. B: a sparser, higher contrast whose last note leans back (the
    chord's 3rd or 5th). A3: A2 again, closing on the tonic when the closing
    chord holds it (else the chord's root); the harmony itself resolves on
    the loop's downbeat, where A1 returns to the tonic chord. When the section's third bar is the
    tonic chord and its fourth is not (the lofi progression's vi
    turnaround), the rests move to that third bar and the fourth becomes a
    pickup. Strong beats land on chord tones; every note is in the pool."""
    spec = MELODY[kind]
    rng = np.random.default_rng(seed)
    cells = spec["cells"]
    cell_a = cells[int(rng.integers(len(cells)))]
    cell_b = cells[int(rng.integers(len(cells)))]
    cell_c = spec["bridge"][int(rng.integers(len(spec["bridge"])))]
    contour = [int(x) for x in rng.choice([-1, -1, -1, 1, 1, 1, -2, 2], size=8)]

    def pool(bar, step=0):
        return _melody_pool(kind, chord_at(song, bar, step // 2), key_pc, song_scale(song))

    def tones(bar, step=0):
        c = chord_at(song, bar, step // 2)
        p = pool(bar, step)
        return [m for m in p if m % 12 in c[1]] or p

    def near(m, options):
        return min(options, key=lambda x: (abs(x - m), x))

    def move(m, steps, options):
        i = options.index(near(m, options))
        return options[int(np.clip(i + steps, 0, len(options) - 1))]

    def fit(m, bar, step):
        return near(m, tones(bar, step)) if step in (0, 4) or kind == "cafe" else near(m, pool(bar, step))

    def lengths(cell):
        return [((cell[k + 1] if k + 1 < len(cell) else 8) - x) for k, x in enumerate(cell)]

    def pick(bar, step, pcs):
        """Pool notes on the first pitch class in `pcs` the pool has, else
        the chord tones."""
        for pc in pcs:
            hit = [x for x in pool(bar, step) if x % 12 == pc]
            if hit:
                return hit
        return tones(bar, step)

    def rest_pcs(bar, step):                    # a pause that is not an ending
        root, pcs = chord_at(song, bar, step // 2)
        third = (root + 4) % 12 if (root + 4) % 12 in pcs else (root + 3) % 12
        return [pc for pc in ((root + 7) % 12, third) if pc in pcs and pc not in (root, key_pc)]

    def home_pcs(bar, step):                    # the ending
        root, pcs = chord_at(song, bar, step // 2)
        third = (root + 4) % 12 if (root + 4) % 12 in pcs else (root + 3) % 12
        return ([key_pc] if key_pc in pcs else []) + [root, third]

    def motif(bar, start):
        out, m = [], start
        for k, (step, ln) in enumerate(zip(cell_a, lengths(cell_a))):
            m = fit(m if k == 0 else move(m, contour[k], pool(bar, step)), bar, step)
            out.append((bar * 8 + step, m, ln))
        return out

    def body(bar0, bars=3):
        """The A section's opening: motif, sequence, and (bars=3) the freer bar."""
        start = near(spec["center"], tones(bar0))
        notes = motif(bar0, start)
        notes += motif(bar0 + 1, move(start, -1, pool(bar0 + 1)))
        if bars == 3:
            m = notes[-1][1]
            for k, (step, ln) in enumerate(zip(cell_b, lengths(cell_b))):
                m = fit(move(m, contour[(k + 3) % 8], pool(bar0 + 2, step)), bar0 + 2, step)
                notes.append(((bar0 + 2) * 8 + step, m, ln))
        return notes

    def moving(bar, m, target):
        """A bar of short notes (2 8ths at most) ending in an 8th-note pickup
        a step from `target`, the next bar's first note."""
        out = []
        steps = [s for s in cell_a if s < 7]
        way = 1 if m < spec["center"] else -1
        for k, step in enumerate(steps):          # walk toward the target, then around it
            if target != m:
                way = 1 if target > m else -1
            nxt_m = fit(move(m, way, pool(bar, step)), bar, step)
            if nxt_m == m:                        # the range's edge: turn
                way = -way
                nxt_m = fit(move(m, way, pool(bar, step)), bar, step)
            m = nxt_m
            nxt = steps[k + 1] if k + 1 < len(steps) else 7
            out.append((bar * 8 + step, m, min(2, nxt - step)))
        p = fit(move(target, 1 if m >= target else -1, pool(bar, 7)), bar, 7)
        out.append((bar * 8 + 7, p, 1))
        return out

    def cadence(bar, m, pcs, then=None):
        """A long note from beat 2 near `m`, approached from `m`'s side on the
        downbeat. When the bar changes chord on beat 3 (`then`: the second
        chord's tones), the long note stops there and a last note takes a
        tone of the new chord, so nothing is held across the change."""
        land = near(m, pick(bar, 2, pcs))
        a = fit(move(land, 1 if m >= land else -1, pool(bar)), bar, 0)   # from m's side
        if not then:
            return [(bar * 8, a, 2), (bar * 8 + 2, land, 6)]
        return [(bar * 8, a, 2), (bar * 8 + 2, land, 2), (bar * 8 + 4, near(land, pick(bar, 4, then)), 4)]

    def shift(notes, by):
        return [(i + by * 8, m, ln) for i, m, ln in notes]

    early = chord_at(song, 2)[0] == key_pc and chord_at(song, 3)[0] != key_pc
    rest_bar = 2 if early else 3                # in the section

    b = []
    m = move(near(spec["center"], tones(8)), 3, pool(8))
    for bar in range(8, 12):
        cell = cell_c if bar < 11 else (0, 4)
        for k, (step, ln) in enumerate(zip(cell, lengths(cell))):
            m = fit(move(m, contour[(bar + k) % 8], pool(bar, step)), bar, step)
            if bar == 11 and step == 4:         # lean back toward A
                m = near(m - 1, pick(bar, step, rest_pcs(bar, step)))
            b.append((bar * 8 + step, m, ln))

    head = body(0, rest_bar)                    # A's bars before the rest
    first = head[0][1]
    a1 = body(0) + moving(3, body(0)[-1][1], first)

    def a_section(bar0, pcs, target):
        out = shift(head, bar0)
        bar = bar0 + rest_bar
        then = list(pcs(bar, 4)) if len(song[bar % len(song)]) > 1 else None
        out += cadence(bar, out[-1][1], list(pcs(bar, 2)), then)
        if early:                               # the turnaround bar is a pickup
            out += moving(bar0 + 3, out[-1][1], target)
        return out

    a2 = a_section(4, rest_pcs, b[0][1])
    a3 = a_section(12, home_pcs, first)
    return _anticipate(a1 + a2 + b + a3, rest_bar, seed, kind)


# Anticipations: the chance that a strong-beat note in A's opening bars comes
# an 8th early and ties over the beat. Cafe already sits off the beat.
SYNCOPATION = {"village": 0.25, "cafe": 0.15, "lofi": 0.2}


def _anticipate(mel, rest_bar, seed, kind):
    """Push some beat-3 and bar-3 notes of A's opening bars an 8th early,
    the same in all three A sections, so A still repeats itself. Only into
    an empty 8th; the note before ends where the pushed note starts. The
    motif's beat 3 moves in both motif bars or neither, so bar 2 still
    sequences bar 1. Never the section's first note or a cadence note
    (those come after the opening bars). Deterministic for a seed."""
    rng = np.random.default_rng(seed ^ zlib.crc32(b"syncopation"))
    rate = SYNCOPATION[kind]
    starts = (0, 32, 96)                             # A1, A2, A3
    at = {i for i, _, _ in mel}

    def free(p):                                     # p and the 8th before it, in every A
        return all(s + p in at and s + p - 1 not in at for s in starts)

    groups = [(4, 12)] + ([(16,), (20,)] if rest_bar == 3 else [])
    move = set()
    for g in groups:
        if all(free(p) for p in g) and rng.random() < rate:
            move.update(s + p for s in starts for p in g)
    if not move:
        return mel
    out = list(mel)
    for k, (i, m, ln) in enumerate(mel):
        if i in move:
            out[k] = (i - 1, m, ln + 1)
            pi, pm, pln = out[k - 1]
            out[k - 1] = (pi, pm, pln - 1)
    return out


# Grace notes (acciaccaturas) on the song melody: how many per section, by
# style. A1 stays plain so the tune is heard first; the decoration grows on
# each return (A2 one or two, B at most one, A3 about one a bar).
GRACE = {
    "village": {"a2": (1, 2), "b": 0.5, "a3": 0.75, "below": 0.5},
    "cafe":    {"a2": (1, 2), "b": 0.5, "a3": 0.75, "below": 0.6},
    "lofi":    {"a2": (1, 1), "b": 0.0, "a3": 0.4,  "below": 1.0},   # a slide up from a semitone below
}
GRACE_MS = 70           # a grace note's length; it ends as its main note starts
GRACE_MS_SLOW = 110     # for leads with a slow attack (flute)
GRACE_VEL = 0.55        # times the main note's velocity


def ornaments(mel, key_pc, seed, kind):
    """Grace notes for `mel` (song_melody's output) as
    {main note's 8th index: (MIDI, which side: -1 below / 1 above)}.
    A neighbour one step away in the key's major scale (lofi: a semitone
    below, a slide), never the main note's or the previous note's pitch,
    and inside the style's range. Deterministic for a seed."""
    spec, g = MELODY[kind], GRACE[kind]
    rng = np.random.default_rng(seed ^ zlib.crc32(b"ornament"))
    scale = {(key_pc + i) % 12 for i in (0, 2, 4, 5, 7, 9, 11)}
    prev = {mel[k][0]: mel[k - 1][1] for k in range(1, len(mel))}
    if mel:
        prev[mel[0][0]] = mel[-1][1]                 # the loop: the last note comes before the first

    def neighbour(index, m):
        below = rng.random() < g["below"]
        if kind == "lofi":
            options = [m - 1]
        else:
            down = next((x for x in range(m - 1, m - 4, -1) if x % 12 in scale), None)
            up = next((x for x in range(m + 1, m + 4) if x % 12 in scale), None)
            options = [down, up] if below else [up, down]
        for x in options:
            if x is not None and spec["lo"] <= x <= spec["hi"] and x != prev.get(index):
                return x, (-1 if x < m else 1)
        return None

    def candidates(lo, hi):                          # notes worth decorating: a quarter or longer
        return [(i, m) for i, m, ln in mel if lo <= i < hi and ln >= 2]

    out = {}

    def add(i, m):
        hit = neighbour(i, m)
        if hit is not None:
            out[i] = hit

    a2 = candidates(32, 64)
    n2 = int(rng.integers(g["a2"][0], g["a2"][1] + 1))
    for k in sorted(rng.choice(len(a2), size=min(n2, len(a2)), replace=False)) if a2 else ():
        add(*a2[k])
    b = candidates(64, 96)
    if b and rng.random() < g["b"]:
        add(*b[int(rng.integers(len(b)))])
    a3 = dict(candidates(96, 128))
    for i in [i for i in out if 32 <= i < 64]:       # A3 keeps A2's graces ...
        if i + 64 in a3:
            add(i + 64, a3[i + 64])
    for bar in range(12, 16):                        # ... and adds about one a bar
        here = [(i, m) for i, m in a3.items() if i // 8 == bar and i not in out]
        if here and not any(i // 8 == bar for i in out) and rng.random() < g["a3"]:
            add(*here[int(rng.integers(len(here)))])
    spare = [(i, m) for i, m in a3.items() if i not in out]
    while sum(i >= 96 for i in out) < sum(32 <= i < 64 for i in out) and spare:   # never fewer than A2
        add(*spare.pop(int(rng.integers(len(spare)))))
    return out


def grace_ms(lead):
    return GRACE_MS_SLOW if lead == "flute" else GRACE_MS


def _grace(buf, pos, m, lead, vel):
    """A grace note ending as the main note at frame `pos` starts."""
    ms = grace_ms(lead)
    n = int(ms / 1000 * SR)
    _note(buf, pos - n, m, lead, ms / 1000, vel * GRACE_VEL, damp_s=ms / 2000)


# Turns and mordents. They re-strike the main pitch, so they replace the main
# note with a figure whose notes of one pitch never overlap (on the additive
# path two copies would sum at a random phase; on the SoundFont the earlier
# note-off would cut the re-strike). Chance per section; A1 stays plain.
FIGURES = {
    "village": {"turn": 0.5, "mordent": 0.6},
    "cafe":    {"turn": 0.5, "mordent": 0.0},
    "lofi":    {"turn": 0.25, "mordent": 0.0},
}
FIGURE_MS = 85          # one quick note of a figure
FIGURE_MS_SLOW = 110    # for leads with a slow attack (flute)
CUT_FADE_S = 0.025      # a cut-short main note fades over this, so it does not click


def figures(mel, key_pc, seed, kind, skip=()):
    """Turns (notes of 4+ 8ths, in the note's second half) and, for village,
    mordents (at the attack) on `mel`, as {main 8th index: ("turn", upper,
    lower) or ("mordent", upper)}. Neighbours are the next steps of the key's
    major scale, inside the style's range. Never on an index in `skip` (the
    grace notes) or on A3's closing note. A3 keeps A2's figures where it
    repeats A2. Deterministic for a seed."""
    spec, f = MELODY[kind], FIGURES[kind]
    rng = np.random.default_rng(seed ^ zlib.crc32(b"figure"))
    scale = [m for m in range(spec["lo"] - 3, spec["hi"] + 4) if m % 12 in {(key_pc + i) % 12 for i in (0, 2, 4, 5, 7, 9, 11)}]
    ends = [i for i, _, ln in mel if i >= 96 and ln >= 4]   # the closing note (4 when it follows a chord change)
    final = ends[-1] if ends else None
    lens = {i: (m, ln) for i, m, ln in mel}

    def up(m):
        return next(x for x in scale if x > m)

    def down(m):
        return next(x for x in reversed(scale) if x < m)

    def fits(*xs):
        return all(spec["lo"] <= x <= spec["hi"] for x in xs)

    out = {}

    def turn_ok(i):
        m, ln = lens[i]
        return ln >= 4 and i not in skip and i != final and i not in out and fits(up(m), down(m))

    def mordent_ok(i):
        m, ln = lens[i]
        return ln >= 2 and i not in skip and i != final and i not in out and fits(up(m))

    def one(lo, hi, ok, chance):
        cands = [i for i in lens if lo <= i < hi and ok(i)]
        if cands and rng.random() < chance:
            return cands[int(rng.integers(len(cands)))]
        return None

    for name, ok in (("turn", turn_ok), ("mordent", mordent_ok)):
        if not f[name]:
            continue
        a2 = one(32, 64, ok, f[name])
        b = one(64, 96, ok, f[name]) if name == "turn" else None
        a3 = [a2 + 64] if a2 is not None and a2 + 64 in lens and ok(a2 + 64) else []
        extra = one(96, 128, lambda i: ok(i) and i not in a3, f[name])
        for i in [a2, b, *a3, extra]:
            if i is not None:
                m = lens[i][0]
                out[i] = ("turn", up(m), down(m)) if name == "turn" else ("mordent", up(m))
    return out


def figure_ms(lead):
    return FIGURE_MS_SLOW if lead == "flute" else FIGURE_MS


def figure_notes(m, fig, written_s, sounding_s, lead):
    """A figure on main note `m` as [(start s, MIDI, length s, velocity
    scale, cut)]: `cut` notes end early and fade. `written_s` is the note's
    written length, `sounding_s` how long the main note would ring."""
    t = figure_ms(lead) / 1000
    if fig[0] == "turn":
        _, hi, lo = fig
        s = max(t, min(written_s / 2, written_s - 4 * t))
        return [(0.0, m, s, 1.0, True), (s, hi, t, 0.7, True), (s + t, m, t, 0.75, True),
                (s + 2 * t, lo, t, 0.7, True), (s + 3 * t, m, max(t, sounding_s - s - 3 * t), 0.8, False)]
    _, hi = fig
    return [(0.0, m, t, 1.0, True), (t, hi, t, 0.75, True), (2 * t, m, max(t, sounding_s - 2 * t), 0.85, False)]


def _figure(buf, pos, m, fig, written_s, sounding_s, lead, vel):
    for start, x, length, scale, cut in figure_notes(m, fig, written_s, sounding_s, lead):
        _note(buf, pos + int(start * SR), x, lead, length, vel * scale,
              damp_s=max(0.0, length - CUT_FADE_S) if cut else None)


# ---------------- stems (pure numpy) ----------------

def loop_frames(bpm):
    """Frames in four bars at `bpm` (the unit every loop is a multiple of)."""
    return int(round(BEATS * 60.0 / float(bpm) * SR))


def song_frames(bpm, song):
    return loop_frames(bpm) * max(1, len(song) // 4)


def _cyc(f, n):
    """`f` nudged to a whole number of cycles per n-frame loop."""
    return max(1, round(f * n / SR)) * SR / n


def _place(buf, start, sig):
    """Add `sig` into the loop `buf` at `start`, wrapping the tail."""
    n = len(buf)
    start %= n
    sig = sig[:n]
    first = min(len(sig), n - start)
    buf[start:start + first] += sig[:first]
    if first < len(sig):
        buf[:len(sig) - first] += sig[first:]


def _pluck(midi, kind, length_s):
    t = np.arange(int(length_s * SR)) / SR
    f = synth.freq(midi)
    out = np.zeros(t.size)
    for ratio, amp, dec in PLUCKS[kind]:
        if f * ratio < SR / 2.2:
            out += amp * np.sin(2 * np.pi * f * ratio * t) * np.exp(-t / dec)
    att = int(0.06 * SR) if kind == "flute" else int(0.004 * SR)
    out[:att] *= np.linspace(0.0, 1.0, att)
    if kind in ("ep", "vibes"):
        out *= 1.0 + 0.18 * np.sin(2 * np.pi * 5.0 * t)
    return out


def _circular_reverb(mono, wet, decay_s):
    """Stereo reverb whose tail wraps into the loop head."""
    n = len(mono)
    irl, irr = synth.make_ir(decay_s=min(decay_s, n / SR * 0.8), predelay_ms=30, brightness=0.35)
    spec = np.fft.rfft(mono)
    wl = np.fft.irfft(spec * np.fft.rfft(irl[:n], n), n)
    wr = np.fft.irfft(spec * np.fft.rfft(irr[:n], n), n)
    return np.stack([mono * (1 - wet) + wl * wet * 0.7,
                     mono * (1 - wet) + wr * wet * 0.7], axis=1)


_collect = None         # notes for the SoundFont while a SoundFont render runs


def _note(buf, pos, midi, kind, length_s, vel, damp_s=None):
    """Play one note into `buf` at frame `pos`: the additive instrument now,
    or, during a SoundFont render, collected for FluidSynth (_flush)."""
    if _collect is not None:
        _collect.append((int(pos) % len(buf), int(midi), float(length_s), float(vel), kind))
        return
    if kind == "upright":
        sig = _upright(midi, length_s)
    elif kind == "sine_bass":
        sig = _pluck(midi, "sine", length_s)
    elif kind == "bowed_bass":
        t = np.arange(int(length_s * SR)) / SR
        f = synth.freq(midi)
        sig = (np.sin(2 * np.pi * f * t) + 0.3 * np.sin(2 * np.pi * 3 * f * t)
               + 0.12 * np.sin(2 * np.pi * 5 * f * t)) * np.sin(np.pi * np.clip(t / t[-1], 0, 1)) ** 1.2
    else:
        sig = _pluck(midi, kind, length_s)
    if damp_s is not None and sig.size > int(damp_s * SR):
        d = int(damp_s * SR)
        sig[d:] *= np.linspace(1.0, 0.0, sig.size - d)
    _place(buf, pos, sig * vel)


def _flush(buf):
    """Add the collected notes, rendered by FluidSynth, to `buf`."""
    global _collect
    if _collect:
        buf += soundfont.render(_collect, len(buf))
        _collect = []


def render_stem(family, layer, song, bpm, style="ambient", key_pc=9, seed=0, sf=False):
    """One seamless stereo loop (float32, peak STEM_PEAK) of `layer` for
    `song` (a song, a single chord, or None for chordless layers) in
    `family`'s colour at `bpm`, in `style`. `seed` picks the melody. With
    `sf`, pitched notes and the drums play through the SoundFont;
    if FluidSynth fails, the additive instruments play instead."""
    global _collect
    if sf:
        _collect = []
        try:
            return _render_stem(family, layer, song, bpm, style, key_pc, seed)
        except Exception as e:
            soundfont.last_error = f"{layer}: {e}"
        finally:
            _collect = None
    return _render_stem(family, layer, song, bpm, style, key_pc, seed)


def _render_stem(family, layer, song, bpm, style="ambient", key_pc=9, seed=0):
    song = as_song(song)
    if style == "lofi":
        return _render_lofi(family, layer, song, bpm, key_pc, seed)
    if style == "village":
        return _render_village(family, layer, song, bpm, key_pc, seed)
    if style == "pulse":
        return _render_pulse(family, layer, song, bpm, key_pc)
    if style == "cafe":
        return _render_cafe(family, layer, song, bpm, key_pc, seed)
    fam = FAMILY.get(family, FAMILY["keys"])
    n = song_frames(bpm, song)
    bars = len(song)
    beat = loop_frames(bpm) // BEATS
    eighth = beat // 2
    rng = np.random.default_rng(zlib.crc32(repr((family, layer, song, bpm)).encode()))
    buf = np.zeros(n)
    if layer == "pad":
        _sustain(buf, song, beat, lambda c: voicing("pad", c), fam["bright"], 6, sf_kind="pad")
        _flush(buf)
        t = np.arange(n) / SR
        buf *= 1.0 + 0.15 * np.sin(2 * np.pi * _cyc(1.0 / (loop_frames(bpm) / SR), n) * t)
    elif layer == "bass":
        for bar in range(bars):
            root, fifth = voicing("bass", chord_at(song, bar))
            _note(buf, bar * 4 * beat, root, "sine_bass", 2.2, 0.9)
            if _collect is None:                       # the additive bass's octave shimmer
                _note(buf, bar * 4 * beat, root + 12, "sine_bass", 1.2, 0.27)
            if len(song[bar % bars]) > 1:
                _note(buf, bar * 4 * beat + 2 * beat, voicing("bass", chord_at(song, bar, 2))[0], "sine_bass", 1.6, 0.7)
            elif bar % 2 == 1:
                _note(buf, bar * 4 * beat + 2 * beat, fifth, "sine_bass", 1.6, 0.5)
    elif layer == "motion":
        per_bar = 8 // fam["every"]
        for bar in range(bars):
            for i in range(per_bar):
                notes = voicing("motion", chord_at(song, bar, i * fam["every"] // 2))
                seq = notes + notes[-2:0:-1] if len(notes) > 2 else notes
                m = seq[(bar * per_bar + i) % len(seq)]
                vel = (1.0 if i == 0 else 0.72) * rng.uniform(0.85, 1.0)
                _note(buf, (bar * 8 + i * fam["every"]) * eighth, m, fam["pluck"], fam["decay"] * 0.6, vel)
    else:
        sixteenth = beat // 4
        for pos in sorted(rng.choice(bars * 16, size=5 * bars // 4, replace=False)):
            bar, step = divmod(int(pos), 16)
            m = int(rng.choice(voicing("sparkle", chord_at(song, bar, step // 4))))
            vel = rng.uniform(0.6, 1.0)
            for tap in range(3):
                _note(buf, int(pos) * sixteenth + tap * int(0.375 * SR), m, "bell", 2.5, vel * (0.35 ** tap))
    _flush(buf)
    stereo = _circular_reverb(buf, fam["wet"], fam["decay"])
    pan = {"pad": 0.0, "bass": 0.0, "motion": -0.25, "sparkle": 0.3}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)


def _sustain(buf, song, beat, voices, bright, harmonics, gain=1.0, sf_kind="pad"):
    """Held chords, one segment per chord slot, each fading in over 0.3 s and
    ringing 1.2 s past its slot so the change is a smooth voice-leading blur
    rather than a cut."""
    n = len(buf)
    bar_len = 4 * beat
    for bar in range(len(song)):
        chords = song[bar]
        slot = bar_len // len(chords)
        for j, chord in enumerate(chords):
            if _collect is not None:                   # the SoundFont holds the chord itself
                for m in voices(chord):
                    _note(buf, bar * bar_len + j * slot, m, sf_kind, slot / SR + 0.15, 0.7 * gain)
                continue
            length = slot + int(1.2 * SR)
            t = np.arange(length) / SR
            env = np.minimum(1.0, t / 0.3) * np.where(t < slot / SR, 1.0, np.exp(-(t - slot / SR) / 0.35))
            seg = np.zeros(length)
            notes = voices(chord)
            for m in notes:
                f = synth.freq(m)
                for det in (1.0, 1.003):
                    for h in range(1, harmonics + 1):
                        if f * det * h > 5000:
                            break
                        seg += (bright ** (h - 1)) / h * np.sin(2 * np.pi * f * det * h * t)
            _place(buf, bar * bar_len + j * slot, seg * env * gain / len(notes))


def _swung(step16, sixteenth, swing):
    """Frame of 16th-note `step16`, the off 16ths pushed late by the swing."""
    pos = step16 * sixteenth
    if step16 % 2 == 1:
        pos += int((swing - 0.5) * 2 * sixteenth)
    return pos


def _noise(rng, seconds):
    return rng.standard_normal(int(seconds * SR))


def _kick():
    t = np.arange(int(0.45 * SR)) / SR
    f = 50.0 + 75.0 * np.exp(-t / 0.04)
    body = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t / 0.22)
    return body + 0.15 * np.exp(-t / 0.004) * np.sin(2 * np.pi * 1800 * t)


def _snare(rng):
    t = np.arange(int(0.3 * SR)) / SR
    n = _noise(rng, 0.3)
    band = synth.lowpass_fft(n, 5500, 2) - synth.lowpass_fft(n, 1200, 2)
    return 0.6 * band * np.exp(-t / 0.11) + 0.5 * np.sin(2 * np.pi * 190 * t) * np.exp(-t / 0.06)


def _hat(rng):
    t = np.arange(int(0.12 * SR)) / SR
    n = _noise(rng, 0.12)
    return (n - synth.lowpass_fft(n, 7000, 2)) * np.exp(-t / 0.03)


def _upright(midi, length_s=1.4):
    t = np.arange(int(length_s * SR)) / SR
    f = synth.freq(midi)
    sig = (np.sin(2 * np.pi * f * t) + 0.35 * np.sin(2 * np.pi * 2 * f * t)
           + 0.1 * np.sin(2 * np.pi * 3 * f * t)) * np.exp(-t / 0.7)
    att = int(0.012 * SR)
    sig[:att] *= np.linspace(0.0, 1.0, att)
    return sig


TONE_IN_PEAK = 0.6      # level into the saturator: tanh(0.6 x 1.5) only rounds the peaks


def _tone(stereo, cutoff, drive):
    """Lofi tone: circular low-pass, then gentle tape-ish saturation. The
    signal is brought to TONE_IN_PEAK first: the reverb's gain varies by
    layer (peaks of 4x-40x full scale), and driving that straight into the
    saturator clipped it into fuzz."""
    for c in range(stereo.shape[1]):
        stereo[:, c] = synth.lowpass_fft(stereo[:, c], cutoff, 2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return np.tanh(stereo * (TONE_IN_PEAK / peak) * drive) / drive


def _render_lofi(family, layer, song, bpm, key_pc, seed=0):
    fam = FAMILY.get(family, FAMILY["keys"])
    n = loop_frames(bpm) if song is None else song_frames(bpm, song)
    beat = loop_frames(bpm) // BEATS
    six = beat // 4
    sw = LOFI["swing"]
    rng = np.random.default_rng(zlib.crc32(repr(("lofi", family, layer, song, bpm, key_pc, seed)).encode()))
    human = int(0.006 * SR)
    buf = np.zeros(n)
    bars = BEATS // 4 if song is None else len(song)

    def at(bar, step):
        return bar * 16 * six + _swung(step, six, sw) + int(rng.integers(-human, human + 1))

    if layer == "beat":
        kick, hat = _kick(), None
        sf = _collect is not None                     # the bank's Jazz kit, under the same tone
        for bar in range(bars):
            kicks = {0: 1.0, 10: 0.8}
            if bar % 2 == 1:
                kicks[7] = 0.45
            if bar == bars - 1:
                kicks[14] = 0.55
            snares = {4: 1.0, 12: 1.0}
            if bar == bars - 1:
                snares[15] = 0.3
            for step, vel in kicks.items():
                if sf:
                    _note(buf, at(bar, step), 0, "jazz_kick", 0.3, vel)
                else:
                    _place(buf, at(bar, step), kick * vel)
            for step, vel in snares.items():
                if sf:
                    _note(buf, at(bar, step), 0, "jazz_snare", 0.3, vel * 0.8)
                else:
                    _place(buf, at(bar, step), _snare(rng) * vel * 0.8)
            for step in range(16):
                if step % 2 == 0 or rng.random() < 0.3:
                    vel = (0.55 if step % 4 == 0 else 0.4) if step % 2 == 0 else 0.18
                    if sf:
                        _note(buf, at(bar, step), 0, "jazz_hat", 0.15, vel)
                    else:
                        _place(buf, at(bar, step), _hat(rng) * vel)
        _flush(buf)
        stereo = _circular_reverb(buf, 0.12, 0.9)
        stereo = _tone(stereo, LOFI["drum_cutoff_hz"], LOFI["drive"])
    elif layer == "dust":
        k = int(7 * n / SR)
        for pos in rng.integers(0, n, size=k):
            length = int(rng.integers(int(0.0008 * SR), int(0.003 * SR)))
            click = rng.standard_normal(length) * np.exp(-np.arange(length) / (length / 3))
            _place(buf, int(pos), click * min(1.0, rng.pareto(3.0) * 0.4 + 0.1))
        hiss = synth.lowpass_fft(rng.standard_normal(n), 5000, 2) * 0.05
        stereo = np.stack([buf + hiss, np.roll(buf, n // 3) + np.roll(hiss, n // 2)], axis=1)
    else:
        if layer == "pad":                       # Rhodes comping
            for bar in range(bars):
                two = len(song[bar]) > 1
                hits = ((0, 0.9, 2.4), (8, 0.8, 1.6)) if two else ((0, 0.9, 2.4), (6 if bar % 2 else 10, 0.62, 1.4))
                for step, vel, length in hits:
                    start = at(bar, step)
                    voices = lofi_chord(chord_at(song, bar, step // 4), key_pc, song_scale(song))
                    for j, m in enumerate(voices):
                        _note(buf, start + j * int(0.005 * SR), m, "ep", length, vel / len(voices))
        elif layer == "bass":                    # upright
            for bar in range(bars):
                root = _in_range(chord_at(song, bar)[0], 36, 47)[0]
                _note(buf, at(bar, 0), root, "upright", 1.4, 1.0)
                if len(song[bar]) > 1:
                    _note(buf, at(bar, 8), _in_range(chord_at(song, bar, 2)[0], 36, 47)[0], "upright", 0.9, 0.8)
                elif bar % 2 == 1:
                    _note(buf, at(bar, 10), root + 7, "upright", 0.9, 0.7)
                if bar % 4 == 3:                 # a pickup into the next phrase
                    _note(buf, at(bar, 14), root + 12, "upright", 0.6, 0.5)
        else:                                    # the song's melody, sparse and swung
            mel = song_melody(song, key_pc, seed, "lofi")
            graces = ornaments(mel, key_pc, seed, "lofi")
            figs = figures(mel, key_pc, seed, "lofi", skip=graces)
            for index, m, length in mel:
                bar, step8 = divmod(index, 8)
                pos, vel = at(bar, step8 * 2), rng.uniform(0.75, 0.95)
                dur = max(0.8, length * beat / 2 / SR * 1.3)
                if index in figs:
                    _figure(buf, pos, m, figs[index], length * beat / 2 / SR, dur, fam["pluck"], vel)
                else:
                    _note(buf, pos, m, fam["pluck"], dur, vel)
                if index in graces:
                    _grace(buf, pos, graces[index][0], fam["pluck"], vel)
        _flush(buf)
        stereo = _circular_reverb(buf, 0.25, 2.5)
        stereo = _tone(stereo, LOFI["cutoff_hz"], LOFI["drive"])
    pan = {"pad": -0.1, "bass": 0.0, "motion": 0.25, "beat": 0.0, "dust": 0.0}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)





def _shaker(rng):
    t = np.arange(int(0.09 * SR)) / SR
    n = rng.standard_normal(t.size)
    hp = n - synth.lowpass_fft(n, 6000, 2)
    env = np.minimum(1.0, t / 0.008) * np.exp(-t / 0.035)
    return hp * env


def _woodblock():
    t = np.arange(int(0.08 * SR)) / SR
    return (np.sin(2 * np.pi * 1050 * t) + 0.5 * np.sin(2 * np.pi * 1720 * t)) * np.exp(-t / 0.025)


def _render_village(family, layer, song, bpm, key_pc, seed=0):
    n = loop_frames(bpm) if song is None else song_frames(bpm, song)
    beat = loop_frames(bpm) // BEATS
    six = beat // 4
    eighth = beat // 2
    sw = VILLAGE["swing"]
    rng = np.random.default_rng(zlib.crc32(repr(("village", family, layer, song, bpm, key_pc, seed)).encode()))
    human = int(0.004 * SR)
    buf = np.zeros(n)
    bars = BEATS // 4 if song is None else len(song)

    def at8(index):                                   # 8th-note index across the loop
        bar, step = divmod(index, 8)                  # off-8ths land at `sw` of the beat
        late = int((sw - 0.5) * beat) if step % 2 else 0
        return bar * 16 * six + step * eighth + late + int(rng.integers(-human, human + 1))

    if layer == "pad":                                # "pah": pizzicato chord on 2 and 4
        for bar in range(bars):
            for b in (1, 3):
                voices = sorted(next(m for m in range(60, 72) if m % 12 == pc) for pc in chord_at(song, bar, b)[1])
                for j, m in enumerate(voices):
                    _note(buf, at8(bar * 8 + b * 2) + j * int(0.004 * SR), m, "pizz", 0.6, 0.8 / len(voices))
        wet, decay = 0.2, 1.6
    elif layer == "bass":                             # "oom": root and fifth on 1 and 3
        for bar in range(bars):
            root = _in_range(chord_at(song, bar)[0], 40, 51)[0]
            _note(buf, at8(bar * 8), root, "pizz", 0.9, 1.0)
            if len(song[bar]) > 1:
                third = _in_range(chord_at(song, bar, 2)[0], 40, 51)[0]
            else:
                third = root + 7 if root + 7 <= 55 else root - 5
            _note(buf, at8(bar * 8 + 4), third, "pizz", 0.8, 0.8)
        wet, decay = 0.15, 1.2
    elif layer == "motion":                           # the melody
        lead = VILLAGE["lead"].get(family, "toypiano")
        mel = song_melody(song, key_pc, seed, "village")
        graces = ornaments(mel, key_pc, seed, "village")
        figs = figures(mel, key_pc, seed, "village", skip=graces)
        for index, m, length in mel:
            dur = max(0.35, length * eighth / SR * 1.4)
            pos, vel = at8(index), rng.uniform(0.8, 1.0)
            if index in figs:
                _figure(buf, pos, m, figs[index], length * eighth / SR, dur, lead, vel)
            else:
                _note(buf, pos, m, lead, dur, vel)
            if index in graces:
                _grace(buf, pos, graces[index][0], lead, vel)
        wet, decay = 0.25, 2.0
    elif layer == "sparkle":                          # glockenspiel twinkles in every other bar
        for bar in range(1, bars, 2):
            high = sorted(m for pc in chord_at(song, bar)[1] for m in _in_range(pc, 81, 93))
            for step in sorted(rng.choice(range(1, 8), size=2, replace=False)):
                _note(buf, at8(bar * 8 + int(step)), int(rng.choice(high)), "glock", 1.2, 0.7)
        wet, decay = 0.35, 2.5
    else:                                             # shaker 8ths, woodblock on 2 and 4
        block = _woodblock()
        sf = _collect is not None                     # the bank's shaker and wood block
        for index in range(bars * 8):
            accent = 0.75 if index % 2 else 0.45       # the bounce: "ch-CHK"
            if sf:
                _note(buf, at8(index), 0, "shaker", 0.1, accent)
            else:
                _place(buf, at8(index), _shaker(rng) * accent)
            if index % 8 in (2, 6):
                if sf:
                    _note(buf, at8(index), 0, "woodblock", 0.1, 0.3)
                else:
                    _place(buf, at8(index), block * 0.3)
        wet, decay = 0.12, 0.9
    _flush(buf)
    stereo = _circular_reverb(buf, wet, decay)
    pan = {"pad": -0.2, "bass": 0.0, "motion": 0.15, "sparkle": 0.35, "beat": 0.1}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)





def _rim():
    """A cross-stick click."""
    t = np.arange(int(0.05 * SR)) / SR
    tone = np.sin(2 * np.pi * 1750 * t) * np.exp(-t / 0.012)
    click = np.random.default_rng(5).standard_normal(t.size)
    click = (click - synth.lowpass_fft(click, 3000, 2)) * np.exp(-t / 0.004)
    return 0.6 * tone + 0.5 * click


def _brush(rng, accent):
    """A brush on the snare: a short swish, sharper on 2 and 4."""
    t = np.arange(int(0.3 * SR)) / SR
    x = rng.standard_normal(t.size)
    x = synth.lowpass_fft(x, 7000, 2) - synth.lowpass_fft(x, 1500, 2)
    att = 0.012 if accent else 0.07
    return x * np.minimum(1.0, t / att) * np.exp(-t / (0.09 if accent else 0.16))


def _room(mono, wet, decay_s):
    """Like _circular_reverb, but with the tail level-matched to the dry
    signal first, so `wet` is a real ratio and plucks keep their attack
    (the raw tail runs 4-40x the dry level and washes them out)."""
    tail = _circular_reverb(mono, 1.0, decay_s)
    dry = float(np.sqrt(np.mean(mono ** 2))) or 1.0
    tail *= dry / (float(np.sqrt(np.mean(tail ** 2))) or 1.0)
    return mono[:, None] * (1.0 - wet) + tail * wet


def _render_cafe(family, layer, song, bpm, key_pc, seed=0):
    n = loop_frames(bpm) if song is None else song_frames(bpm, song)
    beat = loop_frames(bpm) // BEATS
    eighth = beat // 2
    rng = np.random.default_rng(zlib.crc32(repr(("cafe", family, layer, song, bpm, key_pc, seed)).encode()))
    human = int(0.004 * SR)
    buf = np.zeros(n)
    bars = BEATS // 4 if song is None else len(song)

    def at8(index):                                   # straight 8ths, a little human
        return index * eighth + int(rng.integers(-human, human + 1))

    if layer == "pad":                                # a soft sustained 7th chord
        _sustain(buf, song, beat, lambda c: [_in_range(c[0], 48, 59)[0]] + lofi_chord(c, key_pc, song_scale(song)), 0.3, 4,
                 sf_kind="strings")
        wet, decay = 0.35, 2.5
    elif layer == "bass":                             # root on 1, fifth on 3, with pickups
        for bar in range(bars):
            r1 = _in_range(chord_at(song, bar)[0], 40, 51)[0]
            r3 = _in_range(chord_at(song, bar, 2)[0], 40, 51)[0]
            nxt = _in_range(chord_at(song, bar + 1)[0], 40, 51)[0]
            fifth = r3 + 7 if r3 == r1 else r3
            for step, m, vel, length in ((0, r1, 1.0, 0.75), (3, fifth, 0.55, 0.3),
                                         (4, fifth, 0.85, 0.75), (7, nxt, 0.5, 0.3)):
                _note(buf, at8(bar * 8 + step), m, "upright", length, vel)
        wet, decay = 0.12, 1.2
    elif layer == "motion":                           # nylon guitar on the clave
        for rep in range(bars // 2):
            for k, step in enumerate(CAFE["clave8"]):
                voices = lofi_chord(chord_at(song, rep * 2 + step // 8, (step % 8) // 2), key_pc, song_scale(song))
                vel = (0.95 if step % 2 else 0.75) * rng.uniform(0.9, 1.0)
                for j, m in enumerate(voices):        # a quick roll, low string first
                    _note(buf, at8(rep * 16 + step) + j * int(0.009 * SR), m, "nylon", 0.45, vel / 2.0,
                          damp_s=0.32)
        wet, decay = 0.2, 1.5
    elif layer == "sparkle":                          # the melody
        lead = CAFE["lead"].get(family, "vibes")
        mel = song_melody(song, key_pc, seed, "cafe")
        graces = ornaments(mel, key_pc, seed, "cafe")
        figs = figures(mel, key_pc, seed, "cafe", skip=graces)
        for index, m, length in mel:
            dur = max(0.5, length * eighth / SR * 1.2)
            pos, vel = at8(index), rng.uniform(0.8, 1.0)
            if index in figs:
                _figure(buf, pos, m, figs[index], length * eighth / SR, dur, lead, vel)
            else:
                _note(buf, pos, m, lead, dur, vel)
            if index in graces:
                _grace(buf, pos, graces[index][0], lead, vel)
        wet, decay = 0.3, 2.2
    elif _collect is not None:                        # the bank's brush kit
        for q in range(bars * 4):
            _note(buf, at8(q * 2), 0, "brush_tap" if q % 2 else "brush_swirl", 0.3, 0.55 if q % 2 else 0.4)
        for rep in range(bars // 2):
            for step in CAFE["clave8"]:
                _note(buf, at8(rep * 16 + step), 0, "side_stick", 0.2, 0.6)
        wet, decay = 0.15, 1.0
    else:                                             # brushes, rim click on the clave
        rim = _rim()
        for q in range(bars * 4):
            _place(buf, at8(q * 2), _brush(rng, q % 2 == 1) * (0.5 if q % 2 else 0.3))
        for rep in range(bars // 2):
            for step in CAFE["clave8"]:
                _place(buf, at8(rep * 16 + step), rim * 0.45)
        wet, decay = 0.15, 1.0
    _flush(buf)
    buf = synth.lowpass_fft(buf, CAFE["cutoff_hz"], 2)
    stereo = _room(buf, wet, decay)
    pan = {"pad": 0.0, "bass": 0.0, "motion": -0.3, "sparkle": 0.25, "beat": 0.15}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)


def pulse_cell(family, seed_extra=0):
    """The cell's rhythm: PULSE onsets 16th slots of one bar, always on the
    downbeat, fixed per family so phasing keeps its shape across chords."""
    rng = np.random.default_rng(zlib.crc32(repr(("pulse-cell", family, seed_extra)).encode()))
    rest = sorted(int(x) for x in rng.choice(range(1, PULSE["cell16"]), size=PULSE["onsets"] - 1,
                                             replace=False))
    order = [int(x) for x in rng.integers(0, 5, size=PULSE["onsets"])]
    return [0] + rest, order


def pulse_pitches(chord, key_pc):
    """Five pitches the cell walks: the chord's tones plus its 9th and 6th,
    MIDI 64-79."""
    root, pcs = chord
    want = list(pcs) + [(root + 2) % 12, (root + 9) % 12]
    pool = sorted({m for pc in want for m in _in_range(pc, 64, 79)})
    step = max(1, len(pool) // 5)
    return pool[::step][:5] if len(pool) >= 5 else (pool * 5)[:5]


def pentatonic(key_pc, scale=None):
    """Pitch classes of the key's pentatonic in the song's mode: major
    (1 2 3 5 6) unless the song lacks the major 3rd, then minor (1 ♭3 4 5 ♭7)."""
    minor = scale is not None and (key_pc + 4) % 12 not in scale
    return {(key_pc + i) % 12 for i in ((0, 3, 5, 7, 10) if minor else (0, 2, 4, 7, 9))}


def twin_pitches(key_pc, scale=None):
    """The drifting twin's five pitches: the key's pentatonic, which sits
    over most chords of the key. The twin plays k 16ths ahead, across the
    bar line, so it cannot follow the chords itself."""
    pcs = pentatonic(key_pc, scale)
    return [m for m in range(64, 80) if m % 12 in pcs][:5]


def phase_at(loops):
    """(16th offset, glide 0..1) of the drifting twin `loops` loops in: hold
    each offset for hold_loops, then crossfade to the next over glide_loops."""
    hold, glide = PULSE["hold_loops"], PULSE["glide_loops"]
    cycle = hold + glide
    k = int(loops // cycle)
    within = loops - k * cycle
    x = 0.0 if within < hold else _smoothstep(0.0, 1.0, (within - hold) / glide)
    return k % PULSE["cell16"], x


def _render_pulse(family, layer, song, bpm, key_pc):
    n = song_frames(bpm, song)
    beat = loop_frames(bpm) // BEATS
    six = beat // 4
    eighth = beat // 2
    bars = len(song)
    buf = np.zeros(n)
    if layer in ("motion", "phase"):
        onsets, order = pulse_cell(family)
        voice = "marimba" if layer == "motion" else PULSE["phase"].get(family, "vibes")
        shift = 0 if layer == "motion" else 12 if voice in ("marimba", "sine", "flute") else 0
        for bar in range(bars):
            pitches = (pulse_pitches(chord_at(song, bar), key_pc) if layer == "motion"
                       else twin_pitches(key_pc, song_scale(song)))
            for j, slot in enumerate(onsets):
                m = pitches[order[j]] + shift
                vel = 1.0 if slot % 4 == 0 else 0.78
                _note(buf, bar * 16 * six + slot * six, m, voice, 0.9, vel)
        wet, decay = (0.22, 1.8) if layer == "motion" else (0.3, 2.2)
    elif layer == "pad":                               # pulsing 8th-note chords that breathe
        for i in range(bars * 8):
            voices = sorted(next(m for m in range(55, 67) if m % 12 == pc)
                            for pc in chord_at(song, i // 8, (i % 8) // 2)[1])
            breath = 0.55 + 0.45 * math.sin(math.pi * (i % 16) / 16.0)   # swell over 2 bars
            for j, m in enumerate(voices):
                _note(buf, i * eighth + j * int(0.003 * SR), m, "ep", 0.5, breath * 0.6 / len(voices))
        wet, decay = 0.3, 2.0
    else:                                              # a swelling bass note per chord
        for bar in range(bars):
            chords = song[bar]
            slot = 4 * beat // len(chords)
            for j, chord in enumerate(chords):
                _note(buf, bar * 4 * beat + j * slot, _in_range(chord[0], 36, 47)[0], "bowed_bass", slot / SR, 1.0)
        wet, decay = 0.25, 2.5
    _flush(buf)
    stereo = _circular_reverb(buf, wet, decay)
    pan = {"pad": 0.0, "bass": 0.0, "motion": -0.35, "phase": 0.35}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)


# ---------------- weather stems ----------------

def render_weather(layer, key_pc=9):
    """A seamless weather loop (stereo, STEM_PEAK): `rain` is a band of hiss
    with a slow swell, fine patter and a few heavier drops; `snow` is sparse
    high chimes on the key's 2nd and 5th (a chord tone or a gentle tension
    over every chord of the key, major or minor: never a ♭6 or ♭9) in a long
    reverb, over a faint high hush."""
    n = int(WX_LOOP_S[layer] * SR)
    rng = np.random.default_rng(zlib.crc32(f"{layer}:{key_pc}".encode()))
    t = np.arange(n) / SR
    if layer == "rain":
        out = np.zeros((n, 2))
        swell = 1.0 + 0.25 * np.sin(2 * np.pi * _cyc(0.07, n) * t)
        for c in range(2):
            x = rng.standard_normal(n)
            band = synth.lowpass_fft(x, 4500.0, 1) - synth.lowpass_fft(x, 400.0, 2)
            out[:, c] = 0.35 * band * swell
        for _ in range(int(30 * WX_LOOP_S[layer])):           # patter
            f = rng.uniform(2000.0, 6000.0)
            d = rng.uniform(0.006, 0.015)
            tt = np.arange(int(d * 5 * SR)) / SR
            drop = np.sin(2 * np.pi * f * tt) * np.exp(-tt / d) * rng.lognormal(-1.2, 0.5)
            pan = rng.uniform(-0.8, 0.8)
            start = int(rng.integers(0, n))
            for c, g in ((0, 1.0 - max(0.0, pan)), (1, 1.0 + min(0.0, pan))):
                _place(out[:, c], start, drop * g)
        for _ in range(int(1.5 * WX_LOOP_S[layer])):          # heavier drops
            f = rng.uniform(700.0, 1400.0)
            tt = np.arange(int(0.15 * SR)) / SR
            drop = np.sin(2 * np.pi * f * (1.0 - 0.6 * tt) * tt) * np.exp(-tt / 0.03) * 0.5
            pan = rng.uniform(-0.6, 0.6)
            start = int(rng.integers(0, n))
            for c, g in ((0, 1.0 - max(0.0, pan)), (1, 1.0 + min(0.0, pan))):
                _place(out[:, c], start, drop * g)
        for c in range(2):
            out[:, c] = synth.lowpass_fft(out[:, c], 7000.0, 2)
    elif layer == "snow":
        mono = np.zeros(n)
        steps = (2, 7)                    # B and E in A: the root would be a ♭6 over C♯m
        for _ in range(int(WX_LOOP_S[layer] / 2.6)):
            midi = 84 + (key_pc + int(rng.choice(steps))) % 12 + 12 * int(rng.integers(0, 2))
            f = synth.freq(midi)
            tt = np.arange(int(3.5 * SR)) / SR
            bell = (np.sin(2 * np.pi * f * tt) + 0.25 * np.sin(2 * np.pi * f * 2.76 * tt)
                    * np.exp(-tt / 0.4)) * np.exp(-tt / 1.1)
            att = int(0.012 * SR)
            bell[:att] *= np.linspace(0.0, 1.0, att)
            _place(mono, int(rng.integers(0, n)), bell * rng.uniform(0.35, 1.0))
        out = _circular_reverb(mono, 0.55, 5.0)
        hush = rng.standard_normal((n, 2))
        for c in range(2):
            h = hush[:, c] - synth.lowpass_fft(hush[:, c], 5000.0, 2)
            out[:, c] += 0.02 * h * (1.0 + 0.4 * np.sin(2 * np.pi * _cyc(0.05, n) * t + c))
    else:
        raise ValueError(f"unknown weather layer {layer!r}")
    peak = float(np.max(np.abs(out))) or 1.0
    return (out * (STEM_PEAK / peak)).astype(np.float32)


def tilt_kernel(pivot_hz=None, taps=None):
    """A one-pole low-pass as a short FIR (it splits the bed at the pivot)."""
    pivot_hz = pivot_hz or TILT["pivot_hz"]
    taps = taps or TILT["taps"]
    a = math.exp(-2 * math.pi * pivot_hz / SR)
    h = (1 - a) * a ** np.arange(taps)
    return (h / h.sum()).astype(np.float32)


def tilt_gains(temp):
    """(low, high) linear gains for temp -1 (cold) .. 1 (warm)."""
    t = max(-1.0, min(1.0, float(temp)))
    trim = -TILT["trim_db"] * t
    return 10 ** ((TILT["low_db"] * t + trim) / 20), 10 ** ((-TILT["high_db"] * t + trim) / 20)


# ---------------- the mixer ----------------

class _Layer:
    __slots__ = ("key", "stem", "prev", "xf", "xf_len", "gain")

    def __init__(self):
        self.key = None
        self.stem = None
        self.prev = None
        self.xf = 0
        self.xf_len = 1
        self.gain = 0.0


class _Deck:
    def __init__(self, part, family, bpm, style="ambient"):
        self.part, self.family, self.bpm, self.style = part, family, bpm, style
        self.n = loop_frames(bpm)       # four bars: the unit of every loop
        self.labels = None              # the song, as chord labels per bar
        self.song = None                # ... and as chords in the room key
        self.weight = 0.0
        self.target = 0.0
        self.layers = {name: _Layer() for name in STYLE_LAYERS[style]}


def _wobble(pos, frames):
    """Tape wobble: a read offset (frames) whose slope is a pitch drift of
    about LOFI wobble_cents, plus a slower flutter."""
    t = (pos + np.arange(frames)) / SR
    depth = (2 ** (LOFI["wobble_cents"] / 1200.0) - 1.0) * SR
    return (depth / (2 * np.pi * LOFI["wobble_hz"]) * np.sin(2 * np.pi * LOFI["wobble_hz"] * t)
            + 0.5 * depth / (2 * np.pi * LOFI["flutter_hz"]) * np.sin(2 * np.pi * LOFI["flutter_hz"] * t))


def _read(stem, idx, warp=None):
    """Stem frames at `idx`, or at idx + warp with linear interpolation."""
    n = len(stem)
    if warp is None:
        return stem[idx % n].astype(np.float32)
    f = idx + warp
    i0 = np.floor(f).astype(np.int64)
    fr = (f - i0).astype(np.float32)[:, None]
    a = stem[i0 % n].astype(np.float32)
    b = stem[(i0 + 1) % n].astype(np.float32)
    return a * (1.0 - fr) + b * fr


def _phase_read(stem, idx, six, ph):
    """The drifting twin: the stem read k 16ths ahead, crossfading to k+1
    during a glide. Integer offsets, so the pitch never bends."""
    k, x = ph
    a = _read(stem, idx + k * six)
    if x <= 0.0:
        return a
    return a * (1.0 - x) + _read(stem, idx + (k + 1) * six) * x


def _ramp(cur, target, dt, tau_up, tau_down):
    tau = tau_up if target > cur else tau_down
    return cur + (target - cur) * (1.0 - math.exp(-dt / max(1e-3, tau)))


PLAYER_BUFFER = 65536          # bytes: 16384 frames, 0.37 s
_coreaudio = []


def note_midi(path, rate=None):
    """The sounding pitch of a sample (its `_mNN` name, shifted by `rate`), or
    None for unpitched samples (wood, sparkle, breath)."""
    import re
    m = re.search(r"_m(\d+)", str(path).rsplit("/", 1)[-1])
    if not m:
        return None
    return round(int(m.group(1)) + (12 * math.log2(rate) if rate else 0.0), 2)


def _voice_name(path):
    parts = str(path).split("/")
    return parts[-2] if len(parts) > 1 else None


def output_device():
    """The default output device's CoreAudio id, or None (not macOS, or the
    query failed). SoX `play` binds to the default device when it starts and
    stays there, so the mixer restarts it when this changes."""
    try:
        if not _coreaudio:
            import ctypes
            import ctypes.util
            lib = ctypes.util.find_library("CoreAudio")
            _coreaudio.append(ctypes.CDLL(lib) if lib else None)
        lib = _coreaudio[0]
        if lib is None:
            return None
        import ctypes

        class _Addr(ctypes.Structure):
            _fields_ = [("sel", ctypes.c_uint32), ("scope", ctypes.c_uint32), ("elem", ctypes.c_uint32)]
        addr = _Addr(0x644F7574, 0x676C6F62, 0)            # 'dOut', 'glob', main element
        dev, size = ctypes.c_uint32(0), ctypes.c_uint32(4)
        if lib.AudioObjectGetPropertyData(ctypes.c_uint32(1), ctypes.byref(addr), 0, None,
                                          ctypes.byref(size), ctypes.byref(dev)) != 0:
            return None
        return int(dev.value)
    except Exception:
        return None


def open_player():
    """One long-running SoX `play` reading 16-bit stereo PCM from stdin. Its
    buffer is PLAYER_BUFFER bytes: SoX's default (8 KB, 46 ms) underruns,
    with an audible crackle, whenever the machine is busy for longer than
    that; the bed does not mind the extra latency."""
    exe = shutil.which("play") or "/opt/homebrew/bin/play"
    return subprocess.Popen(
        [exe, "-q", "--buffer", str(PLAYER_BUFFER), "-t", "raw", "-r", str(SR), "-e", "signed-integer", "-b", "16",
         "-c", "2", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Bed:
    """Thread-safe enough for its job: one mixer thread owns the decks; one
    render thread fills the stem cache; signals() is read once per tick."""

    def __init__(self, signals=None, *, load_config=config_store.load,
                 player=open_player, clock=time.time, log=None, names=None, weather=None,
                 device=output_device):
        self.signals = signals or (lambda: {})
        self.load_config = load_config
        self.player = player
        self.clock = clock
        self.log = log or (lambda msg: None)
        self.names = names            # installed preset names (tests); else preset_store
        self.decks = {}               # part -> _Deck
        self.cache = collections.OrderedDict()   # (family, layer, chord, bpm) -> stem
        self.pending = set()
        self.lock = threading.Lock()
        self.jobs = queue.Queue()
        self.master = 0.0
        self.master_target = 0.0
        self.proc = None
        self.pos = 0
        self.chord = None
        self.pos_wall = clock()
        self.sf = False                 # pitched layers play through the SoundFont
        self.notes = notemix.Voices()   # the receiver's notes, mixed in after the bed's master
        self.notes_inline = False       # True once audio.play routes notes here
        self.lim_g = 1.0
        self.lim_tail = None
        self.levels = {k: 0.0 for k in ALL_LAYERS + WEATHER_LAYERS}
        self.weather = weather if weather is not None else weather_mod.Weather(log=self.log)
        self.wx = dict(weather_mod.NEUTRAL)          # the eased weather mood
        self.wx_layers = {name: _Layer() for name in WEATHER_LAYERS}
        self.tilt_h = tilt_kernel()
        self.tilt_hist = np.zeros((len(self.tilt_h) - 1, 2), dtype=np.float32)
        self.key_pc = 9
        self.focus = {"focus": False, "busy_since": None, "calm_since": None}
        self.stop_flag = False
        self.retry_at = 0.0
        self.device = device            # () -> default output device id, or None
        self.proc_device = None         # the device the player started on
        self.writing_since = None       # monotonic time a pipe write began, while it blocks
        self.live_sig = None            # the last song published to the live stream
        self.live_bar = None            # ... and the last bar
        self.switching = False          # the watchdog killed the player for a device change

    # ----- stems -----

    def _want(self, key):
        with self.lock:
            stem = self.cache.get(key)
            if stem is not None:
                self.cache.move_to_end(key)
                return stem
            if key not in self.pending:
                self.pending.add(key)
                self.jobs.put(key)
        return None

    def render_pending(self, block=True):
        """Render queued stems (the render thread; tests call it directly)."""
        while True:
            try:
                key = self.jobs.get(block=block, timeout=0.5 if block else None)
            except queue.Empty:
                return
            try:
                stem = render_weather(*key[1:]) if key[0] == "weather" else render_stem(*key)
            except Exception as e:
                self.log(f"bed: render {key}: {e}")
                stem = None
            with self.lock:
                self.pending.discard(key)
                if stem is not None:
                    self.cache[key] = stem.astype(np.float16)   # half the memory
                    while len(self.cache) > CACHE_STEMS:
                        self.cache.popitem(last=False)

    # ----- control (every few blocks) -----

    def _families(self):
        names = self.names
        if names is None:
            import preset_store
            names = preset_store.list_names()
        rooms = rooms_mod.load()
        return rooms_mod.order(rooms, names), rooms.get("dayparts")

    def control(self, dt):
        now = self.clock()
        cfg = self.load_config()
        s = settings(cfg)
        on = s["enabled"] and not room_state.muted(cfg)
        self.master_target = (s["gain"] * room_state.master(None, cfg)) if on else 0.0
        if not on and self.master < 1e-3:
            return False                                  # idle: no decks, no player
        if self.proc is not None:
            dev = self.device()
            if dev is not None and self.proc_device is not None and dev != self.proc_device:
                self.log(f"bed: output device changed ({self.proc_device} -> {dev}); restarting the player")
                self._close()
                self.retry_at = 0.0
        fams, overrides = self._families()
        sig = self.signals() or {}
        self.focus = focus_step(self.focus, sig.get("intensity", 0.0), now)
        focus = self.focus["focus"] and s["style"] == "auto"
        wanted = {(part, style_for(part, s["style"], focus)): w
                  for part, w in daypart.blend(now).items()}
        for (part, style) in wanted:
            if (part, style) not in self.decks:
                fam = daypart.family_for_part(part, fams, now, overrides) or "keys"
                self.decks[(part, style)] = _Deck(part, fam, deck_bpm(part, style), style)
        for key, deck in list(self.decks.items()):
            deck.target = wanted.get(key, 0.0)      # a style switch fades the old deck out
            if deck.target == 0.0 and deck.weight < 1e-3:
                del self.decks[key]
        try:
            self.key_pc = (9 + conductor.fold_offset(room_state.root_offset(cfg))) % 12
            for deck in self.decks.values():
                deck.labels, deck.song = song_for(deck.part, deck.style, cfg, now)
        except Exception as e:
            self.log(f"bed: song: {e}")
        try:
            mood = self.weather.mood(cfg, now)
        except Exception as e:
            self.log(f"bed: weather: {e}")
            mood = weather_mod.NEUTRAL
        for k in self.wx:
            self.wx[k] = _ramp(self.wx[k], float(mood.get(k, 0.0)), dt, WX_TAU_S, WX_TAU_S)
        self.levels = levels(sig.get("intensity", 0.0), sig.get("quiet_s", 0.0),
                             sig.get("waiting", 0), sig.get("tense", False), wx=self.wx)
        sf = self.sf = soundfont.enabled(cfg)
        for deck in self.decks.values():
            deck.weight = _ramp(deck.weight, deck.target, dt, TAU_DECK_S, TAU_DECK_S)
            for name, lay in deck.layers.items():
                if deck.song is None:
                    continue
                seed = (melody_seed(deck.part, deck.style, deck.family, deck.labels, now)
                        if MELODY_LAYER.get(deck.style) == name else 0)
                key = (deck.family, name, None if name in CHORDLESS else deck.song, deck.bpm,
                       deck.style, self.key_pc if deck.style in KEYED_STYLES else 9, seed, sf)
                if key != lay.key:
                    stem = self._want(key)
                    if stem is not None:
                        lay.prev = lay.stem
                        lay.stem, lay.key = stem, key
                        lay.xf_len = max(1, int(CHORD_XF_S[name] * SR))
                        lay.xf = lay.xf_len if lay.prev is not None else 0
                level = self.levels[name]
                if name == "beat" and BEAT_FLOOR.get(deck.style):
                    level = levels(sig.get("intensity", 0.0), sig.get("quiet_s", 0.0),
                                   sig.get("waiting", 0), sig.get("tense", False),
                                   BEAT_FLOOR[deck.style], wx=self.wx)["beat"]
                target = level * LAYER_MIX[name]
                lay.gain = _ramp(lay.gain, target, dt, TAU_UP_S, TAU_DOWN_S)
        for name, lay in self.wx_layers.items():
            target = self.levels[name] * LAYER_MIX[name]
            if target > 1e-3 or lay.stem is not None:
                key = ("weather", name, self.key_pc if name == "snow" else 0)
                if key != lay.key:
                    stem = self._want(key)
                    if stem is not None:
                        lay.prev = lay.stem
                        lay.stem, lay.key = stem, key
                        lay.xf_len = int(WX_XF_S * SR)
                        lay.xf = lay.xf_len if lay.prev is not None else 0
            lay.gain = _ramp(lay.gain, target, dt, TAU_UP_S, TAU_DOWN_S)
        return True

    # ----- audio -----

    def mix_block(self, frames=BLOCK, dt=None):
        """Mix one block of stereo float32."""
        out = np.zeros((frames, 2), dtype=np.float32)
        dt = frames / SR if dt is None else dt
        m0 = self.master
        self.master = _ramp(self.master, self.master_target, dt, TAU_MASTER_S, TAU_MASTER_S)
        self.pos_wall = self.clock()
        for deck in self.decks.values():
            idx = self.pos + np.arange(frames)          # each stem wraps at its own length
            wob = _wobble(self.pos, frames) if deck.style == "lofi" else None
            ph = phase_at(self.pos / deck.n) if deck.style == "pulse" else None
            six = deck.n // BEATS // 4
            for name, lay in deck.layers.items():
                # equal-power: two unrelated decks at 0.5 each keep the level
                g = (lay.gain * math.sqrt(max(0.0, deck.weight)) * STYLE_TRIM.get(deck.style, 1.0)
                     * (SOUNDFONT_TRIM.get(deck.style, 1.0) * SOUNDFONT_LAYER_TRIM.get((deck.style, name), 1.0)
                        if lay.key and lay.key[-1] else 1.0))
                if lay.stem is None or g < 1e-4:
                    lay.xf = 0
                    continue
                warp = wob if (wob is not None and name not in CHORDLESS) else None
                if ph is not None and name == "phase":
                    sig = _phase_read(lay.stem, idx, six, ph)
                else:
                    sig = _read(lay.stem, idx, warp)
                if lay.xf > 0 and lay.prev is not None:
                    done = lay.xf_len - lay.xf
                    x = np.clip((done + np.arange(frames)) / lay.xf_len, 0.0, 1.0)[:, None]
                    old = (_phase_read(lay.prev, idx, six, ph) if ph is not None and name == "phase"
                           else _read(lay.prev, idx, warp))
                    sig = old * (1.0 - x) + sig * x
                    lay.xf = max(0, lay.xf - frames)
                    if lay.xf == 0:
                        lay.prev = None
                out += sig * g
        for lay in self.wx_layers.values():
            if lay.stem is None or lay.gain < 1e-4:
                lay.xf = 0
                continue
            idx = self.pos + np.arange(frames)
            sig = _read(lay.stem, idx)
            if lay.xf > 0 and lay.prev is not None:
                x = np.clip((lay.xf_len - lay.xf + np.arange(frames)) / lay.xf_len, 0.0, 1.0)[:, None]
                sig = _read(lay.prev, idx) * (1.0 - x) + sig * x
                lay.xf = max(0, lay.xf - frames)
                if lay.xf == 0:
                    lay.prev = None
            out += sig * lay.gain
        out = self._tilt(out)
        out *= np.linspace(m0, self.master, frames, dtype=np.float32)[:, None]
        out += self.notes.render(self.pos, frames)
        out = self._limit(out, dt)
        self.pos += frames
        return np.tanh(out * 1.1) / 1.1

    def _limit(self, out, dt):
        """One limiter for the bed and every note (before, each note was its
        own process and the OS summed them with nothing to stop a pile-up
        clipping). The mixer has the whole block before it is played, so the
        gain looks ahead: the needed gain (LIMIT_CEIL / level) is taken as a
        minimum over the next 2 x LIMIT_ATTACK frames, then averaged over the
        last LIMIT_ATTACK frames (carried across blocks). Every frame of the
        average saw the peak, so the peak stays under the ceiling, and every
        change is a ramp, never a step. Release is LIMIT_RELEASE_S."""
        n = len(out)
        a = LIMIT_ATTACK
        tail = getattr(self, "lim_tail", None)
        if tail is None:
            tail = self.lim_tail = np.ones(a - 1, dtype=np.float32)
        level = np.max(np.abs(out), axis=1) if n else np.zeros(0, dtype=np.float32)
        if n == 0 or (float(tail.min()) >= 0.9999 and self.lim_g >= 0.9999
                      and float(level.max()) <= LIMIT_CEIL):
            self.lim_g = 1.0
            return out
        need = np.minimum(1.0, LIMIT_CEIL / np.maximum(level, 1e-9)).astype(np.float32)
        ahead = np.lib.stride_tricks.sliding_window_view(
            np.concatenate([need, np.ones(2 * a - 1, dtype=np.float32)]), 2 * a).min(axis=1)
        # Release: the reduction (1 - gain) holds its deepest value and decays
        # by q per frame, d[i] = max(1 - ahead[i], d[i-1] q), seeded with the
        # last block's; vectorised as q^i x a running max of (1 - ahead) q^-i.
        q = math.exp(-1.0 / (LIMIT_RELEASE_S * SR))
        i = np.arange(1, n + 1, dtype=np.float64)
        d = q ** i * np.maximum(1.0 - self.lim_g, np.maximum.accumulate((1.0 - ahead) * q ** -i))
        target = (1.0 - d).astype(np.float32)
        hist = np.concatenate([tail, target])
        c = np.concatenate([[0.0], np.cumsum(hist, dtype=np.float64)])
        env = ((c[a:] - c[:-a]) / a).astype(np.float32)[-n:]
        self.lim_tail = hist[-(a - 1):].copy()
        self.lim_g = float(target[-1])
        return out * env[:, None]

    # ----- notes (audio.play routes the receiver's notes here) -----

    def play_note(self, path, gain, rate=None, delay_s=0.0, echo=False):
        """Queue one note on the mixer; False if this mixer cannot play the
        sample (the caller then spawns a player as before). Tells the live
        stream what will sound, and when the listener hears it."""
        data = self.notes.sample(path)
        if data is None:
            return False
        start = self.pos + int(max(0.0, float(delay_s)) * SR)
        self.notes.add(data, gain, rate, start)
        try:
            live.publish("note", at=round(self.heard_at(start), 3), midi=note_midi(path, rate),
                         voice=_voice_name(path), gain=round(float(gain), 3), echo=bool(echo),
                         **live.current())
        except Exception:
            pass
        return True

    def heard_at(self, frame):
        """Wall-clock time the listener hears mixer frame `frame`."""
        return self.pos_wall + (frame - self.pos + LATENCY_FRAMES) / SR

    # ----- the live stream (live.py): the song and the bar the listener hears -----

    def song_snapshot(self, now=None):
        """The song as the score view draws it: chords per bar spelled in
        the key, the melody, the tempo and when bar 1 is heard. Melody notes
        are (8th index 0..127, MIDI, length in 8ths); lofi swings its 8ths."""
        now = self.clock() if now is None else now
        pos = self.position(now, ear=True) if self.proc is not None and self.master > 0.02 else None
        if pos is None or pos[0].song is None:
            return {"playing": False}
        deck = pos[0]
        bars = len(deck.labels)
        bar_s = deck.n / 4.0 / SR
        heard = self.pos - LATENCY_FRAMES + (now - self.pos_wall) * SR
        t_bar1 = now - (heard % (deck.n / 4.0 * bars)) / SR
        scale = song_scale(deck.song)
        minor = (self.key_pc + 4) % 12 not in scale and (self.key_pc + 3) % 12 in scale
        spell = (self.key_pc + 3) % 12 if minor else self.key_pc
        chords = [[{"name": music.chord_name([r, list(p)], spell), "root_pc": r, "pcs": list(p),
                    "beat": j * 4 // len(bar)} for j, (r, p) in enumerate(bar)] for bar in deck.song]
        melody = []
        lay = deck.layers.get(MELODY_LAYER.get(deck.style, ""))
        if lay is not None and lay.key is not None and lay.key[2] is not None:
            melody = [[int(i), int(m), int(ln)] for i, m, ln in song_melody(lay.key[2], lay.key[5], lay.key[6], deck.style)]
        return {"playing": True, "style": deck.style, "part": deck.part, "family": deck.family,
                "bpm": deck.bpm, "bars": bars, "form": SONG_FORM if bars == 16 else None,
                "bar_s": round(bar_s, 4), "beats_per_bar": 4, "t_bar1": round(t_bar1, 3),
                "key": {"tonic_pc": self.key_pc, "tonic": music.note_name(self.key_pc, spell),
                        "mode": "minor" if minor else "major",
                        "fifths": music.key_signature(self.key_pc, minor)},
                "chords": chords, "melody": melody, "swing": deck.style == "lofi"}

    def publish_live(self, now=None):
        """Publish a new `song` when it changes and a `bar` at each bar line."""
        now = self.clock() if now is None else now
        snap = self.song_snapshot(now)
        sig = (snap.get("style"), snap.get("bpm"), repr(snap.get("chords")), repr(snap.get("melody")),
               repr(snap.get("key")), snap.get("playing"))
        if sig != self.live_sig:
            self.live_sig = sig
            live.publish("song", **snap)
        if not snap["playing"]:
            self.live_bar = None
            return
        bar = int((now - snap["t_bar1"]) // snap["bar_s"]) % snap["bars"]
        if bar != self.live_bar:
            self.live_bar = bar
            loops = (now - snap["t_bar1"]) // (snap["bar_s"] * snap["bars"])
            at = snap["t_bar1"] + (loops * snap["bars"] + bar) * snap["bar_s"]
            live.publish("bar", bar=bar, at=round(at, 3),
                         section=(snap["form"] or "")[bar // 4: bar // 4 + 1] or None,
                         chord=snap["chords"][bar][0]["name"])

    def _tilt(self, out):
        """Temperature as timbre: split at the pivot, lift one side."""
        hist, k = self.tilt_hist, len(self.tilt_hist)
        self.tilt_hist = np.concatenate([hist, out])[-k:]
        if abs(self.wx.get("temp", 0.0)) < 0.005:
            return out
        gl, gh = tilt_gains(self.wx["temp"])
        res = np.empty_like(out)
        for c in range(out.shape[1]):
            low = np.convolve(np.concatenate([hist[:, c], out[:, c]]), self.tilt_h, "valid")
            res[:, c] = low * gl + (out[:, c] - low) * gh
        return res

    # ----- the song clock (the notes follow it) -----

    def position(self, now=None, ear=True):
        """(deck, bar, beat) the listener hears now (`ear`), or that a note
        queued now lands on (the mixer's write head), on the leading deck, or
        None. The mixer runs LATENCY_FRAMES ahead of the speakers."""
        decks = [d for d in list(self.decks.values()) if d.labels and d.weight > 0.05]
        if not decks:
            return None
        deck = max(decks, key=lambda d: d.weight)
        now = self.clock() if now is None else now
        f = self.pos - (LATENCY_FRAMES if ear else 0) + (now - self.pos_wall) * SR
        bar_len = deck.n / 4.0
        p = f % (bar_len * len(deck.labels))
        bar = int(p // bar_len)
        return deck, bar, int((p - bar * bar_len) // (bar_len / 4))

    def label_at(self, now=None):
        """The chord label (in A) the bed plays at `now`, or None when it is
        not playing."""
        if self.proc is None or self.master < 0.02:
            return None
        pos = self.position(now, ear=not self.notes_inline)
        if pos is None:
            return None
        deck, bar, beat = pos
        labels = deck.labels[bar % len(deck.labels)]
        return labels[min(len(labels) - 1, beat * len(labels) // 4)]

    def _write(self, block):
        if self.proc is None:
            if self.clock() < self.retry_at:
                return
            try:
                self.proc_device = self.device()
                self.proc = self.player()
                self.log("bed: player started")
            except Exception as e:
                self.log(f"bed: cannot start player: {e}")
                self.retry_at = self.clock() + 30.0
                return
        proc = self.proc
        try:
            self.writing_since = time.monotonic()
            proc.stdin.write((block * 32767).astype(np.int16).tobytes())
        except (BrokenPipeError, OSError, ValueError, AttributeError):
            switching, self.switching = self.switching, False
            self.log("bed: player restarting on the new output device" if switching
                     else "bed: player died; restarting")
            self._close()
            self.retry_at = self.clock() + (0.0 if switching else 2.0)
        finally:
            self.writing_since = None

    def _close(self):
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.terminate()
                self.proc.wait(timeout=1.0)
            except Exception:
                try:
                    self.proc.kill()      # a player stuck in CoreAudio ignores SIGTERM
                except Exception:
                    pass
            self.proc = None

    def _chord_now(self):
        pos = self.position()
        if pos is None or pos[0].song is None:
            return None
        deck, bar, beat = pos
        root, pcs = chord_at(deck.song, bar, beat)
        return [root, list(pcs)]

    def _song_status(self):
        pos = self.position()
        if pos is None:
            return None
        deck, bar, beat = pos
        sections = [" ".join("/".join(b) for b in deck.labels[i:i + 4]) for i in range(0, len(deck.labels), 4)]
        return {"bar": bar + 1, "bars": len(deck.labels), "section": SONG_FORM[bar // 4] if len(deck.labels) == 16 else "hold",
                "sections": sections}

    def write_status(self):
        try:
            stateio.save_json(STATUS_FILE, {
                "version": stateio.STATE_VERSION,
                "updated": self.clock(), "playing": self.proc is not None,
                "master": round(self.master, 3), "chord": self._chord_now(),
                "song": self._song_status(),
                "levels": {k: round(v, 3) for k, v in self.levels.items()},
                "style": settings(self.load_config())["style"],
                "focus": self.focus,
                "soundfont": self.sf,
                "notes": {"inline": self.notes_inline, "played": self.notes.played,
                          "voices": len(self.notes.voices), "dropped": self.notes.dropped,
                          "limiter": round(self.lim_g, 3)},
                "weather": {k: round(v, 3) for k, v in self.wx.items()},
                "decks": [{"part": d.part, "style": d.style, "family": d.family, "bpm": d.bpm,
                           "weight": round(d.weight, 3),
                           "layers": {n: round(l.gain, 3) for n, l in d.layers.items()}}
                          for d in self.decks.values()]}, indent=None, newline=False)
        except Exception:
            pass

    def run(self):
        tick = 0
        while not self.stop_flag:
            if tick % CONTROL_EVERY == 0:
                active = self.control(BLOCK * CONTROL_EVERY / SR)
                self.write_status()
                try:
                    self.publish_live()
                except Exception as e:
                    self.log(f"bed: live stream: {e}")
                if not active:
                    self.decks.clear()
                    if not self.notes.active():
                        self._close()
                        self.notes.wake.wait(1.0)     # a note wakes the mixer at once
                        self.notes.wake.clear()
                        continue
            tick += 1
            block = self.mix_block()
            if self.proc is None and self.clock() < self.retry_at:
                time.sleep(BLOCK / SR)      # no player: keep time, stay quiet
                continue
            self._write(block)              # blocks while the device drains: the clock

    def watchdog_step(self, now=None):
        """Unstick the mixer. When the output device changes (a dock or
        headphones unplugged), SoX can stop reading its pipe, and the mixer
        then blocks in _write forever, so its own device check never runs and
        everything goes silent. From another thread: kill the player when the
        default device changes or a write has blocked for WRITE_STALL_S; the
        blocked write fails and the mixer starts a player on the new device.
        Returns the reason it acted, or None."""
        proc = self.proc
        if proc is None:
            return None
        now = time.monotonic() if now is None else now
        since = self.writing_since
        dev = self.device()
        reason = None
        if dev is not None and self.proc_device is not None and dev != self.proc_device:
            reason = f"output device changed ({self.proc_device} -> {dev})"
        elif since is not None and now - since > WRITE_STALL_S:
            reason = f"player stalled for {now - since:.1f} s"
        if reason is None:
            return None
        self.log(f"bed: {reason}; restarting the player")
        self.switching = True
        try:
            proc.kill()           # a player stuck in CoreAudio ignores SIGTERM
        except Exception:
            pass
        return reason

    def _watchdog_loop(self):
        while not self.stop_flag:
            time.sleep(WATCHDOG_S)
            try:
                self.watchdog_step()
            except Exception as e:
                self.log(f"bed: watchdog: {e}")

    def start(self):
        global current
        current = self
        threading.Thread(target=self._render_loop, name="roomtone-bed-render",
                         daemon=True).start()
        threading.Thread(target=self._watchdog_loop, name="roomtone-bed-watchdog",
                         daemon=True).start()
        t = threading.Thread(target=self.run, name="roomtone-bed", daemon=True)
        t.start()
        return t

    def _render_loop(self):
        while not self.stop_flag:
            self.render_pending(block=True)


def status():
    return stateio.load_json(STATUS_FILE, {}) or {}
