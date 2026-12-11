#!/usr/bin/env python3
"""Claudio Symphony — the room's global playback settings, resolved in one place.

Every play path (live event, echo, drone, nudge, jukebox, replay, preview) asks
here for mute, volume, key, scale, chord and quantize instead of reading
config.json itself. The rules are pinned by tests/test_room_matrix.py, which is
also the behaviour spec for a port.

Settings:
- muted        everything silent except previews (audio.play is the gate)
- master       voice gain multiplier: config master_gain, else the preset's,
               else 0.5; clamped 0..1
- volume_scale master relative to the preset's own level (1.0 = untouched),
               for sounds without a per-voice gain: the drone and the nudge
- root_offset  live transpose off A in semitones, clamped to a tritone
- harmony      pitch classes + phrase roots: the live chord when a progression
               (or the conductor) sets one, else a scale override, else None
- quant        grid settings: the preset's own block, else the global one

Layers, lowest first: defaults < the conductor's overlay < the user's
config.json. A conducted key (root_offset, scale_override, progression,
quant.grid) that the user set in config.json is held: the conductor never
changes it. Remove the key to hand it back. The overlay
(conductor-room.json) is written only by the conductor; the dominant hold
in it counts only while the conductor is on and the overlay is fresh.
"""
from __future__ import annotations

import copy
import math
import time
from dataclasses import dataclass
from typing import Optional

import config_store
import music
import paths
import stateio

DEFAULT_MASTER = 0.5
# Voice notes: samples peak near -2 dBFS, but authored voice gains sit near
# 0.5 and master near 0.5-0.75, so notes landed 12-20 dB under the sample.
# +6 dB puts a full-level note at about voice x master; audio.play still
# clamps the final gain at 1.0, so a single note never clips.
NOTE_MAKEUP = 2.0
DEFAULT_DRONE_GAIN = 0.45
DEFAULT_PROGRESSION = {"preset": "pop", "steps": list(music.PROGRESSIONS["pop"]),
                       "enabled": True}
OVERLAY_FILE = paths.STATE_DIR / "conductor-room.json"
CONDUCTED = ("root_offset", "scale_override", "progression")   # plus quant.grid
HOLD_FRESH_S = 30.0         # the conductor's dominant hold expires after this


def _num(value, default):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return n if math.isfinite(n) else default


def load(cfg=None):
    return cfg if isinstance(cfg, dict) else config_store.load()


def overlay():
    o = stateio.load_json(OVERLAY_FILE, {})
    return o if isinstance(o, dict) else {}


def held(cfg=None):
    """Conducted keys the user set, so the conductor must leave them alone."""
    c = load(cfg)
    out = {k for k in CONDUCTED if k in c}
    if "grid" in (c.get("quant") if isinstance(c.get("quant"), dict) else {}):
        out.add("quant.grid")
    return out


def effective(cfg=None, ov=None):
    """The user's config over the conductor's overlay over defaults. Pass the
    raw config.json dict: a key present there is held by the user."""
    c = dict(load(cfg))
    o = overlay() if ov is None else ov
    for k in CONDUCTED:
        if k not in c and k in o:
            c[k] = copy.deepcopy(o[k])
    uq = c.get("quant") if isinstance(c.get("quant"), dict) else {}
    oq = o.get("quant") if isinstance(o.get("quant"), dict) else {}
    if "grid" not in uq and "grid" in oq:
        c["quant"] = dict(uq, grid=oq["grid"])
    if not isinstance(c.get("progression"), dict):
        c["progression"] = copy.deepcopy(DEFAULT_PROGRESSION)
    return c


def _dominant_hold(raw, now=None):
    """The conductor's chord hold, unless the user holds the progression."""
    if "progression" in raw:
        return None
    import conductor
    if not conductor.settings(raw)["enabled"]:
        return None
    if conductor.current is not None:         # in the receiver: live, no file
        return conductor.current.chord_override()
    o = overlay()
    now = time.time() if now is None else now
    if now - _num(o.get("updated"), 0.0) > HOLD_FRESH_S:
        return None
    return o.get("chord_override")


def muted(cfg=None):
    return bool(load(cfg).get("muted"))


def master(preset=None, cfg=None):
    preset = preset or {}
    base = _num(preset.get("master_gain"), DEFAULT_MASTER)
    m = load(cfg).get("master_gain")
    return max(0.0, min(1.0, base if m is None else _num(m, base)))


def volume_scale(preset=None, cfg=None):
    base = max(0.0, min(1.0, _num((preset or {}).get("master_gain"), DEFAULT_MASTER)))
    m = master(preset, cfg)
    if base <= 0.0:
        return 1.0 if m > 0.0 else 0.0
    return m / base


def drone_gain(preset=None, cfg=None):
    """The drone bed's level: config drone_gain, else the preset's, else 0.45,
    scaled by volume_scale so the master slider moves the drone too."""
    preset = preset or {}
    c = load(cfg)
    base = _num(preset.get("drone_gain"), DEFAULT_DRONE_GAIN)
    g = base if c.get("drone_gain") is None else _num(c.get("drone_gain"), base)
    return max(0.0, min(1.0, g)) * volume_scale(preset, c)


def root_offset(cfg=None):
    n = _num(effective(cfg).get("root_offset", 0) or 0, 0)
    return max(-6, min(6, int(round(n))))


def chord(cfg=None, now=None):
    """(pcs, roots, label) for the chord live now, or (None, None, None).
    Roots = chord root + fifth so phrase landings stay chordal."""
    raw = load(cfg)
    prog = effective(raw).get("progression") or {}
    label = None
    if prog.get("enabled"):
        _, label = music.chord_step(prog, now)
    # Outcome harmony: while the conductor hears trouble, the room sits on the
    # dominant until the work resolves.
    label = _dominant_hold(raw, now) or label
    c = music.CHORDS.get(label) if label else None
    if not c:
        return None, None, None
    pcs, root = c
    return list(pcs), [root, (root + 7) % 12], label


def scale(session=None, cfg=None):
    """(pcs, roots, name) for a scale override: session pin > config > none."""
    if session:
        sess = stateio.load_json(paths.SESSIONS_FILE, {}) or {}
        name = ((sess.get("active") or {}).get(session) or {}).get("scale_override")
        if name in music.SCALES:
            return music.SCALES[name] + (name,)
    name = effective(cfg).get("scale_override")
    if name in music.SCALES:
        return music.SCALES[name] + (name,)
    return None, None, None


def harmony(session=None, cfg=None, now=None):
    """(pcs, roots) the melody should use: the live chord supersedes a scale
    override; (None, None) leaves the preset's own scale."""
    c = load(cfg)
    pcs, roots, _ = chord(c, now)
    if pcs:
        return pcs, roots
    pcs, roots, _ = scale(session, c)
    return pcs, roots


def drone_semis(cfg=None, now=None):
    """The drone's transpose: root_offset, plus the chord root (nearest move
    off A) when `drone_chords` is on. Clamped to ±9."""
    c = load(cfg)
    off = root_offset(c)
    if effective(c).get("drone_chords"):
        _, _, label = chord(c, now)
        ch = music.CHORDS.get(label) if label else None
        if ch:
            off += ((int(ch[1]) - 9 + 6) % 12) - 6
    return max(-9, min(9, off))


def quant(preset=None):
    """Grid settings for a note: the preset's own quant block, else global
    (quant.quant_settings, which layers the conductor's grid)."""
    q = (preset or {}).get("quant")
    if q is not None:
        return q
    import quant
    return quant.quant_settings()


@dataclass(frozen=True)
class Room:
    """One read of every setting, for a path that plays several things."""
    muted: bool
    master: float
    volume_scale: float
    root_offset: int
    pcs: Optional[list]
    roots: Optional[list]


def resolve(preset=None, session=None, cfg=None, now=None):
    c = load(cfg)
    pcs, roots = harmony(session, c, now)
    return Room(muted=muted(c), master=master(preset, c),
                volume_scale=volume_scale(preset, c), root_offset=root_offset(c),
                pcs=pcs, roots=roots)
