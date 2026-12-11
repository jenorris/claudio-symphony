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

The parts follow the sun (config.json {"daylight": {"mode": "sun"}}, the
default): morning starts at sunrise, midday an hour before solar noon,
afternoon two hours after it, evening an hour before sunset (golden hour),
and night three hours after sunset (not before 21:00, not after 23:30).
Sunrise, noon and sunset are computed locally (the NOAA solar equations),
for `daylight.lat`/`lon` if set, else for the reference city of the system
time zone (/usr/share/zoneinfo/zone.tab). Nothing leaves the machine. Where
the sun gives no usable day (polar days and nights) or no location is
known, the fixed clock hours below apply, as they do with mode "clock".
"""
from __future__ import annotations

import calendar
import math
import os
import time
from pathlib import Path

PARTS = (               # clock mode: (name, start hour, local time)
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


# ---------------- daylight ----------------

ZONE_TAB = Path("/usr/share/zoneinfo/zone.tab")
SETTINGS_TTL_S = 60.0
_settings_cache = [0.0, None]
_bounds_cache = {}


def zone_name():
    """The system time zone's IANA name, e.g. 'America/New_York', or None."""
    tz = os.environ.get("TZ", "").lstrip(":")
    if "/" in tz and not tz.startswith("/"):
        return tz
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return None
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else None


def _iso6709(part, deg_digits):
    sign = -1.0 if part[0] == "-" else 1.0
    digits = part[1:]
    d = int(digits[:deg_digits])
    m = int(digits[deg_digits:deg_digits + 2])
    sec = int(digits[deg_digits + 2:deg_digits + 4] or 0)
    return sign * (d + m / 60.0 + sec / 3600.0)


def zone_location(name=None, tab=ZONE_TAB):
    """(lat, lon) of a time zone's reference city from zone.tab, or None."""
    name = name or zone_name()
    if not name:
        return None
    try:
        lines = Path(tab).read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        cols = line.split("\t")
        if len(cols) >= 3 and cols[2] == name and not line.startswith("#"):
            coord = cols[1]
            split = max(coord.rfind("+"), coord.rfind("-"))
            lat_s, lon_s = coord[:split], coord[split:]
            return _iso6709(lat_s, 2), _iso6709(lon_s, 3)
    return None


def daylight_settings(cfg=None):
    """{"mode": "sun"|"clock", "lat", "lon", "source"}. Config is re-read at
    most once a minute; ROOMTONE_DAYLIGHT=clock forces clock mode (tests)."""
    if (os.environ.get("ROOMTONE_DAYLIGHT") or os.environ.get("CLAUDIO_DAYLIGHT")) == "clock":
        return {"mode": "clock", "lat": None, "lon": None, "source": "env"}
    now = time.monotonic()
    if cfg is None and _settings_cache[1] is not None and now - _settings_cache[0] < SETTINGS_TTL_S:
        return _settings_cache[1]
    if cfg is None:
        import config_store
        cfg = config_store.load()
    d = cfg.get("daylight") if isinstance(cfg.get("daylight"), dict) else {}
    out = {"mode": "clock" if d.get("mode") == "clock" else "sun", "lat": None, "lon": None,
           "source": None}
    try:
        if d.get("lat") is not None and d.get("lon") is not None:
            out.update(lat=float(d["lat"]), lon=float(d["lon"]), source="config")
    except (TypeError, ValueError):
        pass
    if out["lat"] is None:
        loc = zone_location()
        if loc:
            out.update(lat=loc[0], lon=loc[1], source=f"time zone {zone_name()}")
    _settings_cache[:] = [now, out]
    return out


def sun_times(y, m, d, lat, lon):
    """{"sunrise", "noon", "sunset"} as epoch seconds for that calendar date
    at (lat, lon), from the NOAA solar equations; None in polar day/night."""
    n = time.strptime(f"{y}-{m}-{d}", "%Y-%m-%d").tm_yday
    g = 2 * math.pi / 365.0 * (n - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    phi = math.radians(lat)
    x = (math.cos(math.radians(90.833)) / (math.cos(phi) * math.cos(decl))
         - math.tan(phi) * math.tan(decl))
    if not -1.0 <= x <= 1.0:
        return None
    ha = math.degrees(math.acos(x))
    base = calendar.timegm((y, m, d, 0, 0, 0))
    return {"sunrise": base + (720 - 4 * (lon + ha) - eqtime) * 60,
            "noon": base + (720 - 4 * lon - eqtime) * 60,
            "sunset": base + (720 - 4 * (lon - ha) - eqtime) * 60}


def _clock_bounds(midnight):
    return [(n, midnight + h * 3600) for n, h in PARTS]


def boundaries(now=None):
    """[(part, start epoch)] for the local day containing `now`, from local
    midnight, in order. Sun-anchored when possible, else clock hours."""
    now = time.time() if now is None else now
    lt = _local(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    st = daylight_settings()
    key = (lt.tm_year, lt.tm_yday, st["mode"], st["lat"], st["lon"])
    hit = _bounds_cache.get(key)
    if hit is not None:
        return hit
    out = _clock_bounds(midnight)
    if st["mode"] == "sun" and st["lat"] is not None:
        sun = sun_times(lt.tm_year, lt.tm_mon, lt.tm_mday, st["lat"], st["lon"])
        if sun:
            night = min(max(sun["sunset"] + 3 * 3600, midnight + 21 * 3600), midnight + 23.5 * 3600)
            cand = [("night", midnight), ("morning", sun["sunrise"]),
                    ("midday", sun["noon"] - 3600), ("afternoon", sun["noon"] + 7200),
                    ("evening", sun["sunset"] - 3600), ("night", night)]
            starts = [t for _, t in cand]
            if all(b - a >= BLEND_S for a, b in zip(starts, starts[1:])):
                out = cand
    if len(_bounds_cache) > 8:
        _bounds_cache.clear()
    _bounds_cache[key] = out
    return out


def part(now=None):
    """The day part at `now` (epoch seconds; local time)."""
    if daylight_settings()["mode"] == "clock" and now is None:
        hour = _local(now).tm_hour                 # clock mode honours a patched _local
        name = PARTS[0][0]
        for n, start in PARTS:
            if hour >= start:
                name = n
        return name
    now = time.time() if now is None else now
    name = "night"
    for n, start in boundaries(now):
        if now >= start:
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
    or, within BLEND_S/2 of a boundary (sunrise, sunset, ...), the outgoing
    and incoming parts crossfading linearly. Weights sum to 1."""
    half = BLEND_S / 2.0
    if daylight_settings()["mode"] == "clock" and now is None:
        lt = _local(now)
        sec = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
        for (prev, _), (nxt, start) in zip(PARTS, PARTS[1:]):
            if prev != nxt and abs(sec - start * 3600) < half:
                w = (sec - (start * 3600 - half)) / BLEND_S
                return {prev: 1.0 - w, nxt: w}
        return {part(now): 1.0}
    now = time.time() if now is None else now
    bounds = boundaries(now)
    for (prev, _), (nxt, b) in zip(bounds, bounds[1:]):
        if prev != nxt and abs(now - b) < half:
            w = (now - (b - half)) / BLEND_S
            return {prev: 1.0 - w, nxt: w}
    return {part(now): 1.0}
