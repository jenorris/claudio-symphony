#!/usr/bin/env python3
"""Room mode: concurrent sessions share one family of similar presets.

A room is one family (wood, bells, strings, ...). Each new session takes the
next free seat, a (preset, transpose) pair, so neighbours differ in both
instrument and register while the room keeps one colour. Seats walk the
family's presets with pitches cycling 0 / +7 / -5: moving an A-major
pentatonic preset up a fifth or down a fourth keeps 4 of its 5 notes, so the
layers blend. When every seated session has gone, the next session opens the
next family in the rotation.

Families, rotation order and pitches can be overridden in rooms.json in the
config dir. The room state and the seats live in sessions.json so seat
allocation happens under the same lock as the session records.
"""
from __future__ import annotations

import copy

import paths
import stateio

DEFAULT_ROOMS = {
    # Alternates warm and bright so each new room is a clear change of colour.
    "order": ["wood", "bells", "strings", "keys", "air", "sparse"],
    "families": {
        "wood": ["whittle", "sunbar", "meadow", "glow", "thumbgrove"],
        "bells": ["chapelbright", "peal", "hum", "glassbright", "sunbronze", "isleshine",
                  "daybreak"],
        "strings": ["courtly", "courtyard", "porchstrum", "sunraga", "shimmerwire",
                    "sunchamber"],
        "keys": ["lounge", "tinewarm", "velveteen", "felt", "junoglow"],
        "air": ["highland", "clayround", "choirloft", "breeze"],
        "sparse": ["wisp", "rainfall", "droplet", "firefly", "paper", "brook", "toybox",
                   "koto"],
    },
    # Semitones. Playback-rate shifts also change duration and timbre, so stay
    # within about a fifth.
    "pitches": [0, 7, -5],
}

MAX_TRANSPOSE = 12


def load(path=None):
    """Defaults, with any top-level keys from rooms.json replacing them."""
    rooms = copy.deepcopy(DEFAULT_ROOMS)
    custom = stateio.load_json(path or paths.ROOMS_FILE, None)
    if isinstance(custom, dict):
        for key in ("order", "families", "pitches"):
            if key in custom:
                rooms[key] = custom[key]
    return rooms


def _clamp(t):
    try:
        return max(-MAX_TRANSPOSE, min(MAX_TRANSPOSE, int(t)))
    except (TypeError, ValueError):
        return 0


def order(rooms, names):
    """Families in rotation order that have at least one installed preset."""
    have = set(names)
    out = []
    for fam in rooms.get("order") or list((rooms.get("families") or {}).keys()):
        if any(p in have for p in (rooms.get("families") or {}).get(fam, [])):
            out.append(fam)
    return out


def seats(rooms, family, names):
    """Seat order for one family: every preset once per pass, the pitch
    rotating per preset and per pass, so all preset x pitch pairs appear."""
    have = set(names)
    presets = [p for p in (rooms.get("families") or {}).get(family, []) if p in have]
    pitches = [_clamp(p) for p in (rooms.get("pitches") or [0])] or [0]
    out = []
    for k in range(len(pitches)):
        for i, p in enumerate(presets):
            out.append({"family": family, "preset": p,
                        "transpose": pitches[(i + k) % len(pitches)]})
    return out


def _present(active, now, ttl, exclude=None):
    """Sessions still around that room mode would place: not ended, seen
    within the TTL, and not pinned to a preset of their own."""
    return {sid: rec for sid, rec in active.items()
            if sid != exclude and not rec.get("ended") and not rec.get("preset_pinned")
            and now - float(rec.get("last_seen", 0) or 0) <= ttl}


def _live(active, now, ttl, exclude=None):
    """Present sessions that hold a seat."""
    return {sid: rec for sid, rec in _present(active, now, ttl, exclude).items()
            if rec.get("room_seat")}


def _key(seat):
    return (seat["preset"], seat["transpose"])


def _advance(room, fams):
    cur = room.get("family")
    room["family"] = fams[(fams.index(cur) + 1) % len(fams)] if cur in fams else fams[0]
    return room["family"]


def _seat(active, session_id, family, rooms, names, now, ttl):
    """Give `session_id` the first free seat in `family`; once every seat is
    taken, the least-used one (earliest in seat order wins ties)."""
    options = seats(rooms, family, names)
    if not options:
        return None
    taken = {}
    for r in _live(active, now, ttl, exclude=session_id).values():
        s = r["room_seat"]
        if s.get("family") == family:
            taken[_key(s)] = taken.get(_key(s), 0) + 1
    seat = dict(min(options, key=lambda s: taken.get(_key(s), 0)))
    active.setdefault(session_id, {})["room_seat"] = seat
    return seat


def allocate(doc, session_id, rooms, names, now, ttl):
    """Seat `session_id` (mutates `doc`, the sessions.json dict) and return
    its seat, or None when no family has an installed preset. A session keeps
    its seat for life; an empty room opens the next family."""
    active = doc.setdefault("active", {})
    rec = active.setdefault(session_id, {})
    if rec.get("room_seat"):
        return rec["room_seat"]
    fams = order(rooms, names)
    if not fams:
        return None
    room = doc.setdefault("room", {})
    if not _live(active, now, ttl, exclude=session_id) or room.get("family") not in fams:
        _advance(room, fams)
    return _seat(active, session_id, room["family"], rooms, names, now, ttl)


def next_room(doc, rooms, names, now, ttl):
    """Open the next family now and reseat every live session in it, oldest
    first. Returns the new family name, or None."""
    fams = order(rooms, names)
    if not fams:
        return None
    active = doc.setdefault("active", {})
    live = sorted(_present(active, now, ttl),
                  key=lambda sid: float(active[sid].get("first_seen", 0) or 0))
    family = _advance(doc.setdefault("room", {}), fams)
    for rec in active.values():
        rec.pop("room_seat", None)
    for sid in live:
        _seat(active, sid, family, rooms, names, now, ttl)
    return family
