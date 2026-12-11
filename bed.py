#!/usr/bin/env python3
"""The bed: an always-playing backing track that follows the work.

Agent events are accents; the bed is the room they happen in. It is
generated, not sampled: for the live chord (the conductor's progression,
its dominant hold, the room key) each family renders four loopable layers,

  pad      sustained chord, always on, the floor of the room
  bass     the root on each bar, the fifth answering
  motion   an arpeggio in the family's instrument (marimba, harp, keys, ...)
  sparkle  sparse high chord tones with an echo

and one long-running mixer blends them into a single player process. The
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
`snow` (sparse high chimes on the key's root, 2nd and 5th; the drums and
motion soften), and temperature as timbre, a live tilt EQ (cold: crisp and
bright; warm: round and dark). The mood eases over minutes, never jumps.

Stems loop seamlessly by construction: every partial and LFO is tuned to a
whole number of cycles per loop (the pitch error is under 0.05 Hz), note
tails wrap into the loop head, and the reverb is a circular convolution.
All layers of a deck share one sample clock, so a chord change crossfades
without losing the beat.

Off by default: config.json {"bed": {"enabled": true, "gain": 0.5, "style": "auto"}}, or
`claudio bed on`. Mute, master volume and the room key apply. Needs numpy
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
import daypart
import paths
import room_state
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
                "cafe": ("pad", "bass", "motion", "sparkle", "beat")}
ALL_LAYERS = ("pad", "bass", "motion", "sparkle", "beat", "dust", "phase")
WEATHER_LAYERS = ("rain", "snow")                       # over every style, one of each
CHORDLESS = frozenset({"beat", "dust"})                 # same stem under every chord
STYLES = ("ambient", "lofi", "village", "pulse", "cafe", "auto")
KEYED_STYLES = frozenset({"lofi", "village", "pulse", "cafe"})   # stems follow the room key
# Level match between styles at the same bed gain. Measured equal within
# about 0.5 dB (busy: ambient -23.6, lofi -24 dBFS RMS at gain 0.6), so both
# are 1.0; the trim stays so a new style can be matched without touching gain.
STYLE_TRIM = {"ambient": 1.0, "lofi": 1.0, "village": 1.35,   # village: plucked, gappy, ~2.6 dB lower RMS
              "pulse": 0.8,    # pulse: measured 1.7 dB hot; focus music sits just under the rest
              "cafe": 1.0}     # cafe: measured level with ambient (busy -23.5 dBFS both)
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
CACHE_STEMS = 20                # float16 stereo, ~2.4 MB each at 70 bpm
STEM_PEAK = 0.7                 # every stem is normalised to this peak
DEFAULTS = {"enabled": False, "gain": 0.5, "style": "ambient"}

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
VILLAGE_CELLS = ((0, 2, 4, 6), (0, 1, 2, 4, 6), (0, 3, 4, 6), (0, 2, 3, 4), (0, 2, 4, 5, 6), (0, 4, 6))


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
    return out


# Cafe: tempo per day part (straight 8ths; bossa is not swung), the clave
# the guitar and rim click play (8th-note indices over two bars), and the
# melody instrument by family.
CAFE = {
    "bpm": {"morning": 120, "midday": 126, "afternoon": 122, "evening": 112, "night": 104},
    "clave8": (0, 3, 6, 10, 12),
    "lead": {"wood": "vibes", "bells": "vibes", "strings": "flute", "keys": "ep",
             "air": "flute", "sparse": "vibes"},
    "cutoff_hz": 6000.0,
}
CAFE_PHRASES = ((1, 4, 7, 12), (0, 3, 6, 10), (2, 5, 8, 13), (1, 3, 6, 11))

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


def lofi_chord(chord, key_pc=9):
    """Rootless jazz voicing (3rd, 5th, 7th, 9th, close, from MIDI 55 up)
    for `chord`: minor 7th on minor chords, a dominant 7th on the key's V,
    a major 7th otherwise."""
    root, pcs = chord
    minor = (root + 3) % 12 in pcs
    dominant = not minor and root == (key_pc + 7) % 12
    order = [(root + (3 if minor else 4)) % 12, (root + 7) % 12,
             (root + (10 if minor or dominant else 11)) % 12, (root + 2) % 12]
    out, lo = [], 55
    for pc in order:
        m = next(x for x in range(lo, lo + 12) if x % 12 == pc)
        out.append(m)
        lo = m + 1
    return out


# ---------------- stems (pure numpy) ----------------

def loop_frames(bpm):
    return int(round(BEATS * 60.0 / float(bpm) * SR))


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


def render_stem(family, layer, chord, bpm, style="ambient", key_pc=9):
    """One seamless stereo loop (float32, peak STEM_PEAK) of `layer` for `chord` in
    `family`'s colour at `bpm`, in `style`."""
    if style == "lofi":
        return _render_lofi(family, layer, chord, bpm, key_pc)
    if style == "village":
        return _render_village(family, layer, chord, bpm, key_pc)
    if style == "pulse":
        return _render_pulse(family, layer, chord, bpm, key_pc)
    if style == "cafe":
        return _render_cafe(family, layer, chord, bpm, key_pc)
    fam = FAMILY.get(family, FAMILY["keys"])
    n = loop_frames(bpm)
    beat = n // BEATS
    eighth = beat // 2
    notes = voicing(layer, chord)
    seed = zlib.crc32(repr((family, layer, chord, bpm)).encode())
    rng = np.random.default_rng(seed)
    buf = np.zeros(n)
    t = np.arange(n) / SR
    if layer == "pad":
        swell = 1.0 + 0.15 * np.sin(2 * np.pi * _cyc(1.0 / (n / SR), n) * t)
        for m in notes:
            f = synth.freq(m)
            for det in (1.0, 1.003):
                for h in range(1, 7):
                    fh = f * det * h
                    if fh > 5000:
                        break
                    buf += (fam["bright"] ** (h - 1)) / h * np.sin(2 * np.pi * _cyc(fh, n) * t)
        buf *= swell / len(notes)
    elif layer == "bass":
        root, fifth = notes
        for bar in range(BEATS // 4):
            note = _pluck(root, "sine", 2.2)
            note[:int(1.2 * SR)] += 0.3 * _pluck(root + 12, "sine", 1.2)
            _place(buf, bar * 4 * beat, note * 0.9)
            if bar % 2 == 1:
                _place(buf, bar * 4 * beat + 2 * beat, _pluck(fifth, "sine", 1.6) * 0.5)
    elif layer == "motion":
        seq = notes + notes[-2:0:-1] if len(notes) > 2 else notes
        steps = BEATS * 2 // fam["every"]
        for i in range(steps):
            m = seq[i % len(seq)]
            vel = (1.0 if i % (8 // fam["every"] or 1) == 0 else 0.72) * rng.uniform(0.85, 1.0)
            _place(buf, i * eighth * fam["every"], _pluck(m, fam["pluck"], fam["decay"] * 0.6) * vel)
    else:
        sixteenth = beat // 4
        for pos in sorted(rng.choice(BEATS * 4, size=5, replace=False)):
            m = int(rng.choice(notes))
            note = _pluck(m, "bell", 2.5) * rng.uniform(0.6, 1.0)
            for tap in range(3):
                _place(buf, int(pos) * sixteenth + tap * int(0.375 * SR), note * (0.35 ** tap))
    stereo = _circular_reverb(buf, fam["wet"], fam["decay"])
    pan = {"pad": 0.0, "bass": 0.0, "motion": -0.25, "sparkle": 0.3}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)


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


def _render_lofi(family, layer, chord, bpm, key_pc):
    fam = FAMILY.get(family, FAMILY["keys"])
    n = loop_frames(bpm)
    beat = n // BEATS
    six = beat // 4
    sw = LOFI["swing"]
    rng = np.random.default_rng(zlib.crc32(repr(("lofi", family, layer, chord, bpm, key_pc)).encode()))
    human = int(0.006 * SR)
    buf = np.zeros(n)
    bars = BEATS // 4

    def at(bar, step):
        return bar * 16 * six + _swung(step, six, sw) + int(rng.integers(-human, human + 1))

    if layer == "beat":
        kick, hat = _kick(), None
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
                _place(buf, at(bar, step), kick * vel)
            for step, vel in snares.items():
                _place(buf, at(bar, step), _snare(rng) * vel * 0.8)
            for step in range(16):
                if step % 2 == 0 or rng.random() < 0.3:
                    vel = (0.55 if step % 4 == 0 else 0.4) if step % 2 == 0 else 0.18
                    _place(buf, at(bar, step), _hat(rng) * vel)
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
            voices = lofi_chord(chord, key_pc)
            for bar in range(bars):
                for step, vel, length in ((0, 0.9, 2.4), (6 if bar % 2 else 10, 0.62, 1.4)):
                    start = at(bar, step)
                    for j, m in enumerate(voices):
                        _place(buf, start + j * int(0.005 * SR), _pluck(m, "ep", length) * vel)
            buf /= len(voices)
        elif layer == "bass":                    # upright
            root = _in_range(chord[0], 36, 47)[0]
            for bar in range(bars):
                _place(buf, at(bar, 0), _upright(root))
                if bar % 2 == 1:
                    _place(buf, at(bar, 10), _upright(root + 7, 0.9) * 0.7)
                if bar == bars - 1:
                    _place(buf, at(bar, 14), _upright(root + 12, 0.6) * 0.5)
        else:                                    # a sparse melody, call and response
            root, pcs = chord
            pool = sorted(m for pc in set(pcs) | {(root + 2) % 12} for m in _in_range(pc, 64, 79))
            i = int(rng.integers(0, len(pool)))
            for bar in (1, 3):
                for step in sorted(rng.choice(range(0, 16, 2), size=3, replace=False)):
                    i = int(np.clip(i + rng.choice([-2, -1, 1, 2]), 0, len(pool) - 1))
                    note = _pluck(pool[i], fam["pluck"], 1.6) * rng.uniform(0.7, 0.95)
                    _place(buf, at(bar, int(step)), note)
        stereo = _circular_reverb(buf, 0.25, 2.5)
        stereo = _tone(stereo, LOFI["cutoff_hz"], LOFI["drive"])
    pan = {"pad": -0.1, "bass": 0.0, "motion": 0.25, "beat": 0.0, "dust": 0.0}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)


def village_melody(chord, key_pc, seed):
    """One loop of melody as [(8th-note index 0..31, MIDI, length in 8ths)]:
    a phrase, its echo with a new ending, a contrasting bar, and a landing on
    the chord root. Notes come from the key's major pentatonic (68-88);
    strong beats land on chord tones."""
    root, pcs = chord
    rng = np.random.default_rng(seed)
    pent = [m for m in range(67, 89) if (m - key_pc) % 12 in (0, 2, 4, 7, 9)]
    tones = [m for m in pent if m % 12 in pcs] or pent
    cell_a = VILLAGE_CELLS[int(rng.integers(len(VILLAGE_CELLS)))]
    cell_b = VILLAGE_CELLS[int(rng.integers(len(VILLAGE_CELLS)))]
    i = pent.index(min(tones, key=lambda m: abs(m - 76)))
    notes = []

    def walk(bar, cell, end_on=None):
        nonlocal i
        out = []
        for k, step in enumerate(cell):
            i = int(np.clip(i + rng.choice([-2, -1, 1, 1, 2]), 0, len(pent) - 1))
            m = pent[i]
            if step in (0, 4):                         # strong beats: a chord tone
                m = min(tones, key=lambda t: (abs(t - m), t))
                i = pent.index(m)
            if end_on is not None and k == len(cell) - 1:
                m = end_on
            nxt = cell[k + 1] if k + 1 < len(cell) else 8
            out.append((bar * 8 + step, m, nxt - step))
        return out

    start = i
    a = walk(0, cell_a)
    notes += a
    i = start
    echo = walk(1, cell_a)
    notes += echo
    notes += walk(2, cell_b)
    home = min((t for t in tones if t % 12 == root), key=lambda t: abs(t - 76), default=tones[0])
    notes += walk(3, (0, 2, 4), end_on=home)
    return notes


def _shaker(rng):
    t = np.arange(int(0.09 * SR)) / SR
    n = rng.standard_normal(t.size)
    hp = n - synth.lowpass_fft(n, 6000, 2)
    env = np.minimum(1.0, t / 0.008) * np.exp(-t / 0.035)
    return hp * env


def _woodblock():
    t = np.arange(int(0.08 * SR)) / SR
    return (np.sin(2 * np.pi * 1050 * t) + 0.5 * np.sin(2 * np.pi * 1720 * t)) * np.exp(-t / 0.025)


def _render_village(family, layer, chord, bpm, key_pc):
    n = loop_frames(bpm)
    beat = n // BEATS
    six = beat // 4
    eighth = beat // 2
    sw = VILLAGE["swing"]
    seed = zlib.crc32(repr(("village", family, layer, chord, bpm, key_pc)).encode())
    rng = np.random.default_rng(seed)
    human = int(0.004 * SR)
    buf = np.zeros(n)
    bars = BEATS // 4

    def at8(index):                                   # 8th-note index across the loop
        bar, step = divmod(index, 8)                  # off-8ths land at `sw` of the beat
        late = int((sw - 0.5) * beat) if step % 2 else 0
        return bar * 16 * six + step * eighth + late + int(rng.integers(-human, human + 1))

    if layer == "pad":                                # "pah": pizzicato chord on 2 and 4
        root, pcs = chord
        voices = sorted(next(m for m in range(60, 72) if m % 12 == pc) for pc in pcs)
        for bar in range(bars):
            for b in (1, 3):
                for j, m in enumerate(voices):
                    _place(buf, at8(bar * 8 + b * 2) + j * int(0.004 * SR), _pluck(m, "pizz", 0.6) * 0.8)
        buf /= len(voices)
        wet, decay = 0.2, 1.6
    elif layer == "bass":                             # "oom": root and fifth on 1 and 3
        root = _in_range(chord[0], 40, 51)[0]
        for bar in range(bars):
            _place(buf, at8(bar * 8), _pluck(root, "pizz", 0.9))
            _place(buf, at8(bar * 8 + 4), _pluck(root + 7 if root + 7 <= 55 else root - 5, "pizz", 0.8) * 0.8)
        wet, decay = 0.15, 1.2
    elif layer == "motion":                           # the melody
        lead = VILLAGE["lead"].get(family, "toypiano")
        for index, m, length in village_melody(chord, key_pc, seed):
            dur = max(0.35, length * eighth / SR * 1.4)
            _place(buf, at8(index), _pluck(m, lead, dur) * rng.uniform(0.8, 1.0))
        wet, decay = 0.25, 2.0
    elif layer == "sparkle":                          # glockenspiel twinkles in bars 2 and 4
        root, pcs = chord
        high = sorted(m for pc in pcs for m in _in_range(pc, 81, 93))
        for bar in (1, 3):
            for step in sorted(rng.choice(range(1, 8), size=2, replace=False)):
                _place(buf, at8(bar * 8 + int(step)), _pluck(int(rng.choice(high)), "glock", 1.2) * 0.7)
        wet, decay = 0.35, 2.5
    else:                                             # shaker 8ths, woodblock on 2 and 4
        block = _woodblock()
        for index in range(bars * 8):
            accent = 0.75 if index % 2 else 0.45       # the bounce: "ch-CHK"
            _place(buf, at8(index), _shaker(rng) * accent)
            if index % 8 in (2, 6):
                _place(buf, at8(index), block * 0.3)
        wet, decay = 0.12, 0.9
    stereo = _circular_reverb(buf, wet, decay)
    pan = {"pad": -0.2, "bass": 0.0, "motion": 0.15, "sparkle": 0.35, "beat": 0.1}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)


def cafe_melody(chord, key_pc, seed):
    """One loop of bossa melody as [(8th index 0..31, MIDI, length in 8ths)]:
    two phrases of four long, syncopated notes that mostly step down through
    the chord's colour tones (3rd, 5th, 7th, 9th, from lofi_chord), the first
    ending with a breath, the second landing on the 9th or the 3rd."""
    rng = np.random.default_rng(seed)
    colour = {m % 12 for m in lofi_chord(chord, key_pc)}
    tones = [m for m in range(69, 89) if m % 12 in colour]
    a = CAFE_PHRASES[int(rng.integers(len(CAFE_PHRASES)))]
    b = CAFE_PHRASES[int(rng.integers(len(CAFE_PHRASES)))]
    i = min(range(len(tones)), key=lambda k: abs(tones[k] - 81))
    notes = []
    for bar0, cell, last in ((0, a, False), (2, b, True)):
        for k, step in enumerate(cell):
            if k:
                i = int(np.clip(i + rng.choice([-1, -1, -1, 1, -2, 2]), 0, len(tones) - 1))
            m = tones[i]
            nxt = cell[k + 1] if k + 1 < len(cell) else 16
            length = nxt - step
            if k == len(cell) - 1:
                if last:
                    land = [t for t in tones if t % 12 in ((chord[0] + 2) % 12, lofi_chord(chord, key_pc)[0] % 12)]
                    m = min(land or tones, key=lambda t: abs(t - m))
                if not last:                          # a breath before the answer
                    length = max(1, min(length, 3, 15 - step))
            notes.append((bar0 * 8 + step, m, length))
        i = min(range(len(tones)), key=lambda k: abs(tones[k] - 79))
    return notes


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


def _render_cafe(family, layer, chord, bpm, key_pc):
    n = loop_frames(bpm)
    beat = n // BEATS
    eighth = beat // 2
    seed = zlib.crc32(repr(("cafe", family, layer, chord, bpm, key_pc)).encode())
    rng = np.random.default_rng(seed)
    human = int(0.004 * SR)
    buf = np.zeros(n)
    t = np.arange(n) / SR

    def at8(index):                                   # straight 8ths, a little human
        return index * eighth + int(rng.integers(-human, human + 1))

    if layer == "pad":                                # a soft sustained 7th chord
        voices = [_in_range(chord[0], 48, 59)[0]] + lofi_chord(chord, key_pc)
        swell = 1.0 + 0.12 * np.sin(2 * np.pi * _cyc(0.5 / (n / SR), n) * t)
        for m in voices:
            f = synth.freq(m)
            for h in range(1, 5):
                buf += (0.3 ** (h - 1)) / h * np.sin(2 * np.pi * _cyc(f * h, n) * t)
        buf *= swell / len(voices)
        wet, decay = 0.35, 2.5
    elif layer == "bass":                             # root on 1, fifth on 3, with pickups
        root = _in_range(chord[0], 40, 51)[0]
        for bar in range(BEATS // 4):
            for step, m, vel, length in ((0, root, 1.0, 0.75), (3, root + 7, 0.55, 0.3),
                                         (4, root + 7, 0.85, 0.75), (7, root, 0.5, 0.3)):
                _place(buf, at8(bar * 8 + step), _upright(m, length) * vel)
        wet, decay = 0.12, 1.2
    elif layer == "motion":                           # nylon guitar on the clave
        voices = lofi_chord(chord, key_pc)
        mute = int(0.32 * SR)
        for rep in range(BEATS // 8):
            for k, step in enumerate(CAFE["clave8"]):
                vel = (0.95 if step % 2 else 0.75) * rng.uniform(0.9, 1.0)
                for j, m in enumerate(voices):        # a quick roll, low string first
                    note = _pluck(m, "nylon", 0.5)
                    note[mute:] *= np.linspace(1.0, 0.0, note.size - mute)
                    _place(buf, at8(rep * 16 + step) + j * int(0.009 * SR), note * vel)
        buf /= len(voices) ** 0.5
        wet, decay = 0.2, 1.5
    elif layer == "sparkle":                          # the melody
        lead = CAFE["lead"].get(family, "vibes")
        for index, m, length in cafe_melody(chord, key_pc, seed):
            dur = max(0.5, length * eighth / SR * 1.2)
            _place(buf, at8(index), _pluck(m, lead, dur) * rng.uniform(0.8, 1.0))
        wet, decay = 0.3, 2.2
    else:                                             # brushes, rim click on the clave
        rim = _rim()
        for q in range(BEATS):
            _place(buf, at8(q * 2), _brush(rng, q % 2 == 1) * (0.5 if q % 2 else 0.3))
        for rep in range(BEATS // 8):
            for step in CAFE["clave8"]:
                _place(buf, at8(rep * 16 + step), rim * 0.45)
        wet, decay = 0.15, 1.0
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
    in the key's scale where possible, MIDI 64-79."""
    root, pcs = chord
    want = list(pcs) + [(root + 2) % 12, (root + 9) % 12]
    pool = sorted({m for pc in want for m in _in_range(pc, 64, 79)})
    step = max(1, len(pool) // 5)
    return pool[::step][:5] if len(pool) >= 5 else (pool * 5)[:5]


def phase_at(loops):
    """(16th offset, glide 0..1) of the drifting twin `loops` loops in: hold
    each offset for hold_loops, then crossfade to the next over glide_loops."""
    hold, glide = PULSE["hold_loops"], PULSE["glide_loops"]
    cycle = hold + glide
    k = int(loops // cycle)
    within = loops - k * cycle
    x = 0.0 if within < hold else _smoothstep(0.0, 1.0, (within - hold) / glide)
    return k % PULSE["cell16"], x


def _render_pulse(family, layer, chord, bpm, key_pc):
    n = loop_frames(bpm)
    beat = n // BEATS
    six = beat // 4
    eighth = beat // 2
    bars = BEATS // 4
    buf = np.zeros(n)
    if layer in ("motion", "phase"):
        onsets, order = pulse_cell(family)
        pitches = pulse_pitches(chord, key_pc)
        voice = "marimba" if layer == "motion" else PULSE["phase"].get(family, "vibes")
        shift = 0 if layer == "motion" else 12 if voice in ("marimba", "sine", "flute") else 0
        for bar in range(bars):
            for j, slot in enumerate(onsets):
                m = pitches[order[j]] + shift
                vel = 1.0 if slot % 4 == 0 else 0.78
                _place(buf, bar * 16 * six + slot * six, _pluck(m, voice, 0.9) * vel)
        wet, decay = (0.22, 1.8) if layer == "motion" else (0.3, 2.2)
    elif layer == "pad":                               # pulsing 8th-note chords that breathe
        voices = sorted(next(m for m in range(55, 67) if m % 12 == pc) for pc in chord[1])
        for i in range(bars * 8):
            breath = 0.55 + 0.45 * math.sin(math.pi * (i % 16) / 16.0)   # swell over 2 bars
            for j, m in enumerate(voices):
                _place(buf, i * eighth + j * int(0.003 * SR), _pluck(m, "ep", 0.5) * breath * 0.6)
        buf /= len(voices)
        wet, decay = 0.3, 2.0
    else:                                              # a long bass note per 2 bars, swelling
        root = _in_range(chord[0], 36, 47)[0]
        t = np.arange(2 * 4 * beat) / SR
        f = synth.freq(root)
        tone = (np.sin(2 * np.pi * f * t) + 0.3 * np.sin(2 * np.pi * 3 * f * t)
                + 0.12 * np.sin(2 * np.pi * 5 * f * t))
        env = np.sin(np.pi * np.clip(t / t[-1], 0, 1)) ** 1.5
        for half in range(2):
            _place(buf, half * 8 * beat, tone * env)
        wet, decay = 0.25, 2.5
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
    high chimes on the key's root, 2nd and 5th (safe over every chord of the
    key) in a long reverb, over a faint high hush."""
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
        steps = (0, 2, 7)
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
        self.n = loop_frames(bpm)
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
            self.chord = chord_spec(cfg, now)
            self.key_pc = (9 + conductor.fold_offset(room_state.root_offset(cfg))) % 12
        except Exception as e:
            self.log(f"bed: chord: {e}")
        try:
            mood = self.weather.mood(cfg, now)
        except Exception as e:
            self.log(f"bed: weather: {e}")
            mood = weather_mod.NEUTRAL
        for k in self.wx:
            self.wx[k] = _ramp(self.wx[k], float(mood.get(k, 0.0)), dt, WX_TAU_S, WX_TAU_S)
        self.levels = levels(sig.get("intensity", 0.0), sig.get("quiet_s", 0.0),
                             sig.get("waiting", 0), sig.get("tense", False), wx=self.wx)
        for deck in self.decks.values():
            deck.weight = _ramp(deck.weight, deck.target, dt, TAU_DECK_S, TAU_DECK_S)
            for name, lay in deck.layers.items():
                key = (deck.family, name, None if name in CHORDLESS else self.chord, deck.bpm,
                       deck.style, self.key_pc if deck.style in KEYED_STYLES else 9)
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
        for deck in self.decks.values():
            idx = (self.pos + np.arange(frames)) % deck.n
            wob = _wobble(self.pos, frames) if deck.style == "lofi" else None
            ph = phase_at(self.pos / deck.n) if deck.style == "pulse" else None
            six = deck.n // BEATS // 4
            for name, lay in deck.layers.items():
                # equal-power: two unrelated decks at 0.5 each keep the level
                g = lay.gain * math.sqrt(max(0.0, deck.weight)) * STYLE_TRIM.get(deck.style, 1.0)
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
        self.pos += frames
        return np.tanh(out * 1.1) / 1.1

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
        try:
            self.proc.stdin.write((block * 32767).astype(np.int16).tobytes())
        except (BrokenPipeError, OSError, ValueError):
            self.log("bed: player died; restarting")
            self._close()
            self.retry_at = self.clock() + 2.0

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

    def write_status(self):
        try:
            stateio.save_json(STATUS_FILE, {
                "updated": self.clock(), "playing": self.proc is not None,
                "master": round(self.master, 3), "chord": self.chord,
                "levels": {k: round(v, 3) for k, v in self.levels.items()},
                "style": settings(self.load_config())["style"],
                "focus": self.focus,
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
                if not active:
                    self._close()
                    self.decks.clear()
                    time.sleep(1.0)
                    continue
            tick += 1
            block = self.mix_block()
            if self.proc is None and self.clock() < self.retry_at:
                time.sleep(BLOCK / SR)      # no player: keep time, stay quiet
                continue
            self._write(block)              # blocks while the device drains: the clock

    def start(self):
        threading.Thread(target=self._render_loop, name="claudio-bed-render",
                         daemon=True).start()
        t = threading.Thread(target=self.run, name="claudio-bed", daemon=True)
        t.start()
        return t

    def _render_loop(self):
        while not self.stop_flag:
            self.render_pending(block=True)


def status():
    return stateio.load_json(STATUS_FILE, {}) or {}
