#!/usr/bin/env python3
"""Real instruments for the bed: notes rendered through FluidSynth and a
General MIDI SoundFont.

The bed decides every note itself (bed.py); this module only changes how a
note sounds. A layer's notes become a small MIDI file (internal, never
shown), FluidSynth renders it dry (no reverb or chorus: the bed adds its own
room) and the bed's tone, reverb and level stages run as before.

Seamless loops: the notes are written three times round; the middle pass is
the loop, so the first pass's tails ring into it and pickups lean into it
from the third. FluidSynth places events on 64-sample blocks, so each pass
lands a few dozen frames differently; the loop head is crossfaded (50 ms)
from the take that really follows the loop end.

Optional: needs the `fluidsynth` binary (Homebrew: brew install fluidsynth)
and the bank (`claudio bed soundfont fetch`: GeneralUser GS by S. Christian
Collins, free for any use). Without either, the bed plays its own additive
instruments. config.json {"bed": {"soundfont": false}} turns it off.
"""
from __future__ import annotations

import hashlib
import math
import os
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.request
import wave

import numpy as np

import paths
import synth

SR = 44100
# Pinned to the bank's last commit (2026-02-23) and checked against its SHA-256.
BANK_URL = ("https://github.com/mrbumpy409/GeneralUser-GS/raw/"
            "97049183643d5fc5a9322a69c5b09efb667c6c3a/GeneralUser-GS.sf2")
BANK_SHA256 = "9575028c7a1f589f5770fccc8cff2734566af40cd26ed836944e9a5152688cfe"
BANK = paths.DATA_DIR / "soundfonts" / "GeneralUser-GS.sf2"
PPQ = 480
TICKS_PER_S = 960.0                 # MIDI tempo fixed at 120 bpm: positions are seconds
XFADE_S = 0.05
GAIN = 0.5
# The whole app is tuned to A = 432 Hz (synth.A4); General MIDI banks are at
# 440. Every pitched channel gets a master fine-tune (RPN 1) of this many cents.
TUNE_CENTS = 1200.0 * math.log2(synth.A4 / 440.0)        # -31.8
TIMEOUT_S = 60.0

# The bed's instrument names -> General MIDI programs (0-based)
PROGRAMS = {
    "marimba": 12, "bell": 8, "harp": 46, "ep": 4, "flute": 73, "sine": 88,
    "toypiano": 8, "glock": 9, "pizz": 45, "vibes": 11, "nylon": 24,
    "upright": 32, "sine_bass": 32, "pad": 89, "strings": 49, "bowed_bass": 43,
}
# Percussion -> (kit program, key). One kit per layer: cafe the Brush kit,
# lofi the Jazz kit (soft, roomy, under the lofi tone), village Standard 1.
DRUMS = {"brush_tap": (40, 38), "brush_swirl": (40, 40), "side_stick": (40, 37),
         "jazz_kick": (32, 36), "jazz_snare": (32, 38), "jazz_hat": (32, 42),
         "shaker": (0, 82), "woodblock": (0, 76)}

_avail = [0.0, None]
last_error = None            # the last render that fell back to the additive instruments


def binary():
    return shutil.which("fluidsynth") or next(
        (p for p in ("/opt/homebrew/bin/fluidsynth", "/usr/local/bin/fluidsynth") if os.path.exists(p)), None)


def available():
    """True when fluidsynth and the bank are installed (re-checked every 30 s)."""
    now = time.monotonic()
    if _avail[1] is not None and now - _avail[0] < 30.0:
        return _avail[1]
    ok = bool(binary()) and BANK.exists() and BANK.stat().st_size > 1_000_000
    _avail[:] = [now, ok]
    return ok


def enabled(cfg):
    """The bed uses the SoundFont: installed, and not turned off in config."""
    b = cfg.get("bed") if isinstance(cfg, dict) and isinstance(cfg.get("bed"), dict) else {}
    return bool(b.get("soundfont", True)) and available()


def fetch(url=BANK_URL, opener=urllib.request.urlopen, sha256=BANK_SHA256):
    """Download the bank to BANK, checked to be a SoundFont and, unless
    `sha256` is None, to match the pinned checksum. Returns the path."""
    BANK.parent.mkdir(parents=True, exist_ok=True)
    tmp = BANK.with_suffix(".part")
    req = urllib.request.Request(url, headers={"User-Agent": "claudio-symphony"})
    with opener(req, timeout=120) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    with open(tmp, "rb") as f:
        head = f.read(12)
    if head[:4] != b"RIFF" or head[8:12] != b"sfbk":
        tmp.unlink(missing_ok=True)
        raise ValueError("the download is not a SoundFont")
    if sha256:
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != sha256:
            tmp.unlink(missing_ok=True)
            raise ValueError("the download does not match the pinned checksum")
    os.replace(tmp, BANK)
    _avail[1] = None
    return BANK


def _vlq(n):
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    return bytes(reversed(out))


def midi_file(notes, n):
    """notes: [(frame, midi, length_s, vel 0..1, kind)] in an n-frame loop ->
    a type-0 MIDI file with the loop three times round. Each kind gets its
    own channel; percussion kinds play on channel 10. Velocities are scaled
    so the loudest note is 120 and accents keep their ratios."""
    kinds = sorted({k for *_, k in notes if k not in DRUMS})
    chan = {k: (i if i < 9 else i + 1) for i, k in enumerate(kinds[:15])}
    vmax = max((v for _, _, _, v, _ in notes), default=1.0) or 1.0
    evs = []
    for rep in range(3):
        for frame, m, length_s, v, kind in notes:
            if kind in DRUMS:
                ch, m = 9, DRUMS[kind][1]
            elif kind in chan:
                ch = chan[kind]
            else:
                continue
            t0 = max(0, int(round((frame + rep * n) / SR * TICKS_PER_S)))
            t1 = max(t0 + 1, int(round((frame + rep * n + length_s * SR) / SR * TICKS_PER_S)))
            vel = max(1, min(127, int(round(30 + 90 * max(0.0, v) / vmax))))
            evs.append((t0, 1, bytes([0x90 | ch, int(m), vel])))
            evs.append((t1, 0, bytes([0x80 | ch, int(m), 0])))
    evs.sort(key=lambda e: (e[0], e[1]))
    trk = bytearray(_vlq(0) + b"\xFF\x51\x03" + (500000).to_bytes(3, "big"))     # 120 bpm
    tune = max(0, min(16383, int(round(8192 + TUNE_CENTS / 100.0 * 8192))))
    for k, ch in chan.items():
        trk += _vlq(0) + bytes([0xC0 | ch, PROGRAMS.get(k, 0)])
        for cc, val in ((101, 0), (100, 1), (6, tune >> 7), (38, tune & 0x7F), (101, 127), (100, 127)):
            trk += _vlq(0) + bytes([0xB0 | ch, cc, val])          # RPN 1: fine-tune to A = 432
    kits = {DRUMS[k][0] for *_, k in notes if k in DRUMS}
    if kits:
        trk += _vlq(0) + bytes([0xC9, min(kits)])
    last = 0
    for t, _, data in evs:
        trk += _vlq(t - last) + data
        last = t
    end = int(round((3 * n / SR + 4.0) * TICKS_PER_S))
    trk += _vlq(max(0, end - last)) + b"\xFF\x2F\x00"
    return b"MThd" + struct.pack(">IHHH", 6, 0, 1, PPQ) + b"MTrk" + struct.pack(">I", len(trk)) + bytes(trk)


def render(notes, n, bank=None, exe=None):
    """A seamless mono loop of n frames (float64, unnormalised) for `notes`."""
    out = np.zeros(n)
    if not notes:
        return out
    exe = exe or binary()
    bank = str(bank or BANK)
    with tempfile.TemporaryDirectory(prefix="claudio-sf-") as d:
        mid, wav = os.path.join(d, "loop.mid"), os.path.join(d, "loop.wav")
        with open(mid, "wb") as f:
            f.write(midi_file(notes, n))
        subprocess.run([exe, "-ni", "-q", "-R", "0", "-C", "0", "-g", str(GAIN), "-r", str(SR),
                        "-F", wav, "-T", "wav", "-O", "s16", bank, mid],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=TIMEOUT_S)
        with wave.open(wav) as w:
            ch = w.getnchannels()
            x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64) / 32768.0
    x = x.reshape(-1, ch).mean(axis=1)
    k = int(XFADE_S * SR)
    need = 2 * n + k
    if len(x) < need:
        x = np.pad(x, (0, need - len(x)))
    loop = x[n:2 * n].copy()
    w_ = np.linspace(0.0, 1.0, k)
    loop[:k] = x[2 * n:2 * n + k] * (1 - w_) + loop[:k] * w_
    return loop
