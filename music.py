#!/usr/bin/env python3
"""Pure shared music-domain definitions used by hooks, CLI, TUI, and web UI."""
from __future__ import annotations

import time

import hook_events


MAPPABLE_EVENTS = list(hook_events.ALL_EVENTS)
HOOK_EVENTS = list(hook_events.CLAUDE_EVENTS)

SCALES = {
    "A_major": ([9, 11, 1, 2, 4, 6, 8], [9, 4]),
    "A_pent": ([9, 11, 1, 4, 6], [9, 4]),
    "A_lydian": ([9, 11, 1, 3, 4, 6, 8], [9, 4]),
    "A_lydian_pent": ([9, 11, 1, 3, 6], [9, 6]),
    "A_dorian": ([9, 11, 0, 2, 4, 6, 7], [9, 4]),
    "A_aeolian": ([9, 11, 0, 2, 4, 5, 7], [9, 4]),
    "A_in_sen": ([9, 10, 2, 4, 7], [9, 4]),      # in-sen: 1 ♭2 4 5 ♭7 = A B♭ D E G
    "A_phrygian": ([9, 10, 0, 2, 4, 5, 7], [9, 4]),
    "A_yo": ([9, 11, 2, 4, 7], [9, 4]),
    "A_minor_pent": ([9, 0, 2, 4, 7], [9, 4]),
    "A_hijaz": ([9, 10, 1, 2, 4, 5, 7], [9, 4]),
}

CHORDS = {
    "A": ([9, 1, 4], 9), "Am": ([9, 0, 4], 9),
    "B": ([11, 3, 6], 11), "Bm": ([11, 2, 6], 11),
    "C": ([0, 4, 7], 0), "C#m": ([1, 4, 8], 1),
    "D": ([2, 6, 9], 2), "Dm": ([2, 5, 9], 2),
    "E": ([4, 8, 11], 4), "Em": ([4, 7, 11], 4),
    "F": ([5, 9, 0], 5), "F#m": ([6, 9, 1], 6),
    "G": ([7, 11, 2], 7),
}

PROGRESSIONS = {
    "pop": ["A", "E", "F#m", "D"],
    "doo_wop": ["A", "F#m", "D", "E"],
    "andalusian": ["Am", "G", "F", "E"],
    "canon": ["A", "E", "F#m", "C#m", "D", "A", "D", "E"],
    "lofi": ["Bm", "E", "A", "F#m"],
}


def chord_step(progression, now=None):
    steps = progression.get("steps") or []
    if not steps:
        return None, None
    seconds = max(2.0, float(progression.get("step_s", 8) or 8))
    # t0 (optional): when the progression last restarted, so a new progression
    # starts on its first chord and a tempo change keeps the current chord.
    t = (now if now is not None else time.time()) - float(progression.get("t0") or 0)
    index = int(t // seconds) % len(steps)
    return index, steps[index]


def expand_pcs_to_midis(pitch_classes, low=57, high=88):
    return [midi for midi in range(low, high + 1) if midi % 12 in pitch_classes]


def mapping_event_name(event_name):
    return "PostToolUse" if event_name == "PostToolUseFailure" else event_name


# ---------- naming (spelled for the key) ----------

SHARPS = ["C", "C♯", "D", "D♯", "E", "F", "F♯", "G", "G♯", "A", "A♯", "B"]
FLATS = ["C", "D♭", "D", "E♭", "E", "F", "G♭", "G", "A♭", "A", "B♭", "B"]
FLAT_KEYS = {5, 10, 3, 8, 1, 6}      # F, B♭, E♭, A♭, D♭, G♭ major: spell with flats
QUALITIES = {(0, 4, 7): "", (0, 3, 7): "m", (0, 3, 6): "°", (0, 4, 8): "+",
             (0, 5, 7): "sus4", (0, 2, 7): "sus2"}

def note_name(pc, key_pc=9):
    return (FLATS if key_pc % 12 in FLAT_KEYS else SHARPS)[pc % 12]


def chord_name(chord, key_pc=9):
    """bed.json's [root_pc, [pcs]] -> "F♯m". None when there is no chord."""
    try:
        root, pcs = int(chord[0]), [int(p) for p in chord[1]]
    except (TypeError, ValueError, IndexError):
        return None
    shape = tuple(sorted({(p - root) % 12 for p in pcs}))
    q = QUALITIES.get(shape)
    return note_name(root, key_pc) + (q if q is not None else "")


MAJOR_FIFTHS = {0: 0, 7: 1, 2: 2, 9: 3, 4: 4, 11: 5, 6: 6, 5: -1, 10: -2, 3: -3, 8: -4, 1: -5}


def key_signature(tonic_pc, minor=False):
    """Sharps (+) or flats (-) in the key signature: A major +3, A minor 0."""
    return MAJOR_FIFTHS[((tonic_pc + 3) % 12) if minor else tonic_pc % 12]
