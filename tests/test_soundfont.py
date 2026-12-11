import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import io
import os
import struct
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import bed
import soundfont

A = (9, (1, 4, 9))
REAL_BANK = Path.home() / "Library" / "Application Support" / "Roomtone" / "data" / "soundfonts" / "GeneralUser-GS.sf2"


def parse(smf):
    """(channel programs, [(tick, status, note, vel)]) from a type-0 file."""
    assert smf[:4] == b"MThd"
    trk = smf[22:]
    i, t, progs, evs = 0, 0, {}, []

    def vlq():
        nonlocal i
        n = 0
        while True:
            b = trk[i]; i += 1
            n = (n << 7) | (b & 0x7F)
            if not b & 0x80:
                return n
    while i < len(trk):
        t += vlq()
        st = trk[i]
        if st == 0xFF:
            ln = trk[i + 2]
            i += 3 + ln
        elif st & 0xF0 == 0xC0:
            progs[st & 0x0F] = trk[i + 1]
            i += 2
        else:
            evs.append((t, st, trk[i + 1], trk[i + 2]))
            i += 3
    return progs, evs


class MidiFileTests(unittest.TestCase):
    def test_three_passes_channels_and_drums(self):
        n = 44100 * 2
        notes = [(0, 60, 0.5, 0.5, "nylon"), (22050, 64, 0.5, 1.0, "vibes"), (44100, 0, 0.2, 0.6, "side_stick")]
        progs, evs = parse(soundfont.midi_file(notes, n))
        self.assertEqual(progs[0], soundfont.PROGRAMS["nylon"])
        self.assertEqual(progs[1], soundfont.PROGRAMS["vibes"])
        self.assertEqual(progs[9], 40)                                  # the brush kit
        ons = [e for e in evs if e[1] & 0xF0 == 0x90]
        self.assertEqual(len(ons), 9)                                   # three times round
        self.assertEqual(sorted({e[0] for e in ons if e[2] == 60}), [0, 1920, 3840])   # 2 s apart at 960 ticks/s
        self.assertIn((960, 0x99, 37), {(t, s, m) for t, s, m, _ in ons})              # drums on channel 10
        self.assertEqual(max(v for *_, v in ons), 120)                  # loudest note scaled to 120
        self.assertEqual(min(v for *_, v in ons), 75)                   # accents keep their ratio

    def test_every_pitched_channel_is_fine_tuned_to_synth_a4(self):
        smf = soundfont.midi_file([(0, 60, 0.5, 0.5, "nylon"), (0, 64, 0.5, 0.5, "vibes"),
                                   (0, 0, 0.2, 0.6, "side_stick")], 44100)
        _, evs = parse(smf)
        cc = {}
        for _, st, num, val in evs:
            if st & 0xF0 == 0xB0:
                cc.setdefault(st & 0x0F, []).append((num, val))
        value = 8192 + round(soundfont.TUNE_CENTS / 100 * 8192)
        for ch in (0, 1):
            self.assertEqual(cc[ch][:4], [(101, 0), (100, 1), (6, value >> 7), (38, value & 0x7F)])
        self.assertNotIn(9, cc)                                         # drums are untuned
        self.assertAlmostEqual(soundfont.TUNE_CENTS, 0.0, places=6)   # concert pitch

    def test_unknown_kinds_are_skipped_not_fatal(self):
        progs, evs = parse(soundfont.midi_file([(0, 60, 0.5, 1.0, "kazoo")], 44100))
        self.assertEqual(progs[0], 0)


class SettingsTests(unittest.TestCase):
    def test_on_by_default_but_only_when_installed(self):
        self.assertTrue(bed.settings({})["soundfont"])
        self.assertFalse(bed.settings({"bed": {"soundfont": False}})["soundfont"])
        with mock.patch.object(soundfont, "available", return_value=True):
            self.assertTrue(soundfont.enabled({}))
            self.assertFalse(soundfont.enabled({"bed": {"soundfont": False}}))
        with mock.patch.object(soundfont, "available", return_value=False):
            self.assertFalse(soundfont.enabled({}))

    def test_fetch_refuses_what_is_not_a_soundfont(self):
        class Reply(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch.object(soundfont, "BANK", Path(self.tmp()) / "bank.sf2"):
            with self.assertRaises(ValueError):
                soundfont.fetch(opener=lambda req, timeout: Reply(b"<html>not found</html>"))
            self.assertFalse(soundfont.BANK.exists())
            good = b"RIFF" + struct.pack("<I", 4) + b"sfbk" + b"\0" * 64
            with self.assertRaises(ValueError):                      # a SoundFont, but not the pinned one
                soundfont.fetch(opener=lambda req, timeout: Reply(good))
            self.assertFalse(soundfont.BANK.exists())
            import hashlib
            self.assertEqual(soundfont.fetch(opener=lambda req, timeout: Reply(good),
                                             sha256=hashlib.sha256(good).hexdigest()), soundfont.BANK)
            self.assertIn("97049183643d5fc5a9322a69c5b09efb667c6c3a", soundfont.BANK_URL)   # pinned, not `main`

    def tmp(self):
        import tempfile
        return tempfile.mkdtemp()


class RenderRoutingTests(unittest.TestCase):
    def test_notes_go_to_the_soundfont_and_the_room_stays(self):
        seen = {}

        def fake(notes, n):
            seen["notes"], seen["n"] = list(notes), n
            t = np.arange(n) / bed.SR
            return 0.3 * np.sin(2 * np.pi * 220 * t)
        with mock.patch.object(soundfont, "render", fake):
            stem = bed.render_stem("keys", "motion", A, 80, "ambient", 9, 0, True)
        self.assertEqual(seen["n"], bed.loop_frames(80))
        self.assertTrue(all(k == "ep" for *_, k in seen["notes"]))          # keys family: electric piano
        self.assertTrue(all(m % 12 in A[1] for _, m, *_ in seen["notes"]))
        self.assertAlmostEqual(float(np.abs(stem).max()), bed.STEM_PEAK, places=3)
        self.assertIsNone(bed._collect)

    def test_each_style_plays_its_own_kit(self):
        kits = {}
        for style, bpm in (("cafe", 120), ("lofi", 80), ("village", 96)):
            got = []
            with mock.patch.object(soundfont, "render", lambda notes, n: got.extend(notes) or np.zeros(n)):
                bed.render_stem("keys", "beat", None, bpm, style, 9, 0, True)
            kits[style] = {k for *_, k in got}
            self.assertEqual(len({soundfont.DRUMS[k][0] for k in kits[style]}), 1, style)   # one kit a layer
        self.assertEqual(kits["cafe"], {"brush_tap", "brush_swirl", "side_stick"})
        self.assertEqual(kits["lofi"], {"jazz_kick", "jazz_snare", "jazz_hat"})
        self.assertEqual(kits["village"], {"shaker", "woodblock"})
        got = []
        with mock.patch.object(soundfont, "render", lambda notes, n: got.extend(notes) or np.zeros(n)):
            bed.render_stem("keys", "dust", None, 80, "lofi", 9, 0, True)
        self.assertEqual(got, [])                                            # the vinyl stays built in

    def test_a_failed_render_falls_back_to_the_built_in_instruments(self):
        def boom(notes, n):
            raise OSError("fluidsynth missing")
        soundfont.last_error = None
        with mock.patch.object(soundfont, "render", boom):
            stem = bed.render_stem("keys", "bass", A, 80, "lofi", 9, 0, True)
        self.assertTrue(np.array_equal(stem, bed.render_stem("keys", "bass", A, 80, "lofi", 9, 0, False)))
        self.assertIn("fluidsynth missing", soundfont.last_error)
        self.assertIsNone(bed._collect)


@unittest.skipUnless(soundfont.binary() and REAL_BANK.exists(), "needs fluidsynth and the GeneralUser GS bank")
class FluidSynthTests(unittest.TestCase):
    def test_a_real_render_is_a_seamless_loop(self):
        n = int(2.5 * bed.SR)
        notes = [(int(i * 0.25 * bed.SR), 60 + (i % 5) * 2, 0.4, 0.8, "nylon") for i in range(10)]
        x = soundfont.render(notes, n, bank=REAL_BANK)
        self.assertEqual(len(x), n)
        self.assertGreater(float(np.abs(x).max()), 0.01)
        near = max(np.abs(np.diff(x[-9:])).max(), np.abs(np.diff(x[:9])).max())
        self.assertLessEqual(float(abs(x[0] - x[-1])), max(near * 1.5, 0.005))


if __name__ == "__main__":
    unittest.main()
