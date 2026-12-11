#!/usr/bin/env python3
"""Claudio Symphony — the note grid (quantize).

Triggers can snap to a beat grid so independent sessions land together.
Settings live in config.json under "quant":
  {"enabled": bool, "bpm": float, "grid": float, "follow": bool}
`grid` is in beats (0.25 = 16th, 0.5 = 8th, 1.0 = quarter). With `follow`
on, the BPM and grid phase come from the live tempo (tempo.py); the
conductor may set `grid` through its overlay (room_state.effective).
"""
import time

import config_store
import paths

STATE = paths.STATE_DIR
CONFIG = paths.CONFIG_FILE

TEMPO_FILE = STATE / "tempo.json"


def quant_settings():
    """Global grid. With quant.follow on and a live tempo from recent activity
    (tempo.py), the BPM and grid phase come from the work itself; otherwise
    the fixed bpm on a wall-clock grid."""
    import room_state
    cfg = room_state.effective(config_store.load(CONFIG))
    q = cfg.get("quant") or {}
    out = {
        "enabled": bool(q.get("enabled", False)),
        "bpm": float(q.get("bpm", 120.0)),
        "grid": float(q.get("grid", 0.5)),
    }
    if q.get("follow"):
        import tempo
        live = tempo.read_live(TEMPO_FILE)
        if live:
            out["bpm"] = float(live["bpm"])
            out["anchor"] = live.get("anchor")
    return out


def set_quant(enabled=None, bpm=None, grid=None):
    def mutate(cfg):
        q = cfg.get("quant") or {}
        if enabled is not None: q["enabled"] = bool(enabled)
        if bpm is not None:     q["bpm"] = max(20.0, min(300.0, float(bpm)))
        if grid is not None:    q["grid"] = max(0.0625, min(4.0, float(grid)))
        cfg["quant"] = q
    cfg = config_store.update(mutate, CONFIG)
    q = cfg.get("quant") or {}
    return {"enabled": bool(q.get("enabled", False)), "bpm": float(q.get("bpm", 120.0)),
            "grid": float(q.get("grid", 0.5))}


def quant_delay():
    """Seconds until the next grid boundary using the global config quant
    settings, or 0 if quant is disabled. Aligns to wall-clock so independent
    triggers land on the same grid."""
    return quant_delay_for(quant_settings())


def quant_delay_for(q):
    """Same math as quant_delay() but with explicit settings — used for
    per-preset quant overrides where a preset.json carries its own
    {enabled, bpm, grid} block. Falls back gracefully on partial dicts."""
    if not q or not q.get("enabled"):
        return 0.0
    bpm = float(q.get("bpm", 120.0))
    grid = float(q.get("grid", 0.5))
    beat_s = 60.0 / bpm
    cell = beat_s * grid
    if cell <= 0:
        return 0.0
    now = time.time()
    anchor = q.get("anchor")     # live tempo: the grid runs through the last onset
    phase = (now - float(anchor)) % cell if anchor else now % cell
    delay = cell - phase
    return 0.0 if delay < 0.005 else delay
