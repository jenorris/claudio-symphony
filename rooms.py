#!/usr/bin/env python3
"""Room mode: the room is one family of similar presets, played as a band.

The family follows the time of day (daypart.family_for): bells and air in the
morning, wood and strings at midday, and so on, with the day of the year
picking among a part's candidates. When the day part turns, the room waits
for a quiet gap (`QUIET_SWITCH_S` with no room events) before it changes
family, so a change never lands mid-phrase.

The family's presets form the ensemble, rotated so today's anchor comes
first; orchestra.py turns sessions into players (lead, counter, bass,
bells). Every seated session resolves to the anchor preset; the roles pick
the other presets per event.

Families, rotation order and per-part families can be overridden in
rooms.json in the config dir. The room state and the seats live in
sessions.json, so seating happens under the same lock as the session records.
"""
from __future__ import annotations

import copy

import daypart
import paths
import stateio

DEFAULT_ROOMS = {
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
    "dayparts": {},             # per-part family overrides; see daypart.py
}

QUIET_SWITCH_S = 120.0          # a day-part family change waits for this much quiet


def load(path=None):
    """Defaults, with any top-level keys from rooms.json replacing them."""
    rooms = copy.deepcopy(DEFAULT_ROOMS)
    custom = stateio.load_json(path or paths.ROOMS_FILE, None)
    if isinstance(custom, dict):
        for key in ("order", "families", "dayparts"):
            if key in custom:
                rooms[key] = custom[key]
    return rooms


def order(rooms, names):
    """Families in rotation order that have at least one installed preset."""
    have = set(names)
    out = []
    for fam in rooms.get("order") or list((rooms.get("families") or {}).keys()):
        if any(p in have for p in (rooms.get("families") or {}).get(fam, [])):
            out.append(fam)
    return out


def ensemble(rooms, family, names, day=0):
    """The family's installed presets, rotated so day `day`'s anchor leads."""
    have = set(names)
    presets = [p for p in (rooms.get("families") or {}).get(family, []) if p in have]
    if not presets:
        return []
    k = int(day or 0) % len(presets)
    return presets[k:] + presets[:k]


def _present(active, now, ttl, exclude=None):
    """Sessions still around that room mode would place: not ended, seen
    within the TTL, and not pinned to a preset of their own."""
    return {sid: rec for sid, rec in active.items()
            if sid != exclude and not rec.get("ended") and not rec.get("preset_pinned")
            and now - float(rec.get("last_seen", 0) or 0) <= ttl}


def touch(doc, now):
    """Record room activity (call under the sessions lock on every seated
    event), so the quiet gap counts from the last note."""
    doc.setdefault("room", {})["last_active"] = float(now)


def _open(room, family, rooms, names, now):
    room["family"] = family
    room["part"] = daypart.part(now)
    room["day"] = daypart.day_index(now)
    room["ensemble"] = ensemble(rooms, family, names, room["day"])


def settle(doc, rooms, names, now, quiet_s=QUIET_SWITCH_S):
    """Keep the room on the family for this part of the day. A new part takes
    over only after `quiet_s` without room events. Returns the family, or
    None when no family has an installed preset."""
    fams = order(rooms, names)
    if not fams:
        return None
    room = doc.setdefault("room", {})
    idle = now - float(room.get("last_active", 0) or 0)
    if room.get("family") not in fams or (
            room.get("part") != daypart.part(now) and idle >= quiet_s):
        _open(room, daypart.family_for(fams, now, rooms.get("dayparts")), rooms, names, now)
    elif not room.get("ensemble"):
        room["ensemble"] = ensemble(rooms, room["family"], names, room.get("day", 0))
    return room["family"]


def _seat_for(room):
    lead = (room.get("ensemble") or [None])[0]
    return {"family": room.get("family"), "preset": lead, "transpose": 0} if lead else None


def allocate(doc, session_id, rooms, names, now, ttl):
    """Seat `session_id` (mutates `doc`, the sessions.json dict) on the room's
    anchor preset and return the seat, or None when no family is installed.
    The seat follows the room when its family changes."""
    if settle(doc, rooms, names, now) is None:
        return None
    seat = _seat_for(doc["room"])
    if seat is None:
        return None
    rec = doc.setdefault("active", {}).setdefault(session_id, {})
    cur = rec.get("room_seat") or {}
    if (cur.get("family"), cur.get("preset")) != (seat["family"], seat["preset"]):
        rec["room_seat"] = dict(seat, role=cur.get("role"))
    touch(doc, now)
    return rec["room_seat"]


def next_room(doc, rooms, names, now, ttl):
    """Open the next family now (held until the day part turns) and reseat
    every present session. Returns the new family name, or None."""
    fams = order(rooms, names)
    if not fams:
        return None
    room = doc.setdefault("room", {})
    cur = room.get("family")
    family = fams[(fams.index(cur) + 1) % len(fams)] if cur in fams else fams[0]
    _open(room, family, rooms, names, now)
    active = doc.setdefault("active", {})
    for rec in active.values():
        rec.pop("room_seat", None)
    seat = _seat_for(room)
    for rec in _present(active, now, ttl).values():
        if seat:
            rec["room_seat"] = dict(seat)
    return family
