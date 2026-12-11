#!/usr/bin/env python3
"""
Claudio Symphony — preset-aware drone player.

Reads the active preset; if preset.drone is null, exits cleanly (no drone).
Otherwise loops the preset's drone WAV via the detected audio backend
(audio.py) until idle-timeout.
Single-instance via PID file.
"""
import os, sys, time, signal, json
from pathlib import Path

def _drone_semis(cfg):
    """Effective drone transpose; see room_state.drone_semis."""
    return room_state.drone_semis(cfg)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import audio  # noqa: E402  (cross-platform playback backend)
import config_store  # noqa: E402
import room_state  # noqa: E402
import paths  # noqa: E402
import preset_store  # noqa: E402
import stateio  # noqa: E402
PRESETS = paths.BUILTIN_PRESETS_DIR
STATE = paths.STATE_DIR
LOGS = paths.LOG_DIR
CONFIG = paths.CONFIG_FILE
PID_FILE = STATE / "drone.pid"
ACTIVE_PRESET_FILE = STATE / "drone-preset.txt"
HEARTBEAT_FILE = STATE / "heartbeat"
LOG_FILE = LOGS / "drone.log"
STOP_SENTINEL = STATE / "drone.stop"   # cooperative stop (Windows has no SIGTERM handler)
STATE.mkdir(exist_ok=True); LOGS.mkdir(exist_ok=True)

IDLE_TIMEOUT_S = 10 * 60   # exit after 10 min of no events

def log(msg):
    try:
        stateio.rotate(LOG_FILE)
        with LOG_FILE.open("a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass

def read_config():
    return config_store.load(CONFIG)

def active_preset_name():
    return config_store.active_preset(CONFIG)

def load_preset(name):
    return preset_store.load(name, None)

def existing_pid_alive():
    if not PID_FILE.exists(): return None
    try: pid = int(PID_FILE.read_text().strip())
    except Exception: return None
    return pid if audio.pid_alive(pid) else None

def write_pid():
    PID_FILE.write_text(str(os.getpid()))

def cleanup_pid():
    try:
        if PID_FILE.exists() and int(PID_FILE.read_text().strip()) == os.getpid():
            PID_FILE.unlink()
    except Exception:
        pass

def heartbeat_age():
    try:
        return time.time() - float(HEARTBEAT_FILE.read_text().strip())
    except Exception:
        return None

NUDGE_FALLBACK_PRESET = "cathedral"   # the built-in drone, for presets without one

def nudge_source():
    """Drone WAV for the idle nudge: the active preset's own drone if it has
    one, else the built-in cathedral drone (same A root as every preset)."""
    for name in (active_preset_name(), NUDGE_FALLBACK_PRESET):
        p = load_preset(name) or {}
        if p.get("drone"):
            path = preset_store.sample_asset(name, p["drone"])
            if path.exists():
                return path
            try:                  # samples are generated, not shipped: kick
                import event      # one background render for next time
                event.ensure_rendered(name)
            except Exception as e:
                log(f"nudge: render kick failed for {name}: {e}")
    return None

def swell_clip(src, seconds, out_dir=None):
    """Cut `seconds` of the drone and bake a raised-cosine envelope into it
    (silence -> full -> silence), so a fire-and-forget player gives a smooth
    swell with no live gain control. Cached by source, mtime and length."""
    import hashlib, wave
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
    cfg = read_config()
    if room_state.muted(cfg):
        return None
    src = nudge_source()
    if src is None:
        log("nudge: no drone sample; skipped")
        return None
    clip = swell_clip(src, seconds)
    import conductor
    semis = conductor.fold_offset(_drone_semis(cfg) + int(shift))
    preset = load_preset(active_preset_name()) or {}
    level = float(gain) * room_state.volume_scale(preset, cfg)
    audio.play(str(clip), level, shift_semitones=semis)
    log(f"nudge gain={gain} seconds={seconds} semis={semis:+d}")
    return clip

def should_exit():
    """Why the drone loop stops: idle too long, a stop sentinel, mute, or a
    preset switch (so `claudio start` can re-spawn for the new preset)."""
    age = heartbeat_age()
    if age is not None and age > IDLE_TIMEOUT_S:
        log(f"idle {age:.0f}s, exiting"); return True
    if STOP_SENTINEL.exists():
        log("stop sentinel; exiting"); return True
    if room_state.muted():
        log("muted; exiting"); return True
    try:
        if ACTIVE_PRESET_FILE.read_text().strip() != active_preset_name():
            log("preset changed; exiting"); return True
    except Exception:
        pass
    return False

def main():
    import paths as _paths
    _paths.startup()
    name = active_preset_name()
    preset = load_preset(name)
    if preset is None:
        log(f"preset {name} missing; exiting")
        sys.exit(1)

    drone_file = preset.get("drone")
    if not drone_file:
        log(f"preset {name} has no drone; exiting cleanly")
        print(f"preset '{name}' has no continuous drone; nothing to play.", file=sys.stderr)
        sys.exit(0)

    drone_path = preset_store.sample_asset(name, drone_file)
    if not drone_path.exists():
        log(f"drone file missing: {drone_path}")
        sys.exit(1)

    existing = existing_pid_alive()
    if existing and existing != os.getpid():
        log(f"already running pid={existing}, exiting")
        print(f"drone already running pid={existing}", file=sys.stderr)
        sys.exit(1)
    write_pid()
    ACTIVE_PRESET_FILE.write_text(name)

    if not HEARTBEAT_FILE.exists():
        HEARTBEAT_FILE.write_text(str(time.time()))

    try:
        if STOP_SENTINEL.exists(): STOP_SENTINEL.unlink()
    except Exception:
        pass

    def shutdown(*_):
        log("shutdown signal")
        cleanup_pid()
        sys.exit(0)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    if audio.get_backend().name == "null":
        log("no audio backend available; exiting (not spinning)")
        cleanup_pid()
        sys.exit(1)

    cfg = read_config()
    drone_gain = room_state.drone_gain(preset, cfg)
    log(f"drone start preset={name} pid={os.getpid()} gain={drone_gain} "
        f"backend={audio.get_backend().name}")

    try:
        cur, cur_off = None, None
        while True:
            if should_exit():
                break
            try:
                cfg = read_config()
                gain = room_state.drone_gain(preset, cfg)
                off = _drone_semis(cfg)
                rate = (2 ** (off / 12.0)) if off else None
                if cur is None or cur.poll() is not None:
                    # clip ended (or first pass) — start at the current pitch
                    cur = audio.drone_play_start(drone_path, gain, rate)
                    cur_off = off
                    if cur is None:
                        # winsound/null backend: no live retune possible —
                        # fall back to the original blocking loop-per-clip.
                        code = audio.drone_play_once(drone_path, gain, rate)
                        if code == 127:
                            log("backend unavailable; exiting"); break
                        continue
                elif off != cur_off:
                    # The root moved (mic-jam, `claudio root`, or a chord
                    # change with drone_chords on): retune NOW, not at the
                    # next loop. Overlap the new player briefly so the swap
                    # reads as the bed bending, not cutting.
                    log(f"retune {cur_off:+d} → {off:+d} semis")
                    nxt = audio.drone_play_start(drone_path, gain, rate)
                    if nxt is not None:
                        time.sleep(0.35)
                        try: cur.terminate()
                        except Exception: pass
                        cur, cur_off = nxt, off
                time.sleep(0.5)          # watcher cadence: ~½s root response
            except Exception as e:
                log(f"player error: {e}")
                time.sleep(2)
        if cur is not None:
            try: cur.terminate()
            except Exception: pass
    finally:
        cleanup_pid()
        try:
            if STOP_SENTINEL.exists(): STOP_SENTINEL.unlink()
        except Exception:
            pass
        log("drone stop")

if __name__ == "__main__":
    main()
