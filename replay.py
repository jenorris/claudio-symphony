#!/usr/bin/env python3
"""Claudio Symphony — session replay (the "mini-track" player).

Replays a captured session score (timeline.py) through any preset in real
time: each captured event re-resolves to that preset's voice and the melodic
picker re-rolls a fitting note, so you can audition the same session through
different presets, and bounce it to a WAV with an open recording window.

One performance at a time: the foreground process owns state/replay/active.json.
webui.py and `claudio replay` drive it.
"""
import sys, os, json, time, signal
from collections import deque
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import event as ev          # noqa: E402  sample selection + play() + recording capture
import timeline as tl       # noqa: E402  session timeline reader (replay source)
import stateio              # noqa: E402
import room_state           # noqa: E402  mute, volume, key, harmony
import paths                # noqa: E402

STATE = paths.STATE_DIR
PLAY_DIR = STATE / "replay"
ACTIVE = PLAY_DIR / "active.json"          # presence = a replay is running
PROGRESS = PLAY_DIR / "progress.json"      # frequently-updated playhead

# Fork-bomb guard: never spawn more than this many players inside a short window.
_BURST_WINDOW_S = 0.12
_BURST_MAX = 18


def _save(p, d):
    stateio.save_json(p, d, indent=None, newline=False)


def _load(p, default=None):
    return stateio.load_json(p, default)


def _run_loop(sched, fire_one, on_tick=None, _stop=None, loop=False, on_loop_start=None):
    """Real-time scheduler for session replay. `sched` is
    a list of (t_seconds, item); `fire_one(item)` plays it. Sleeps to each note's
    wall-clock target, drops notes over the burst cap (fork-bomb guard), and
    repeats while `loop`. `on_loop_start()` runs before each pass (replay uses it
    to reset its in-memory rate-limit)."""
    stop = _stop if _stop is not None else {"stop": False}
    recent = deque()       # onset times, for the burst guard
    total = len(sched)
    while not stop.get("stop"):
        if on_loop_start:
            on_loop_start()
        t0 = time.time()
        for idx, (t, item) in enumerate(sched):
            if stop.get("stop"):
                break
            target = t0 + t
            while True:
                dt = target - time.time()
                if dt <= 0 or stop.get("stop"):
                    break
                time.sleep(min(dt, 0.05))
            if stop.get("stop"):
                break
            now = time.time()
            while recent and now - recent[0] > _BURST_WINDOW_S:
                recent.popleft()
            if len(recent) >= _BURST_MAX:
                continue                      # drop a note rather than fork-bomb
            recent.append(now)
            fire_one(item)
            if on_tick:
                on_tick(idx + 1, total, now - t0)
        if not loop or stop.get("stop"):
            break


def status():
    meta = _load(ACTIVE)
    out = {"active": bool(meta)}
    if meta:
        out.update(meta)
        prog = _load(PROGRESS) or {}
        out["progress"] = prog
    return out


def stop_running():
    """Signal a running performer to halt (or clean up a dead one)."""
    meta = _load(ACTIVE)
    if not meta:
        return False
    pid = meta.get("pid")
    if pid:
        try:
            os.kill(int(pid), signal.SIGTERM)
            return True
        except ProcessLookupError:
            pass
        except Exception:
            pass
    try:
        ACTIVE.unlink()
    except Exception:
        pass
    return True


def _run_performance(meta_extra, duration, total, perform_fn):
    """Foreground lifecycle for a replay: claim active.json,
    install SIGTERM/SIGINT, run perform_fn(on_tick, _stop) with throttled
    progress writes (~12/s), then clean up. One performance at a time."""
    PLAY_DIR.mkdir(parents=True, exist_ok=True)
    _save(ACTIVE, {"pid": os.getpid(), "start": time.time(),
                   "duration": round(duration, 2), "total_notes": total, **meta_extra})
    _save(PROGRESS, {"idx": 0, "total": total, "elapsed": 0.0, "playing": True})
    stop = {"stop": False}
    def _sig(_s, _f): stop["stop"] = True
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    last_write = [0.0]
    def _tick(idx, n, elapsed):
        if elapsed - last_write[0] >= 0.08 or idx >= n:
            last_write[0] = elapsed
            _save(PROGRESS, {"idx": idx, "total": n, "elapsed": round(elapsed, 2), "playing": True})
    try:
        perform_fn(_tick, stop)
    finally:
        try: ACTIVE.unlink()
        except Exception: pass
        try: _save(PROGRESS, {"playing": False})
        except Exception: pass
    return True


def _replay_fire(preset_name, preset, mioi_last, e, tool, fail):
    """Re-resolve one captured event to a voice in `preset` and play it. Uses an
    in-memory MIOI (so replay is deterministic and never touches live rate-limit
    state), the normal melodic picker (re-rolls pitch to fit the preset), and the
    same bloom markers live events use (evt-/last-, never cnt-). Plays in
    the live room: volume, root offset and harmony are read per note."""
    payload = {"hook_event_name": e, "tool_name": tool or ""}
    if fail:
        payload["tool_error"] = True
    voice = ev.resolve_voice(preset, e, payload)
    if not voice:
        return
    cfg = preset.get("voices", {}).get(voice)
    if not cfg:
        return
    now = time.time()
    if now - mioi_last.get(voice, 0.0) < float(cfg.get("mioi", 0.5)):
        return                      # in-memory rate-limit, shaped by THIS preset
    mioi_last[voice] = now
    iw = ev._normalize_weights(preset.get("interval_weights"))
    pr = preset.get("phrase_roots")
    scale = preset.get("scale_pitches") if cfg.get("tonal_anchor_midi") is not None else None
    room = room_state.resolve(preset)
    sample, shift = ev.melodic_pick(
        preset_name, voice, cfg.get("dir", voice),
        interval_weights=iw, phrase_roots=pr, scale_pitches=scale,
        tonal_anchor=cfg.get("tonal_anchor_midi"), tonal_range=cfg.get("tonal_range", 12),
        scale_override_pcs=room.pcs, scale_override_roots=room.roots)
    if sample is None:
        return
    shift += room.root_offset
    gain = float(cfg.get("gain", 0.5)) * room.master
    echo = cfg.get("delay") if isinstance(cfg.get("delay"), dict) else None
    ev.play(sample, gain, shift_semitones=shift,
            rate_jitter=bool(cfg.get("rate_jitter", False)), echo=echo)
    try:
        sd = ev.preset_state_dir(preset_name)
        (sd / f"last-{voice}.txt").write_text(str(now))
        (sd / f"evt-{e}.txt").write_text(str(now))
    except Exception:
        pass


def perform_score(events, preset_name, preset, tempo=1.0, loop=False,
                  max_gap=2.5, on_tick=None, _stop=None):
    """Replay a list of captured events in real time through `preset`."""
    raw = tl.replay_schedule(events, tempo=tempo, max_gap=max_gap)
    if not raw:
        return False
    mioi_last = {}
    sched = [(t, (e, tool, fail)) for (t, e, tool, fail) in raw]

    def fire(item):
        e, tool, fail = item
        _replay_fire(preset_name, preset, mioi_last, e, tool, fail)

    # reset the in-memory rate-limit at each loop restart (matches prior behavior)
    _run_loop(sched, fire, on_tick=on_tick, _stop=_stop, loop=loop,
              on_loop_start=mioi_last.clear)
    return True


def run_score(session_id, preset_name=None, tempo=1.0, loop=False, max_gap=2.5):
    """Foreground entry to replay a captured session. Claims active.json (one replay
    at a time), honors SIGTERM/SIGINT."""
    preset_name = preset_name or ev.active_preset_name()
    score = tl.read_session(session_id)
    if not score and Path(session_id).exists():       # also accept a .score.json path
        score = tl.load_score_file(session_id)
    if not score or not score.get("events"):
        print(f"no timeline for session '{session_id}'")
        return False
    preset = ev.load_preset(preset_name)
    if not preset:
        print(f"no preset '{preset_name}'")
        return False
    events = score["events"]
    duration = tl.replay_duration(events, tempo, max_gap)
    meta = {"kind": "replay", "session": session_id, "preset": preset_name,
            "tempo": float(tempo or 1.0), "loop": bool(loop)}
    return _run_performance(meta, duration, len(events),
        lambda on_tick, _stop: perform_score(events, preset_name, preset, tempo=tempo,
                                             loop=loop, max_gap=max_gap, on_tick=on_tick, _stop=_stop))


# ---------- CLI ----------

def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print("usage: replay.py <session_id> [--preset N] [--tempo X] [--loop] [--max-gap S]\n"
              "       replay.py stop | status")
        return 0
    cmd = argv[0]
    if cmd == "stop":
        stop_running(); return 0
    if cmd == "status":
        print(json.dumps(status(), indent=2)); return 0
    sid = cmd
    preset = None; tempo = 1.0; loop = False; max_gap = 2.5
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--preset" and i + 1 < len(argv): preset = argv[i + 1]; i += 2
        elif a == "--tempo" and i + 1 < len(argv): tempo = float(argv[i + 1]); i += 2
        elif a == "--max-gap" and i + 1 < len(argv): max_gap = float(argv[i + 1]); i += 2
        elif a == "--loop": loop = True; i += 1
        else: i += 1
    run_score(sid, preset, tempo=tempo, loop=loop, max_gap=max_gap)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
