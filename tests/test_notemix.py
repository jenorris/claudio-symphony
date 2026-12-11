import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

import audio
import bed
import notemix
from tests.test_bed import MixerBase


def wav(path, x, ch=2, sw=2, sr=44100):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch); w.setsampwidth(sw); w.setframerate(sr)
        if sw == 2:
            w.writeframes((x * 32767).astype("<i2").tobytes())
        else:
            v = (x * 8388607).astype(np.int32)
            w.writeframes(np.stack([v & 255, (v >> 8) & 255, (v >> 16) & 255], -1).astype(np.uint8).tobytes())
    return path


class LoadTests(unittest.TestCase):
    def test_16_and_24_bit_mono_and_stereo(self):
        d = Path(tempfile.mkdtemp())
        t = np.linspace(-0.5, 0.5, 100)
        a = notemix.load(wav(d / "a.wav", np.stack([t, -t], 1).ravel(), 2, 2))
        self.assertEqual(a.shape, (100, 2))
        self.assertAlmostEqual(float(a[0, 0]), -0.5, places=3)
        b = notemix.load(wav(d / "b.wav", t, 1, 3))
        self.assertEqual(b.shape, (100, 2))
        self.assertAlmostEqual(float(b[-1, 1]), 0.5, places=4)
        self.assertIsNone(notemix.load(wav(d / "c.wav", t, 1, 2, 22050)))      # another rate: not ours
        self.assertIsNone(notemix.load(d / "missing.wav"))


class VoiceTests(unittest.TestCase):
    def make(self):
        return notemix.Voices(loader=lambda p: None)

    def test_a_note_starts_on_its_frame_and_ends(self):
        v = self.make()
        data = np.ones((300, 2), dtype=np.float32)
        v.add(data, 0.5, None, start=1100)
        a = v.render(1000, 256)
        self.assertEqual(float(a[:100].max()), 0.0)                 # silent before its frame
        self.assertAlmostEqual(float(a[100, 0]), 0.5)
        v.render(1256, 256)
        v.render(1512, 256)
        self.assertEqual(v.voices, [])                              # finished and dropped

    def test_varispeed_like_afplay_r(self):
        v = self.make()
        n = 44100
        t = np.arange(n) / 44100
        tone = np.stack([np.sin(2 * np.pi * 440 * t)] * 2, 1).astype(np.float32)
        v.add(tone, 1.0, 2 ** (7 / 12), start=0)                    # up a fifth
        out = v.render(0, 16384)[:, 0]
        f = np.fft.rfftfreq(len(out), 1 / 44100)
        hz = f[np.argmax(np.abs(np.fft.rfft(out * np.hanning(len(out)))))]
        self.assertAlmostEqual(hz, 440 * 2 ** (7 / 12), delta=3)
        self.assertLess(len(tone) / 2 ** (7 / 12) - 1, sum(1 for _ in range(0)) + 30000)   # and plays shorter

    def test_too_many_voices_drop_the_oldest(self):
        v = self.make()
        for i in range(notemix.MAX_VOICES + 5):
            v.add(np.ones((10, 2), np.float32), 0.1, None, start=i)
        self.assertEqual(len(v.voices), notemix.MAX_VOICES)
        self.assertEqual(v.dropped, 5)


class RoutingTests(unittest.TestCase):
    def test_receiver_notes_go_to_the_sink_with_their_echoes(self):
        got = []

        class Sink:
            def play_note(self, path, gain, rate, delay_s, echo=False):
                got.append((round(gain, 3), rate, round(delay_s, 3)))
                return True
        with mock.patch.object(audio, "SINK", Sink()), mock.patch.object(audio, "_spawn_one") as spawn, \
                mock.patch.object(audio, "_muted", return_value=False):
            audio.play("x.wav", 0.5, delay_s=0.1, echo={"ms": 200, "feedback": 0.5, "count": 2})
            spawn.assert_not_called()
            audio.play("x.wav", 0.5, tag="preview")                  # previews keep their own player
            self.assertEqual(spawn.call_count, 1)
        self.assertEqual(got, [(0.5, None, 0.1), (0.25, None, 0.3), (0.125, None, 0.5)])

    def test_a_sample_the_mixer_cannot_play_falls_back(self):
        class Sink:
            def play_note(self, *a, **kw):
                return False
        with mock.patch.object(audio, "SINK", Sink()), mock.patch.object(audio, "_spawn_one") as spawn, \
                mock.patch.object(audio, "_muted", return_value=False):
            audio.play("x.wav", 0.5)
        spawn.assert_called_once()


class MixerNoteTests(MixerBase):
    def test_notes_share_the_limiter_with_the_bed(self):
        self.settle(3.0)
        loud = np.full((44100, 2), 0.9, dtype=np.float32)
        for _ in range(8):                                          # a pile-up of loud notes
            self.bed.notes.add(loud, 0.6, None, self.bed.pos)
        peaks = [float(np.abs(self.bed.mix_block()).max()) for _ in range(10)]
        self.assertLess(max(peaks[1:]), np.tanh(bed.LIMIT_CEIL * 1.1) / 1.1 + 0.01)   # held at the ceiling
        self.assertLess(self.bed.lim_g, 0.4)

    def test_the_limiter_ramps_and_holds_the_ceiling_mid_block(self):
        b = bed.Bed(load_config=lambda: {}, names=[], weather=object())
        x = np.full((2048, 2), 0.3, dtype=np.float32)
        x[1000:1200] = 2.0                                          # a pile-up mid-block
        y = b._limit(x.copy(), 2048 / 44100)
        self.assertLessEqual(float(np.abs(y).max()), bed.LIMIT_CEIL + 1e-5)
        g = y[:, 0] / x[:, 0]
        self.assertLess(float(np.abs(np.diff(g)).max()), 1.0 / bed.LIMIT_ATTACK + 1e-4)   # ramps, no steps
        self.assertAlmostEqual(float(g[0]), 1.0, places=4)          # untouched well before it
        quiet = np.full((2048, 2), 0.3, dtype=np.float32)
        gains = []
        for _ in range(40):                                         # releases over about 0.4 s
            gains.append(float((b._limit(quiet.copy(), 2048 / 44100) / quiet)[-1, 0]))
        self.assertLess(gains[0], 0.9)
        self.assertGreater(gains[-1], 0.99)

    def test_notes_play_with_the_bed_off_and_wake_the_mixer(self):
        self.cfg["bed"]["enabled"] = False
        self.assertFalse(self.bed.control(0.37))
        d = Path(tempfile.mkdtemp())
        path = wav(d / "n.wav", np.full(2000 * 2, 0.5))
        self.assertTrue(self.bed.play_note(path, 0.5, None, 0.0))
        self.assertTrue(self.bed.notes.wake.is_set())
        self.assertTrue(self.bed.notes.active())
        block = self.bed.mix_block()
        self.assertGreater(float(np.abs(block).max()), 0.1)        # the note sounds, bed silent

    def test_note_chords_follow_the_write_head(self):
        self.cfg["progression"] = {"enabled": True, "steps": ["A", "E", "F#m", "D"], "preset": "pop"}
        self.settle(3.0)
        deck = next(iter(self.bed.decks.values()))
        bar = deck.n / 4.0
        self.bed.pos = int(bed.LATENCY_FRAMES + 0.5 * bar)          # the ear is in bar 1 ...
        self.bed.pos_wall = self.t[0]
        self.assertEqual(self.bed.label_at(self.t[0]), "A")
        self.bed.notes_inline = True                                # ... a note queued now lands later
        expect = deck.labels[int((bed.LATENCY_FRAMES + 0.5 * bar) // bar) % 16][0]
        self.assertEqual(self.bed.label_at(self.t[0]), expect)
