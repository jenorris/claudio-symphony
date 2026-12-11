#!/usr/bin/env python3
"""Notes played inside the receiver, on the bed's one player.

Before this, every note was its own `afplay` (or ffplay, ...) process: dozens
of overlapping processes, timed by a shell sleep trampoline, summed by the OS
with no shared limiter. Now the receiver's notes are voices in the bed's
mixer (bed.py): a sample, a gain, a varispeed rate (pitch and speed together,
exactly like `afplay -r`) and a start frame. They share the bed's player
process, its sample clock and its limiter.

Processes other than the receiver (a hook, a CLI audition) still spawn a
player per note through audio.py; so does everything when SoX is missing or
config.json {"audio": {"mixer": false}}.
"""
from __future__ import annotations

import collections
import threading
import time
import wave

import numpy as np

SR = 44100
MAX_VOICES = 64             # beyond this the oldest voice is dropped
CACHE_BYTES = 96 << 20      # decoded samples kept in memory (a room uses a few dozen)
KEEP_OPEN_S = 20.0          # keep the player open this long after the last note


def load(path):
    """A WAV as float32 stereo at SR, or None if this mixer cannot play it
    (another rate, or not 16/24-bit PCM)."""
    try:
        with wave.open(str(path)) as w:
            ch, sw, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            raw = w.readframes(n)
    except Exception:
        return None
    if sr != SR or ch not in (1, 2):
        return None
    if sw == 2:
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        x = ((b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)) << 8 >> 8).astype(np.float32) / 8388608.0
    else:
        return None
    x = x.reshape(-1, ch)
    if ch == 1:
        x = np.repeat(x, 2, axis=1)
    return np.ascontiguousarray(x)


class _Voice:
    __slots__ = ("data", "gain", "rate", "start", "cursor")

    def __init__(self, data, gain, rate, start):
        self.data, self.gain, self.rate, self.start = data, gain, rate, start
        self.cursor = 0.0


class Voices:
    """Thread-safe: add() from the receiver's threads, render() from the
    mixer thread."""

    def __init__(self, loader=load, clock=time.monotonic):
        self.loader = loader
        self.clock = clock
        self.lock = threading.Lock()
        self.voices = []
        self.cache = collections.OrderedDict()
        self.cache_bytes = 0
        self.last_add = -1e9
        self.wake = threading.Event()
        self.played = 0
        self.dropped = 0

    def sample(self, path):
        key = str(path)
        with self.lock:
            hit = self.cache.get(key)
            if hit is not None:
                self.cache.move_to_end(key)
                return hit
        data = self.loader(path)                 # outside the lock: disk and decode
        if data is None:
            return None
        with self.lock:
            self.cache[key] = data
            self.cache_bytes += data.nbytes
            while self.cache_bytes > CACHE_BYTES and len(self.cache) > 1:
                _, old = self.cache.popitem(last=False)
                self.cache_bytes -= old.nbytes
        return data

    def add(self, data, gain, rate, start):
        """Queue a voice that starts at absolute mixer frame `start`."""
        with self.lock:
            self.voices.append(_Voice(data, float(gain), float(rate or 1.0), int(start)))
            if len(self.voices) > MAX_VOICES:
                self.voices.pop(0)
                self.dropped += 1
            self.played += 1
            self.last_add = self.clock()
        self.wake.set()

    def active(self):
        """Voices are playing, or a note came recently (keep the player open)."""
        with self.lock:
            return bool(self.voices) or self.clock() - self.last_add < KEEP_OPEN_S

    def render(self, pos, frames):
        """The voices' sum for mixer frames [pos, pos + frames), stereo float32."""
        out = np.zeros((frames, 2), dtype=np.float32)
        with self.lock:
            voices = list(self.voices)
        done = []
        for v in voices:
            if v.start >= pos + frames:
                continue
            off = max(0, v.start - pos)
            count = frames - off
            n = len(v.data)
            if v.rate == 1.0:
                i0 = int(v.cursor)
                take = max(0, min(count, n - i0))
                if take:
                    out[off:off + take] += v.data[i0:i0 + take] * v.gain
                v.cursor += count
            else:
                f = v.cursor + v.rate * np.arange(count)
                keep = f < n - 1
                f = f[keep]
                if f.size:
                    i0 = f.astype(np.int64)
                    fr = (f - i0).astype(np.float32)[:, None]
                    seg = v.data[i0] * (1.0 - fr) + v.data[i0 + 1] * fr
                    out[off:off + f.size] += seg * v.gain
                v.cursor += v.rate * count
            if v.cursor >= n - 1:
                done.append(v)
        if done:
            with self.lock:
                self.voices = [v for v in self.voices if v not in done]
        return out
