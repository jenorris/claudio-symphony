#!/usr/bin/env python3
"""The idle nudge: one swell of a drone sample, from silence and back.

When every session has gone quiet (see working.py), the receiver plays a short
swell of the active preset's drone WAV (or the built-in cathedral drone for a
preset without one) in the room's current key: a nudge to get back to work.
"""
import time
from pathlib import Path

import audio
import config_store
import paths
import preset_store
import room_state
import stateio

LOG_FILE = paths.LOG_DIR / "nudge.log"
FALLBACK_PRESET = "cathedral"   # the built-in drone, for presets without one


def log(msg):
    try:
        paths.LOG_DIR.mkdir(parents=True, exist_ok=True)
        stateio.rotate(LOG_FILE)
        with LOG_FILE.open("a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def active_preset_name():
    return config_store.active_preset(paths.CONFIG_FILE)


def load_preset(name):
    return preset_store.load(name, None)


def nudge_source():
    """Drone WAV for the idle nudge: the active preset's own drone if it has
    one, else the built-in cathedral drone (same A root as every preset)."""
    for name in (active_preset_name(), FALLBACK_PRESET):
        p = load_preset(name) or {}
        if p.get("drone"):
            path = preset_store.sample_asset(name, p["drone"])
            if path.exists():
                return path
            try:                  # samples are generated, not shipped: kick
                import event      # one background render for next time
                event.ensure_rendered(name)
            except Exception as e:
                log(f"render kick failed for {name}: {e}")
    return None


def swell_clip(src, seconds, out_dir=None):
    """Cut `seconds` of the drone and bake a raised-cosine envelope into it
    (silence -> full -> silence), so a fire-and-forget player gives a smooth
    swell with no live gain control. Cached by source, mtime and length."""
    import hashlib
    import wave
    import numpy as np
    seconds = max(2.0, min(60.0, float(seconds)))
    src = Path(src)
    key = hashlib.sha1(f"{src}:{src.stat().st_mtime_ns}:{seconds:.2f}".encode()).hexdigest()[:16]
    out_dir = Path(out_dir) if out_dir else paths.CACHE_DIR / "nudge"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"swell-{key}.wav"
    if out.exists():
        return out
    with wave.open(str(src), "rb") as w:
        nch, sw, sr = w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(min(w.getnframes(), int(seconds * sr)))
    if sw != 2:
        raise ValueError("swell needs 16-bit PCM")
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32).reshape(-1, nch)
    n = data.shape[0]
    env = np.sin(np.pi * np.arange(n) / max(1, n - 1)) ** 2
    buf = np.clip(data * env[:, None], -32768, 32767).astype(np.int16)
    tmp = out.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as wo:
        wo.setnchannels(nch); wo.setsampwidth(2); wo.setframerate(sr)
        wo.writeframes(buf.tobytes())
    tmp.replace(out)
    return out


def play_nudge(gain=0.1, seconds=12.0, shift=0):
    """One drone swell up to `gain` and back, in the room's current key
    plus `shift` semitones.
    Non-blocking; returns the clip path, or None with nothing to play."""
    cfg = config_store.load(paths.CONFIG_FILE)
    if room_state.muted(cfg):
        return None
    src = nudge_source()
    if src is None:
        log("no drone sample; skipped")
        return None
    clip = swell_clip(src, seconds)
    import conductor
    semis = conductor.fold_offset(room_state.drone_semis(cfg) + int(shift))
    preset = load_preset(active_preset_name()) or {}
    level = float(gain) * room_state.volume_scale(preset, cfg)
    audio.play(str(clip), level, shift_semitones=semis)
    log(f"gain={gain} seconds={seconds} semis={semis:+d}")
    return clip
