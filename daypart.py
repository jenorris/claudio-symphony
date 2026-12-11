#!/usr/bin/env python3
"""Time of day: which family plays, and the material and pacing it plays with.

The day follows an arousal arc. Music-psychology findings on emotion and
mode/tempo/register (the Gabrielsson & Lindström review) are the basis: brighter modes (Lydian, major), a higher register and faster harmonic
rhythm read as alert and positive; Dorian, the minor pentatonic, a lower
register and slower chords read calm. So mornings are bright and lifted,
midday is the busiest, the afternoon softens, the evening warms and slows,
and the night thins out.

Each part names a backing-bed tempo (`bed_bpm`, see bed.py), candidate families (the day of the year picks one, so the
same part sounds different on different days), the progressions and scales
the conductor picks from when the mood is not dark, a register lean for the
tool motifs (pool steps up or down), and a chord-length factor. Failures
still darken the music at any hour (conductor MOOD_RULES).

rooms.json may override the families per part: {"dayparts": {"night": ["keys"]}}.
"""
from __future__ import annotations

import time

PARTS = (               # (name, start hour, local time)
    ("night", 0),
    ("morning", 6),
    ("midday", 11),
    ("afternoon", 14),
    ("evening", 18),
    ("night", 22),
)

PROFILES = {
    "morning": {"bed_bpm": 82, "families": ["bells", "air"], "progressions": ["canon", "pop"],
                "scales": ["A_lydian", "A_major", "A_pent"], "register": 1, "chord_scale": 1.0},
    "midday": {"bed_bpm": 88, "families": ["wood", "strings"], "progressions": ["pop", "doo_wop"],
               "scales": ["A_pent", "A_major"], "register": 0, "chord_scale": 0.85},
    "afternoon": {"bed_bpm": 78, "families": ["strings", "keys"], "progressions": ["doo_wop", "lofi"],
                  "scales": ["A_dorian", "A_pent", "A_yo"], "register": 0, "chord_scale": 1.0},
    "evening": {"bed_bpm": 70, "families": ["keys", "air"], "progressions": ["lofi", "doo_wop"],
                "scales": ["A_dorian", "A_yo", "A_pent"], "register": -1, "chord_scale": 1.35},
    "night": {"bed_bpm": 60, "families": ["sparse", "keys"], "progressions": ["lofi"],
              "scales": ["A_minor_pent", "A_yo", "A_dorian"], "register": -1, "chord_scale": 1.6},
}


def _local(now=None):
    return time.localtime(time.time() if now is None else now)


def part(now=None):
    """The day part at `now` (epoch seconds, local time)."""
    hour = _local(now).tm_hour
    name = PARTS[0][0]
    for n, start in PARTS:
        if hour >= start:
            name = n
    return name


def day_index(now=None):
    return _local(now).tm_yday


def profile(now=None):
    return PROFILES[part(now)]


def family_for_part(name, available, now=None, overrides=None):
    """The family for day part `name` today: one of its candidates that is
    installed, chosen by the day of the year; else any installed family."""
    if not available:
        return None
    wanted = (overrides or {}).get(name) or PROFILES[name]["families"]
    options = [f for f in wanted if f in available] or list(available)
    return options[day_index(now) % len(options)]


def family_for(available, now=None, overrides=None):
    """The family for this part of today."""
    return family_for_part(part(now), available, now, overrides)


BLEND_S = 1800.0        # the bed crossfades parts over this window, centred on each boundary


def blend(now=None):
    """{part: weight} for the backing bed at `now`: one part at full weight,
    or, within BLEND_S/2 of a boundary, the outgoing and incoming parts
    crossfading linearly. Weights sum to 1."""
    lt = _local(now)
    sec = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
    half = BLEND_S / 2.0
    for (prev, _), (nxt, start) in zip(PARTS, PARTS[1:]):
        if prev == nxt:
            continue
        b = start * 3600
        if abs(sec - b) < half:
            w = (sec - (b - half)) / BLEND_S
            return {prev: 1.0 - w, nxt: w}
    return {part(now): 1.0}
