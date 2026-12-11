#!/usr/bin/env python3
"""Tempo from activity.

Agent work has a pulse: a burst of tool calls every couple of seconds, a long
think, another burst. This module turns the gaps between events into a tempo so
the note grid (quant.quant_delay) breathes with the session instead of a fixed
BPM.

Each gap between onsets is folded by octaves into one BPM band (60-120 by
default: a 3.3 s gap is 18 BPM, x4 = 72), because "twice as fast" is the same
groove. Folded values sit on a circle (log2 of the band), so their circular
mean gives a tempo and its resultant length gives "groove": 1.0 when every gap
agrees, near 0 when the work is ragged. Both are smoothed so one odd gap does
not lurch the grid.

The receiver feeds onsets (event timestamps, so batched exports still measure
the real cadence) and writes state/tempo.json; quant.quant_settings reads it
when config quant.follow is on, in any process.
"""
from __future__ import annotations

import bisect
import cmath
import json
import math
import threading
import time

LO_BPM, HI_BPM = 60.0, 120.0    # one octave: every gap folds to one value here
MIN_GAP_S = 0.12                # closer onsets are one gesture (parallel tools)
MAX_GAP_S = 8.0                 # longer gaps are pauses, not pulse
WINDOW_S = 90.0                 # onsets older than this are forgotten
MAX_ONSETS = 32
MIN_GAPS = 4                    # need this many usable gaps before a tempo
SMOOTH = 0.35                   # EMA weight of each new estimate
STALE_S = 120.0                 # no onset this long: fall back to the fixed BPM


def fold(gap_s, lo=LO_BPM, hi=HI_BPM):
    """BPM of one gap, moved by octaves into [lo, hi)."""
    bpm = 60.0 / gap_s
    while bpm < lo:
        bpm *= 2.0
    while bpm >= hi:
        bpm /= 2.0
    return bpm


def _phase(bpm, lo=LO_BPM, hi=HI_BPM):
    return 2 * math.pi * math.log2(bpm / lo) / math.log2(hi / lo)


def _bpm(angle, lo=LO_BPM, hi=HI_BPM):
    frac = (angle / (2 * math.pi)) % 1.0
    return lo * (hi / lo) ** frac


def estimate(gaps, lo=LO_BPM, hi=HI_BPM):
    """(bpm, groove) from gap lengths in seconds, or None if too few."""
    usable = [g for g in gaps if MIN_GAP_S <= g <= MAX_GAP_S]
    if len(usable) < MIN_GAPS:
        return None
    z = sum(cmath.exp(1j * _phase(fold(g, lo, hi), lo, hi)) for g in usable) / len(usable)
    return _bpm(cmath.phase(z), lo, hi), abs(z)


class TempoTracker:
    """Thread-safe. observe() per event; bpm()/snapshot() from anywhere."""

    def __init__(self, state_file=None, clock=time.time):
        self.state_file = state_file
        self.clock = clock
        self.onsets: list[float] = []      # event timestamps, sorted
        self.z = None                      # smoothed mean vector
        self.last_seen = None              # wall clock of the latest onset
        self.lock = threading.Lock()

    def observe(self, t=None):
        now = self.clock()
        t = now if t is None else float(t)
        with self.lock:
            if self.onsets and abs(t - self.onsets[-1]) < MIN_GAP_S:
                self.last_seen = now       # same gesture: refresh, no new gap
                return
            bisect.insort(self.onsets, t)
            newest = self.onsets[-1]
            self.onsets = [o for o in self.onsets if newest - o <= WINDOW_S][-MAX_ONSETS:]
            self.last_seen = now
            gaps = [b - a for a, b in zip(self.onsets, self.onsets[1:])]
            est = estimate(gaps)
            if est is None:
                return
            bpm, groove = est
            v = groove * cmath.exp(1j * _phase(bpm))
            self.z = v if self.z is None else (1 - SMOOTH) * self.z + SMOOTH * v
            snap = self._snapshot_locked(now)
        self._write(snap)

    def _snapshot_locked(self, now):
        if self.z is None or self.last_seen is None or now - self.last_seen > STALE_S:
            return {"bpm": None, "groove": 0.0, "anchor": None, "updated": self.last_seen}
        return {"bpm": round(_bpm(cmath.phase(self.z)), 1),
                "groove": round(min(1.0, abs(self.z)), 2),
                "anchor": self.onsets[-1] if self.onsets else None,
                "updated": self.last_seen}

    def snapshot(self):
        with self.lock:
            return self._snapshot_locked(self.clock())

    def _write(self, snap):
        if not self.state_file:
            return
        try:
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(snap))
            tmp.replace(self.state_file)
        except Exception:
            pass


def read_live(state_file, now=None):
    """Live tempo for other processes: {bpm, groove, anchor} or None if stale."""
    try:
        snap = json.loads(state_file.read_text())
    except Exception:
        return None
    now = time.time() if now is None else now
    if not snap.get("bpm") or now - float(snap.get("updated") or 0) > STALE_S:
        return None
    return snap
