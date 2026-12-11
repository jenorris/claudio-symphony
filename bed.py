#!/usr/bin/env python3
"""The bed: an always-playing backing track that follows the work.

Agent events are accents; the bed is the room they happen in. It is
generated, not sampled: for the live chord (the conductor's progression,
its dominant hold, the room key) each family renders four loopable layers,

  pad      sustained chord, always on, the floor of the room
  bass     the root on each bar, the fifth answering
  motion   an arpeggio in the family's instrument (marimba, harp, keys, ...)
  sparkle  sparse high chord tones with an echo

and one long-running mixer blends them into a single player process. The
**attention track** (room intensity, how long the room has been quiet,
whether a session waits on you, the conductor's tension) sets each layer's
level, with slow attack and release, so the music ebbs and swells with the
work. The **day** blends too: around each day-part boundary two families
play at once and crossfade over half an hour (daypart.blend), instead of
switching on the hour.

Stems loop seamlessly by construction: every partial and LFO is tuned to a
whole number of cycles per loop (the pitch error is under 0.05 Hz), note
tails wrap into the loop head, and the reverb is a circular convolution.
All layers of a deck share one sample clock, so a chord change crossfades
without losing the beat.

Off by default: config.json {"bed": {"enabled": true, "gain": 0.8}}, or
`claudio bed on`. Mute, master volume and the room key apply. Needs numpy
and SoX's `play` (Homebrew: `brew install sox`).
"""
from __future__ import annotations

import collections
import math
import queue
import shutil
import subprocess
import threading
import time
import zlib

import numpy as np

import config_store
import conductor
import daypart
import paths
import room_state
import rooms as rooms_mod
import stateio
import synth

SR = synth.SR
BEATS = 16                      # one loop = 4 bars of 4 beats
LAYERS = ("pad", "bass", "motion", "sparkle")
BLOCK = 2048                    # frames per mix block (46 ms)
CONTROL_EVERY = 8               # blocks between control ticks (~0.37 s)
CHORD_XF_S = {"pad": 2.5, "bass": 0.4, "motion": 0.25, "sparkle": 1.5}
LAYER_MIX = {"pad": 0.55, "bass": 0.5, "motion": 0.42, "sparkle": 0.3}
TAU_UP_S, TAU_DOWN_S = 3.0, 6.0     # layer level smoothing
TAU_DECK_S = 8.0                    # day-blend weight smoothing
TAU_MASTER_S = 0.4                  # master (mute, volume) smoothing
CACHE_STEMS = 20                # float16 stereo, ~2.4 MB each at 70 bpm
STEM_PEAK = 0.7                 # every stem is normalised to this peak
DEFAULTS = {"enabled": False, "gain": 0.8}
STATUS_FILE = paths.STATE_DIR / "bed.json"

# Family colour: pad brightness, reverb, and the motion instrument with its
# rhythm (8th-note steps per note: 1 = every 8th, 2 = quarters, 4 = halves).
FAMILY = {
    "wood":    {"bright": 0.35, "wet": 0.30, "pluck": "marimba", "every": 1, "decay": 3.0},
    "bells":   {"bright": 0.50, "wet": 0.40, "pluck": "bell",    "every": 2, "decay": 4.5},
    "strings": {"bright": 0.55, "wet": 0.35, "pluck": "harp",    "every": 1, "decay": 4.0},
    "keys":    {"bright": 0.40, "wet": 0.30, "pluck": "ep",      "every": 2, "decay": 3.5},
    "air":     {"bright": 0.30, "wet": 0.45, "pluck": "flute",   "every": 4, "decay": 5.0},
    "sparse":  {"bright": 0.25, "wet": 0.50, "pluck": "sine",    "every": 4, "decay": 5.5},
}
# (harmonic ratio, amplitude, decay seconds) per pluck partial
PLUCKS = {
    "marimba": ((1.0, 1.0, 0.45), (4.0, 0.22, 0.08), (10.0, 0.05, 0.02)),
    "bell":    ((1.0, 1.0, 1.6), (2.0, 0.45, 1.0), (3.0, 0.22, 0.6), (4.2, 0.18, 0.35)),
    "harp":    ((1.0, 1.0, 1.1), (2.0, 0.5, 0.7), (3.0, 0.28, 0.45), (4.0, 0.14, 0.3)),
    "ep":      ((1.0, 1.0, 1.3), (2.0, 0.28, 0.7), (7.0, 0.04, 0.12)),
    "flute":   ((1.0, 1.0, 0.9), (2.0, 0.18, 0.7), (3.0, 0.08, 0.5)),
    "sine":    ((1.0, 1.0, 1.8),),
}


def settings(cfg=None):
    out = dict(DEFAULTS)
    b = (cfg if isinstance(cfg, dict) else config_store.load()).get("bed")
    if isinstance(b, dict):
        if "enabled" in b:
            out["enabled"] = bool(b["enabled"])
        try:
            out["gain"] = max(0.0, min(1.0, float(b.get("gain", out["gain"]))))
        except (TypeError, ValueError):
            pass
    return out


# ---------------- the attention track (pure) ----------------

EBB_AFTER_S = 180.0     # quiet this long and the bed starts to ebb ...
EBB_OVER_S = 600.0      # ... over this long ...
EBB_FLOOR = 0.3         # ... down to this (it never goes silent)


def _smoothstep(e0, e1, x):
    t = max(0.0, min(1.0, (x - e0) / (e1 - e0)))
    return t * t * (3 - 2 * t)


def levels(intensity=0.0, quiet_s=0.0, waiting=0, tense=False):
    """Target level of each layer (before LAYER_MIX) from the attention
    signals. The pad is the floor; bass, motion and sparkle enter as the
    room works harder. While a session waits on you the motion and bass
    lean back so the page is heard; while things go wrong the sparkle
    rests. A long quiet ebbs everything toward EBB_FLOOR."""
    i = max(0.0, min(1.0, float(intensity)))
    q = max(0.0, float(quiet_s) - EBB_AFTER_S)
    ebb = max(EBB_FLOOR, 1.0 - (q / EBB_OVER_S) * (1.0 - EBB_FLOOR))
    wait = waiting > 0
    return {
        "pad": (0.6 + 0.4 * i) * ebb * (0.8 if wait else 1.0),
        "bass": _smoothstep(0.05, 0.3, i) * ebb * (0.7 if wait else 1.0),
        "motion": _smoothstep(0.25, 0.55, i) * (0.35 if wait else 1.0),
        "sparkle": 0.0 if tense else _smoothstep(0.5, 0.85, i),
    }


# ---------------- harmony (what the bed plays now) ----------------

def chord_spec(cfg=None, now=None):
    """(root pc, sorted pcs) of the live chord, in the room's key. With no
    chord (a modal section) the scale's tonic triad; with neither, A major."""
    pcs, roots, _ = room_state.chord(cfg, now)
    if pcs:
        root = roots[0]
    else:
        spcs, sroots, _ = room_state.scale(None, cfg)
        if spcs:
            root = sroots[0]
            third = (root + 4) % 12 if (root + 4) % 12 in spcs else (root + 3) % 12
            pcs = [root, third, (root + 7) % 12]
        else:
            root, pcs = 9, [9, 1, 4]
    off = conductor.fold_offset(room_state.root_offset(cfg))
    return (root + off) % 12, tuple(sorted((p + off) % 12 for p in pcs))


def _in_range(pc, lo, hi):
    return [m for m in range(lo, hi + 1) if m % 12 == pc]


def voicing(layer, chord):
    """MIDI notes a layer uses for `chord` = (root pc, pcs)."""
    root, pcs = chord
    if layer == "pad":
        base = _in_range(root, 48, 59)[0]
        upper = sorted(_in_range(pc, 55, 66)[0] for pc in pcs)
        return [base] + upper
    if layer == "bass":
        r = _in_range(root, 36, 47)[0]
        return [r, r + 7]
    if layer == "motion":
        return sorted(m for pc in pcs for m in _in_range(pc, 57, 79))
    return sorted(m for pc in pcs for m in _in_range(pc, 76, 93))


# ---------------- stems (pure numpy) ----------------

def loop_frames(bpm):
    return int(round(BEATS * 60.0 / float(bpm) * SR))


def _cyc(f, n):
    """`f` nudged to a whole number of cycles per n-frame loop."""
    return max(1, round(f * n / SR)) * SR / n


def _place(buf, start, sig):
    """Add `sig` into the loop `buf` at `start`, wrapping the tail."""
    n = len(buf)
    start %= n
    sig = sig[:n]
    first = min(len(sig), n - start)
    buf[start:start + first] += sig[:first]
    if first < len(sig):
        buf[:len(sig) - first] += sig[first:]


def _pluck(midi, kind, length_s):
    t = np.arange(int(length_s * SR)) / SR
    f = synth.freq(midi)
    out = np.zeros(t.size)
    for ratio, amp, dec in PLUCKS[kind]:
        if f * ratio < SR / 2.2:
            out += amp * np.sin(2 * np.pi * f * ratio * t) * np.exp(-t / dec)
    att = int(0.06 * SR) if kind == "flute" else int(0.004 * SR)
    out[:att] *= np.linspace(0.0, 1.0, att)
    if kind == "ep":
        out *= 1.0 + 0.18 * np.sin(2 * np.pi * 5.0 * t)
    return out


def _circular_reverb(mono, wet, decay_s):
    """Stereo reverb whose tail wraps into the loop head."""
    n = len(mono)
    irl, irr = synth.make_ir(decay_s=min(decay_s, n / SR * 0.8), predelay_ms=30, brightness=0.35)
    spec = np.fft.rfft(mono)
    wl = np.fft.irfft(spec * np.fft.rfft(irl[:n], n), n)
    wr = np.fft.irfft(spec * np.fft.rfft(irr[:n], n), n)
    return np.stack([mono * (1 - wet) + wl * wet * 0.7,
                     mono * (1 - wet) + wr * wet * 0.7], axis=1)


def render_stem(family, layer, chord, bpm):
    """One seamless stereo loop (float32, peak STEM_PEAK) of `layer` for `chord` in
    `family`'s colour at `bpm`."""
    fam = FAMILY.get(family, FAMILY["keys"])
    n = loop_frames(bpm)
    beat = n // BEATS
    eighth = beat // 2
    notes = voicing(layer, chord)
    seed = zlib.crc32(repr((family, layer, chord, bpm)).encode())
    rng = np.random.default_rng(seed)
    buf = np.zeros(n)
    t = np.arange(n) / SR
    if layer == "pad":
        swell = 1.0 + 0.15 * np.sin(2 * np.pi * _cyc(1.0 / (n / SR), n) * t)
        for m in notes:
            f = synth.freq(m)
            for det in (1.0, 1.003):
                for h in range(1, 7):
                    fh = f * det * h
                    if fh > 5000:
                        break
                    buf += (fam["bright"] ** (h - 1)) / h * np.sin(2 * np.pi * _cyc(fh, n) * t)
        buf *= swell / len(notes)
    elif layer == "bass":
        root, fifth = notes
        for bar in range(BEATS // 4):
            note = _pluck(root, "sine", 2.2)
            note[:int(1.2 * SR)] += 0.3 * _pluck(root + 12, "sine", 1.2)
            _place(buf, bar * 4 * beat, note * 0.9)
            if bar % 2 == 1:
                _place(buf, bar * 4 * beat + 2 * beat, _pluck(fifth, "sine", 1.6) * 0.5)
    elif layer == "motion":
        seq = notes + notes[-2:0:-1] if len(notes) > 2 else notes
        steps = BEATS * 2 // fam["every"]
        for i in range(steps):
            m = seq[i % len(seq)]
            vel = (1.0 if i % (8 // fam["every"] or 1) == 0 else 0.72) * rng.uniform(0.85, 1.0)
            _place(buf, i * eighth * fam["every"], _pluck(m, fam["pluck"], fam["decay"] * 0.6) * vel)
    else:
        sixteenth = beat // 4
        for pos in sorted(rng.choice(BEATS * 4, size=5, replace=False)):
            m = int(rng.choice(notes))
            note = _pluck(m, "bell", 2.5) * rng.uniform(0.6, 1.0)
            for tap in range(3):
                _place(buf, int(pos) * sixteenth + tap * int(0.375 * SR), note * (0.35 ** tap))
    stereo = _circular_reverb(buf, fam["wet"], fam["decay"])
    pan = {"pad": 0.0, "bass": 0.0, "motion": -0.25, "sparkle": 0.3}[layer]
    stereo[:, 0] *= math.cos((pan + 1) * math.pi / 4) * math.sqrt(2)
    stereo[:, 1] *= math.sin((pan + 1) * math.pi / 4) * math.sqrt(2)
    peak = float(np.max(np.abs(stereo))) or 1.0
    return (stereo * (STEM_PEAK / peak)).astype(np.float32)


# ---------------- the mixer ----------------

class _Layer:
    __slots__ = ("key", "stem", "prev", "xf", "xf_len", "gain")

    def __init__(self):
        self.key = None
        self.stem = None
        self.prev = None
        self.xf = 0
        self.xf_len = 1
        self.gain = 0.0


class _Deck:
    def __init__(self, part, family, bpm):
        self.part, self.family, self.bpm = part, family, bpm
        self.n = loop_frames(bpm)
        self.weight = 0.0
        self.target = 0.0
        self.layers = {name: _Layer() for name in LAYERS}


def _ramp(cur, target, dt, tau_up, tau_down):
    tau = tau_up if target > cur else tau_down
    return cur + (target - cur) * (1.0 - math.exp(-dt / max(1e-3, tau)))


def open_player():
    """One long-running SoX `play` reading 16-bit stereo PCM from stdin."""
    exe = shutil.which("play") or "/opt/homebrew/bin/play"
    return subprocess.Popen(
        [exe, "-q", "-t", "raw", "-r", str(SR), "-e", "signed-integer", "-b", "16",
         "-c", "2", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Bed:
    """Thread-safe enough for its job: one mixer thread owns the decks; one
    render thread fills the stem cache; signals() is read once per tick."""

    def __init__(self, signals=None, *, load_config=config_store.load,
                 player=open_player, clock=time.time, log=None, names=None):
        self.signals = signals or (lambda: {})
        self.load_config = load_config
        self.player = player
        self.clock = clock
        self.log = log or (lambda msg: None)
        self.names = names            # installed preset names (tests); else preset_store
        self.decks = {}               # part -> _Deck
        self.cache = collections.OrderedDict()   # (family, layer, chord, bpm) -> stem
        self.pending = set()
        self.lock = threading.Lock()
        self.jobs = queue.Queue()
        self.master = 0.0
        self.master_target = 0.0
        self.proc = None
        self.pos = 0
        self.chord = None
        self.levels = {k: 0.0 for k in LAYERS}
        self.stop_flag = False
        self.retry_at = 0.0

    # ----- stems -----

    def _want(self, key):
        with self.lock:
            stem = self.cache.get(key)
            if stem is not None:
                self.cache.move_to_end(key)
                return stem
            if key not in self.pending:
                self.pending.add(key)
                self.jobs.put(key)
        return None

    def render_pending(self, block=True):
        """Render queued stems (the render thread; tests call it directly)."""
        while True:
            try:
                key = self.jobs.get(block=block, timeout=0.5 if block else None)
            except queue.Empty:
                return
            try:
                stem = render_stem(*key)
            except Exception as e:
                self.log(f"bed: render {key}: {e}")
                stem = None
            with self.lock:
                self.pending.discard(key)
                if stem is not None:
                    self.cache[key] = stem.astype(np.float16)   # half the memory
                    while len(self.cache) > CACHE_STEMS:
                        self.cache.popitem(last=False)

    # ----- control (every few blocks) -----

    def _families(self):
        names = self.names
        if names is None:
            import preset_store
            names = preset_store.list_names()
        rooms = rooms_mod.load()
        return rooms_mod.order(rooms, names), rooms.get("dayparts")

    def control(self, dt):
        now = self.clock()
        cfg = self.load_config()
        s = settings(cfg)
        on = s["enabled"] and not room_state.muted(cfg)
        self.master_target = (s["gain"] * room_state.master(None, cfg)) if on else 0.0
        if not on and self.master < 1e-3:
            return False                                  # idle: no decks, no player
        fams, overrides = self._families()
        weights = daypart.blend(now)
        for part, w in weights.items():
            if part not in self.decks:
                fam = daypart.family_for_part(part, fams, now, overrides) or "keys"
                self.decks[part] = _Deck(part, fam, daypart.PROFILES[part]["bed_bpm"])
        for part, deck in list(self.decks.items()):
            deck.target = weights.get(part, 0.0)
            if deck.target == 0.0 and deck.weight < 1e-3:
                del self.decks[part]
        try:
            self.chord = chord_spec(cfg, now)
        except Exception as e:
            self.log(f"bed: chord: {e}")
        sig = self.signals() or {}
        self.levels = levels(sig.get("intensity", 0.0), sig.get("quiet_s", 0.0),
                             sig.get("waiting", 0), sig.get("tense", False))
        for deck in self.decks.values():
            deck.weight = _ramp(deck.weight, deck.target, dt, TAU_DECK_S, TAU_DECK_S)
            for name, lay in deck.layers.items():
                key = (deck.family, name, self.chord, deck.bpm)
                if key != lay.key:
                    stem = self._want(key)
                    if stem is not None:
                        lay.prev = lay.stem
                        lay.stem, lay.key = stem, key
                        lay.xf_len = max(1, int(CHORD_XF_S[name] * SR))
                        lay.xf = lay.xf_len if lay.prev is not None else 0
                target = self.levels[name] * LAYER_MIX[name]
                lay.gain = _ramp(lay.gain, target, dt, TAU_UP_S, TAU_DOWN_S)
        return True

    # ----- audio -----

    def mix_block(self, frames=BLOCK, dt=None):
        """Mix one block of stereo float32."""
        out = np.zeros((frames, 2), dtype=np.float32)
        dt = frames / SR if dt is None else dt
        m0 = self.master
        self.master = _ramp(self.master, self.master_target, dt, TAU_MASTER_S, TAU_MASTER_S)
        for deck in self.decks.values():
            idx = (self.pos + np.arange(frames)) % deck.n
            for lay in deck.layers.values():
                g = lay.gain * deck.weight
                if lay.stem is None or g < 1e-4:
                    lay.xf = 0
                    continue
                sig = lay.stem[idx % len(lay.stem)].astype(np.float32)
                if lay.xf > 0 and lay.prev is not None:
                    done = lay.xf_len - lay.xf
                    x = np.clip((done + np.arange(frames)) / lay.xf_len, 0.0, 1.0)[:, None]
                    sig = lay.prev[idx % len(lay.prev)].astype(np.float32) * (1.0 - x) + sig * x
                    lay.xf = max(0, lay.xf - frames)
                    if lay.xf == 0:
                        lay.prev = None
                out += sig * g
        out *= np.linspace(m0, self.master, frames, dtype=np.float32)[:, None]
        self.pos += frames
        return np.tanh(out * 1.1) / 1.1

    def _write(self, block):
        if self.proc is None:
            if self.clock() < self.retry_at:
                return
            try:
                self.proc = self.player()
                self.log("bed: player started")
            except Exception as e:
                self.log(f"bed: cannot start player: {e}")
                self.retry_at = self.clock() + 30.0
                return
        try:
            self.proc.stdin.write((block * 32767).astype(np.int16).tobytes())
        except (BrokenPipeError, OSError, ValueError):
            self.log("bed: player died; restarting")
            self._close()
            self.retry_at = self.clock() + 2.0

    def _close(self):
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.terminate()
            except Exception:
                pass
            self.proc = None

    def write_status(self):
        try:
            stateio.save_json(STATUS_FILE, {
                "updated": self.clock(), "playing": self.proc is not None,
                "master": round(self.master, 3), "chord": self.chord,
                "levels": {k: round(v, 3) for k, v in self.levels.items()},
                "decks": [{"part": d.part, "family": d.family, "bpm": d.bpm,
                           "weight": round(d.weight, 3),
                           "layers": {n: round(l.gain, 3) for n, l in d.layers.items()}}
                          for d in self.decks.values()]}, indent=None, newline=False)
        except Exception:
            pass

    def run(self):
        tick = 0
        while not self.stop_flag:
            if tick % CONTROL_EVERY == 0:
                active = self.control(BLOCK * CONTROL_EVERY / SR)
                self.write_status()
                if not active:
                    self._close()
                    self.decks.clear()
                    time.sleep(1.0)
                    continue
            tick += 1
            block = self.mix_block()
            if self.proc is None and self.clock() < self.retry_at:
                time.sleep(BLOCK / SR)      # no player: keep time, stay quiet
                continue
            self._write(block)              # blocks while the device drains: the clock

    def start(self):
        threading.Thread(target=self._render_loop, name="claudio-bed-render",
                         daemon=True).start()
        t = threading.Thread(target=self.run, name="claudio-bed", daemon=True)
        t.start()
        return t

    def _render_loop(self):
        while not self.stop_flag:
            self.render_pending(block=True)


def status():
    return stateio.load_json(STATUS_FILE, {}) or {}
