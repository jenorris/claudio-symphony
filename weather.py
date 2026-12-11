#!/usr/bin/env python3
"""Weather for the bed: current conditions become a slow mood.

Off by default: config.json {"weather": {"enabled": true}} or
`claudio weather on`. When on (and the bed is on), the receiver asks
Open-Meteo (free, no key, no account) for the current conditions at the
daylight location, rounded to 0.1 degree (about 10 km), every 30 minutes.
The request carries no identifier beyond that rounded location. It is the
only network call Claudio makes.

The answer becomes a mood the bed eases toward over minutes:

  wet    0..1  rain, drizzle, showers (a rain texture; the drums soften)
  snow   0..1  snowfall (a sparse chime texture; the drums and motion soften)
  storm  0..1  thunder (the rain at full)
  temp  -1..1  cold .. warm; the bed's timbre: cold air sounds crisp and
               bright, warm air round and dark (a live tilt EQ)

Offline, stale (over three hours old) or off: the mood is neutral and the
bed plays as it would without weather.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request

import paths
import stateio

URL = "https://api.open-meteo.com/v1/forecast"
FIELDS = "temperature_2m,weather_code,cloud_cover,wind_speed_10m,precipitation"
POLL_S = 1800.0            # fetch every 30 minutes ...
RETRY_S = 600.0            # ... or 10 after a failure
STALE_S = 3 * 3600.0       # older than this: neutral
TIMEOUT_S = 10.0
CACHE_FILE = paths.STATE_DIR / "weather.json"
NEUTRAL = {"wet": 0.0, "snow": 0.0, "storm": 0.0, "temp": 0.0}
TEMP_MID_C, TEMP_SPAN_C = 8.0, 18.0    # -10 C reads fully cold, 26 C fully warm

# WMO weather codes (Open-Meteo `weather_code`) -> (wet, snow, storm)
CODES = {
    51: (0.35, 0, 0), 53: (0.5, 0, 0), 55: (0.65, 0, 0),           # drizzle
    56: (0.4, 0, 0), 57: (0.6, 0, 0),                              # freezing drizzle
    61: (0.5, 0, 0), 63: (0.75, 0, 0), 65: (1.0, 0, 0),            # rain
    66: (0.6, 0, 0), 67: (0.9, 0, 0),                              # freezing rain
    80: (0.5, 0, 0), 81: (0.75, 0, 0), 82: (1.0, 0, 0),            # rain showers
    71: (0, 0.4, 0), 73: (0, 0.7, 0), 75: (0, 1.0, 0), 77: (0, 0.3, 0),   # snow, grains
    85: (0, 0.6, 0), 86: (0, 1.0, 0),                              # snow showers
    95: (0.85, 0, 1.0), 96: (1.0, 0, 1.0), 99: (1.0, 0, 1.0),      # thunderstorm
}
WORDS = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog",
         48: "rime fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
         56: "freezing drizzle", 57: "freezing drizzle", 61: "light rain", 63: "rain",
         65: "heavy rain", 66: "freezing rain", 67: "freezing rain", 71: "light snow",
         73: "snow", 75: "heavy snow", 77: "snow grains", 80: "rain showers",
         81: "rain showers", 82: "heavy showers", 85: "snow showers", 86: "heavy snow showers",
         95: "thunderstorm", 96: "thunderstorm, hail", 99: "thunderstorm, hail"}


def settings(cfg=None):
    if cfg is None:
        import config_store
        cfg = config_store.load()
    w = cfg.get("weather") if isinstance(cfg.get("weather"), dict) else {}
    return {"enabled": bool(w.get("enabled", False))}


def location(cfg=None):
    """The daylight location (config, else the time zone's reference city)
    rounded to 0.1 degree, or None. Independent of the daylight mode: clock
    day parts still get weather."""
    import daypart
    if cfg is None:
        import config_store
        cfg = config_store.load()
    d = cfg.get("daylight") if isinstance(cfg.get("daylight"), dict) else {}
    try:
        lat, lon = float(d["lat"]), float(d["lon"])
    except (KeyError, TypeError, ValueError):
        loc = daypart.zone_location()
        if not loc:
            return None
        lat, lon = loc
    return round(lat, 1), round(lon, 1)


def describe(code):
    return WORDS.get(code, f"code {code}")


def mood(obs):
    """{"wet", "snow", "storm", "temp"} from an Open-Meteo `current` block."""
    if not isinstance(obs, dict):
        return dict(NEUTRAL)
    try:
        code = int(obs.get("weather_code"))
    except (TypeError, ValueError):
        code = None
    wet, snow, storm = CODES.get(code, (0.0, 0.0, 0.0))
    try:
        t = float(obs["temperature_2m"])
        temp = max(-1.0, min(1.0, (t - TEMP_MID_C) / TEMP_SPAN_C))
    except (KeyError, TypeError, ValueError):
        temp = 0.0
    return {"wet": float(wet), "snow": float(snow), "storm": float(storm), "temp": round(temp, 3)}


def fetch(lat, lon, opener=urllib.request.urlopen):
    """Current conditions (the `current` block) at (lat, lon)."""
    q = urllib.parse.urlencode({"latitude": f"{lat:.1f}", "longitude": f"{lon:.1f}",
                                "current": FIELDS, "timezone": "auto"})
    req = urllib.request.Request(f"{URL}?{q}", headers={"User-Agent": "claudio-symphony"})
    with opener(req, timeout=TIMEOUT_S) as r:
        data = json.loads(r.read().decode("utf-8"))
    cur = data.get("current")
    if not isinstance(cur, dict):
        raise ValueError("no current conditions in the reply")
    return cur


class Weather:
    """The bed's view of the weather. mood() never blocks: when the cache is
    due it starts one background fetch and answers from what it has."""

    def __init__(self, *, fetcher=fetch, clock=time.time, cache_file=None, background=True,
                 log=None):
        self.fetcher = fetcher
        self.clock = clock
        self.cache_file = cache_file or CACHE_FILE
        self.background = background
        self.log = log or (lambda msg: None)
        self.lock = threading.Lock()
        self.busy = False
        self.next_try = 0.0
        self.state = stateio.load_json(self.cache_file, {}) or {}

    def _due(self, now, loc):
        if self.busy or now < self.next_try:
            return False
        st = self.state
        return (st.get("loc") != list(loc) or now - float(st.get("fetched") or 0) >= POLL_S)

    def _refresh(self, loc):
        try:
            obs = self.fetcher(*loc)
            st = {"version": stateio.STATE_VERSION, "fetched": self.clock(), "loc": list(loc),
                  "obs": obs, "error": None}
            with self.lock:
                self.state = st
                self.next_try = self.clock() + POLL_S
            self.log(f"weather: {describe(obs.get('weather_code'))}, "
                     f"{obs.get('temperature_2m')} C")
        except Exception as e:
            with self.lock:
                self.state = dict(self.state, error=str(e)[:200], failed=self.clock())
                self.next_try = self.clock() + RETRY_S
            self.log(f"weather: fetch failed: {e}")
        finally:
            with self.lock:
                self.busy = False
                st = dict(self.state)
            try:
                stateio.save_json(self.cache_file, st)
            except Exception:
                pass

    def mood(self, cfg=None, now=None):
        now = self.clock() if now is None else now
        if not settings(cfg)["enabled"]:
            return dict(NEUTRAL)
        loc = location(cfg)
        if loc is None:
            return dict(NEUTRAL)
        with self.lock:
            due = self._due(now, loc)
            if due:
                self.busy = True
        if due:
            if self.background:
                threading.Thread(target=self._refresh, args=(loc,), name="claudio-weather",
                                 daemon=True).start()
            else:
                self._refresh(loc)
        with self.lock:
            st = self.state
        if st.get("loc") != list(loc) or now - float(st.get("fetched") or 0) > STALE_S:
            return dict(NEUTRAL)
        return mood(st.get("obs"))


def cached():
    return stateio.load_json(CACHE_FILE, {}) or {}
