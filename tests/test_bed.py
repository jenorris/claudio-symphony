import tests  # noqa: F401  (first: isolates CLAUDIO_HOME before any app import)
import time
import unittest
from unittest import mock

import numpy as np

import bed
import daypart

A = (9, (1, 4, 9))
E = (4, (4, 8, 11))
NAMES = [p for fam in bed.rooms_mod.DEFAULT_ROOMS["families"].values() for p in fam]


def at(hour, minute=0, yday=100):
    return time.struct_time((2026, 4, 10, hour, minute, 0, 4, yday, 0))


class AttentionTests(unittest.TestCase):
    def test_the_pad_is_the_floor_and_layers_enter_with_intensity(self):
        calm, busy = bed.levels(0.0), bed.levels(1.0)
        self.assertGreater(calm["pad"], 0.5)
        self.assertEqual((calm["bass"], calm["motion"], calm["sparkle"]), (0.0, 0.0, 0.0))
        for k in bed.LAYERS:
            self.assertGreaterEqual(busy[k], calm[k])
        order = [next(i for i in np.linspace(0, 1, 101) if bed.levels(i)[k] > 0.05)
                 for k in ("bass", "motion", "sparkle")]
        self.assertEqual(order, sorted(order))              # bass, then motion, then sparkle

    def test_a_waiting_session_makes_the_band_lean_back(self):
        busy, waiting = bed.levels(0.9), bed.levels(0.9, waiting=1)
        self.assertLess(waiting["motion"], busy["motion"] * 0.5)
        self.assertLess(waiting["pad"], busy["pad"])

    def test_trouble_rests_the_sparkle(self):
        self.assertEqual(bed.levels(1.0, tense=True)["sparkle"], 0.0)

    def test_a_long_quiet_ebbs_to_the_floor_but_never_silence(self):
        pads = [bed.levels(0.0, quiet_s=q)["pad"] for q in (0, 180, 480, 780, 3600)]
        self.assertEqual(pads, sorted(pads, reverse=True))
        self.assertAlmostEqual(pads[-1], 0.6 * bed.EBB_FLOOR)
        self.assertEqual(pads[0], pads[1])                  # the first 3 min do not ebb


class DayBlendTests(unittest.TestCase):
    def blend(self, h, m=0):
        with mock.patch.object(daypart, "_local", return_value=at(h, m)):
            return daypart.blend()

    def test_one_part_between_boundaries(self):
        self.assertEqual(self.blend(8), {"morning": 1.0})
        self.assertEqual(self.blend(3), {"night": 1.0})

    def test_boundaries_crossfade_over_half_an_hour(self):
        self.assertEqual(self.blend(5, 50), {"night": 1 - 5 / 30, "morning": 5 / 30})
        self.assertEqual(self.blend(6, 0), {"night": 0.5, "morning": 0.5})
        w = [self.blend(17, m).get("evening", 0.0) for m in range(45, 60)]
        w += [self.blend(18, m).get("evening", 1.0) for m in range(0, 15)]
        self.assertEqual(w, sorted(w))
        for h, m in ((10, 50), (14, 10), (22, 5)):
            self.assertAlmostEqual(sum(self.blend(h, m).values()), 1.0)

    def test_every_part_has_a_bed_tempo(self):
        for prof in daypart.PROFILES.values():
            self.assertTrue(55 <= prof["bed_bpm"] <= 100)


class HarmonyTests(unittest.TestCase):
    def test_chord_spec_follows_the_progression_and_the_key(self):
        cfg = {"progression": {"enabled": True, "steps": ["E"], "step_s": 8, "t0": 0}}
        self.assertEqual(bed.chord_spec(cfg, now=1000.0), E)
        cfg["root_offset"] = 2
        self.assertEqual(bed.chord_spec(cfg, now=1000.0), (6, (1, 6, 10)))

    def test_a_modal_section_plays_the_scale_tonic_triad(self):
        cfg = {"progression": {"enabled": False}, "scale_override": "A_dorian",
               "conductor": {"enabled": False}}
        self.assertEqual(bed.chord_spec(cfg, now=1000.0), (9, (0, 4, 9)))   # A minor

    def test_voicings_stay_in_their_registers_and_the_chord(self):
        for layer, lo, hi in (("pad", 48, 66), ("bass", 36, 54), ("motion", 57, 79), ("sparkle", 76, 93)):
            notes = bed.voicing(layer, E)
            self.assertTrue(all(lo <= m <= hi for m in notes), layer)
            self.assertTrue(all(m % 12 in E[1] for m in notes), layer)
        self.assertEqual(bed.voicing("pad", E)[0] % 12, 4)                   # root in the bass


class StemTests(unittest.TestCase):
    def test_stems_loop_seamlessly_at_the_bed_tempo(self):
        for fam in ("wood", "air"):
            for layer in bed.LAYERS:
                stem = bed.render_stem(fam, layer, A, 70)
                self.assertEqual(len(stem), bed.loop_frames(70))
                self.assertAlmostEqual(float(np.abs(stem).max()), bed.STEM_PEAK, places=3)
                inner = float(np.abs(np.diff(stem, axis=0)).max())
                wrap = float(np.abs(stem[0] - stem[-1]).max())
                self.assertLessEqual(wrap, inner, (fam, layer))

    def test_renders_are_deterministic_and_fast(self):
        t = time.time()
        a = bed.render_stem("keys", "motion", A, 70)
        self.assertLess(time.time() - t, 2.0)
        self.assertTrue(np.array_equal(a, bed.render_stem("keys", "motion", A, 70)))
        self.assertFalse(np.array_equal(a, bed.render_stem("keys", "motion", E, 70)))


class FakeProc:
    def __init__(self):
        self.data = bytearray()
        self.closed = False
        self.stdin = self

    def write(self, b):
        if self.closed:
            raise BrokenPipeError
        self.data += b

    def close(self):
        self.closed = True

    def terminate(self):
        self.closed = True


class MixerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"bed": {"enabled": True, "gain": 0.8}, "master_gain": 0.5,
                    "progression": {"enabled": True, "steps": ["A"], "step_s": 8, "t0": 0}}
        self.t = [time.mktime((2026, 4, 10, 15, 0, 0, 0, 0, -1))]   # afternoon, no blend
        self.procs = []
        self.sig = {"intensity": 0.8, "quiet_s": 0.0, "waiting": 0, "tense": False}

        def player():
            p = FakeProc(); self.procs.append(p); return p
        self.bed = bed.Bed(lambda: self.sig, load_config=lambda: self.cfg, clock=lambda: self.t[0],
                           player=player, names=NAMES)

    def settle(self, seconds=20.0):
        for _ in range(int(seconds / 0.37)):
            self.bed.control(0.37)
            self.bed.render_pending(block=False)
            for _ in range(bed.CONTROL_EVERY):              # as Bed.run does
                self.bed._write(self.bed.mix_block())
            self.t[0] += 0.37

    def test_plays_through_one_player_with_every_layer(self):
        self.settle()
        self.assertEqual(len(self.procs), 1)
        self.assertGreater(len(self.procs[0].data), 0)
        deck = next(iter(self.bed.decks.values()))
        self.assertIn(deck.family, ("strings", "keys"))                     # afternoon
        self.assertTrue(all(l.stem is not None and l.gain > 0.05 for l in deck.layers.values()))
        block = self.bed.mix_block()
        self.assertGreater(float(np.abs(block).max()), 0.01)
        self.assertLess(float(np.abs(block).max()), 1.0)

    def test_a_chord_change_crossfades(self):
        self.settle()
        self.cfg["progression"] = {"enabled": True, "steps": ["E"], "step_s": 8, "t0": 0}
        self.bed.control(0.37); self.bed.render_pending(block=False); self.bed.control(0.0)
        pad = next(iter(self.bed.decks.values())).layers["pad"]
        self.assertEqual(pad.key[2], E)
        self.assertIsNotNone(pad.prev)
        self.assertGreater(pad.xf, 0)

    def test_mute_fades_out_then_closes_the_player(self):
        self.settle()
        self.cfg["muted"] = True
        self.settle(5.0)
        self.assertLess(self.bed.master, 1e-3)
        self.assertFalse(self.bed.control(0.37))
        self.bed._close()
        self.assertTrue(self.procs[0].closed)

    def test_disabled_never_starts_a_player(self):
        self.cfg["bed"]["enabled"] = False
        for _ in range(10):
            self.assertFalse(self.bed.control(0.37))
        self.assertEqual(self.procs, [])
        self.assertEqual(self.bed.decks, {})

    def test_master_and_bed_gain_scale_the_output(self):
        self.settle()
        loud = float(np.abs(self.bed.mix_block()).max())
        self.cfg["bed"]["gain"] = 0.2
        self.settle(5.0)
        self.assertLess(float(np.abs(self.bed.mix_block()).max()), loud * 0.5)

    def test_a_dead_player_is_restarted(self):
        self.settle(3.0)
        self.procs[0].closed = True
        self.bed._write(self.bed.mix_block())
        self.assertIsNone(self.bed.proc)
        self.t[0] += 3.0
        self.bed._write(self.bed.mix_block())
        self.assertEqual(len(self.procs), 2)


class DeviceTests(MixerTests):
    def test_a_new_default_output_device_restarts_the_player(self):
        dev = [98]
        self.bed.device = lambda: dev[0]
        self.settle(2.0)
        self.assertEqual(len(self.procs), 1)
        self.settle(2.0)
        self.assertEqual(len(self.procs), 1)                  # same device: keep playing
        dev[0] = 61                                           # headphones plugged in
        self.settle(1.0)
        self.assertTrue(self.procs[0].closed)
        self.assertEqual(len(self.procs), 2)
        self.assertEqual(self.bed.proc_device, 61)

    def test_unknown_device_never_restarts(self):
        self.bed.device = lambda: None
        self.settle(3.0)
        self.assertEqual(len(self.procs), 1)

    def test_the_real_query_answers_on_macos(self):
        dev = bed.output_device()
        self.assertTrue(dev is None or isinstance(dev, int))


class SettingsTests(unittest.TestCase):
    def test_off_by_default_and_clamped(self):
        self.assertEqual(bed.settings({}), {"enabled": False, "gain": 0.5, "style": "ambient"})
        self.assertEqual(bed.settings({"bed": {"enabled": 1, "gain": 7, "style": "jazz"}}),
                         {"enabled": True, "gain": 1.0, "style": "ambient"})
        self.assertEqual(bed.settings({"bed": {"style": "auto"}})["style"], "auto")
        self.assertEqual(bed.settings({"bed": {"gain": "loud"}})["gain"], 0.5)


class LofiTests(unittest.TestCase):
    def test_auto_plays_lofi_evenings_and_nights(self):
        self.assertEqual({p: bed.style_for(p, "auto") for p in daypart.PROFILES},
                         {"morning": "village", "midday": "cafe", "afternoon": "ambient",
                          "evening": "lofi", "night": "lofi"})
        self.assertEqual(bed.style_for("night", "ambient"), "ambient")
        self.assertEqual(bed.style_for("morning", "lofi"), "lofi")
        self.assertEqual(bed.deck_bpm("night", "lofi"), 72)
        self.assertEqual(bed.deck_bpm("night", "ambient"), 60)

    def test_jazz_voicings(self):
        key = 9                                                     # A
        def intervals(chord):
            notes = bed.lofi_chord(chord, key)
            self.assertEqual(notes, sorted(notes))
            self.assertLessEqual(notes[-1] - notes[0], 12)
            return sorted((m - chord[0]) % 12 for m in notes)
        self.assertEqual(intervals((9, (1, 4, 9))), [2, 4, 7, 11])     # Amaj9 (no root)
        self.assertEqual(intervals((11, (2, 6, 11))), [2, 3, 7, 10])   # Bm9
        self.assertEqual(intervals((4, (4, 8, 11))), [2, 4, 7, 10])    # E9: the V is dominant

    def test_the_drums_stop_while_you_are_waited_on(self):
        self.assertGreater(bed.levels(0.6)["beat"], 0.5)
        self.assertEqual(bed.levels(0.6, waiting=1)["beat"], 0.0)
        self.assertEqual(bed.levels(0.0)["beat"], 0.0)
        self.assertGreater(bed.levels(0.0, quiet_s=3600)["dust"], 0.0)  # dust never stops

    def test_lofi_keeps_a_steady_beat_that_still_stops_for_you(self):
        floor = bed.BEAT_FLOOR["lofi"]
        self.assertAlmostEqual(bed.levels(0.0, beat_floor=floor)["beat"], floor)
        self.assertGreater(bed.levels(0.8, beat_floor=floor)["beat"], floor)      # swells with work
        self.assertAlmostEqual(bed.levels(0.0, quiet_s=3600, beat_floor=floor)["beat"], floor * 0.7)
        self.assertEqual(bed.levels(0.9, waiting=1, beat_floor=floor)["beat"], 0.0)
        self.assertNotIn("village", bed.BEAT_FLOOR)                              # the shaker follows the work

    def test_lofi_stems_loop_and_swing(self):
        for layer in bed.STYLE_LAYERS["lofi"]:
            chord = None if layer in bed.CHORDLESS else A
            stem = bed.render_stem("keys", layer, chord, 78, "lofi", 9)
            self.assertEqual(len(stem), bed.loop_frames(78))
            self.assertAlmostEqual(float(np.abs(stem).max()), bed.STEM_PEAK, places=3)
            if layer != "dust":                                     # noise is discontinuous anyway
                inner = float(np.abs(np.diff(stem, axis=0)).max())
                self.assertLessEqual(float(np.abs(stem[0] - stem[-1]).max()), inner, layer)
        six = bed.loop_frames(78) // bed.BEATS // 4
        self.assertEqual(bed._swung(2, six, 0.58), 2 * six)          # on-8ths stay put
        self.assertEqual(bed._swung(1, six, 0.58), six + int(0.16 * six))   # off-16ths lean late

    def test_the_lofi_tone_rolls_off_the_top(self):
        for layer in ("pad", "motion"):
            stem = bed.render_stem("keys", layer, A, 78, "lofi", 9)[:, 0].astype(np.float64)
            spec = np.abs(np.fft.rfft(stem)) ** 2
            f = np.fft.rfftfreq(len(stem), 1 / bed.SR)
            self.assertLess(spec[f > 7000].sum() / spec.sum(), 0.005, layer)

    def test_tape_saturation_warms_but_never_fuzzes(self):
        # A regression guard: the reverb's gain once drove the saturator at
        # 13-40x full scale, clipping the lofi chords into guitar-like fuzz.
        seen = []
        real = bed._tone

        def spy(stereo, cutoff, drive):
            x = stereo.copy()
            for c in range(x.shape[1]):
                x[:, c] = bed.synth.lowpass_fft(x[:, c], cutoff, 2)
            y = real(stereo, cutoff, drive)
            lin = x * (np.vdot(y, x) / np.vdot(x, x))
            seen.append(10 * np.log10(np.sum((y - lin) ** 2) / np.sum(lin ** 2)))
            return y

        with mock.patch.object(bed, "_tone", side_effect=spy):
            for layer in ("pad", "bass", "motion", "beat"):
                bed.render_stem("keys", layer, None if layer == "beat" else A, 72, "lofi", 9)
        self.assertEqual(len(seen), 4)
        for d in seen:
            self.assertLess(d, -20.0)                     # under 10% distortion energy

    def test_wobble_bends_pitch_by_a_few_cents(self):
        w = bed._wobble(0, bed.SR * 3)
        slope = np.abs(np.diff(w)).max()                           # frames per frame
        cents = 1200 * np.log2(1 + slope)
        self.assertTrue(3.0 < cents < 10.0, cents)
        stem = np.tile(np.arange(100, dtype=np.float32)[:, None], (1, 2))
        out = bed._read(stem, np.arange(10), np.full(10, 0.5))
        self.assertTrue(np.allclose(out[:, 0], np.arange(10) + 0.5))


class VillageTests(unittest.TestCase):
    def test_melody_phrase_echo_contrast_and_landing(self):
        for chord in (A, E, (11, (2, 6, 11))):
            mel = bed.village_melody(chord, 9, 3)
            pent = {(9 + i) % 12 for i in (0, 2, 4, 7, 9)}
            self.assertTrue(all(m % 12 in pent and 67 <= m <= 88 for _, m, _ in mel))
            strong = [m for i, m, _ in mel if i % 4 == 0 and i < 24]
            self.assertTrue(all(m % 12 in chord[1] for m in strong), chord)
            bar = lambda b: [i - b * 8 for i, _, _ in mel if b * 8 <= i < b * 8 + 8]
            self.assertEqual(bar(0), bar(1))                  # the echo keeps the rhythm
            self.assertEqual(mel[-1][1] % 12, chord[0])       # and the loop lands home
            self.assertTrue(all(length >= 1 for _, _, length in mel))

    def test_oom_pah_and_the_family_lead(self):
        self.assertEqual(bed.VILLAGE["lead"]["bells"], "glock")
        self.assertEqual(bed.VILLAGE["lead"]["air"], "flute")
        self.assertEqual(bed.deck_bpm("midday", "village"), 100)
        for layer in bed.STYLE_LAYERS["village"]:
            chord = None if layer in bed.CHORDLESS else A
            stem = bed.render_stem("bells", layer, chord, 96, "village", 9)
            self.assertEqual(len(stem), bed.loop_frames(96))
            inner = float(np.abs(np.diff(stem, axis=0)).max())
            self.assertLessEqual(float(np.abs(stem[0] - stem[-1]).max()), inner, layer)

    def test_the_shaker_stops_while_you_are_waited_on(self):
        self.assertIn("beat", bed.STYLE_LAYERS["village"])
        self.assertEqual(bed.levels(0.8, waiting=1)["beat"], 0.0)


class CafeTests(unittest.TestCase):
    def test_melody_moves_through_colour_tones_and_lands_on_the_9th_or_3rd(self):
        for chord in (A, E, (11, (2, 6, 11))):
            colour = {m % 12 for m in bed.lofi_chord(chord, 9)}
            for seed in range(6):
                mel = bed.cafe_melody(chord, 9, seed)
                self.assertEqual(len(mel), 8)                         # two phrases of four
                self.assertTrue(all(m % 12 in colour and 69 <= m <= 88 for _, m, _ in mel))
                self.assertTrue(all(length >= 1 for _, _, length in mel))
                self.assertIn(mel[-1][1] % 12, {(chord[0] + 2) % 12, bed.lofi_chord(chord, 9)[0] % 12})
                off = [i for i, _, _ in mel if i % 2]
                self.assertGreaterEqual(len(off), 2, "bossa melodies sit off the beat")
                end1 = mel[3][0] + mel[3][2]
                self.assertLess(end1, 16, "the first phrase breathes before the second")

    def test_guitar_and_rim_play_the_bossa_clave(self):
        bpm = 120
        n = bed.loop_frames(bpm)
        eighth = n // bed.BEATS // 2
        for layer in ("motion", "beat"):
            stem = bed.render_stem("keys", layer, None if layer in bed.CHORDLESS else A, bpm, "cafe", 9)
            frame = int(0.01 * bed.SR)                                # 10 ms energy frames
            x = stem.astype(np.float64).sum(axis=1)
            env = np.sqrt(np.mean(x[:len(x) // frame * frame].reshape(-1, frame) ** 2, axis=1))
            flux = np.maximum(0.0, np.diff(env, prepend=env[-1]))   # attacks, not ringing
            hits = [float(flux[max(0, i * eighth // frame - 1):i * eighth // frame + 6].sum())
                    for i in range(32)]
            clave = {r * 16 + c for r in range(2) for c in bed.CAFE["clave8"]}
            on = np.mean([hits[i] for i in clave])
            off = np.mean([hits[i] for i in range(32) if i not in clave and i % 2])
            self.assertGreater(on, off * 1.5, layer)

    def test_stems_loop_follow_the_key_and_keep_level(self):
        self.assertIn("cafe", bed.KEYED_STYLES)
        self.assertEqual(bed.deck_bpm("midday", "cafe"), 126)
        self.assertEqual(bed.CAFE["lead"]["air"], "flute")
        for layer in bed.STYLE_LAYERS["cafe"]:
            chord = None if layer in bed.CHORDLESS else A
            stem = bed.render_stem("air", layer, chord, 112, "cafe", 9)
            self.assertEqual(len(stem), bed.loop_frames(112))
            self.assertAlmostEqual(float(np.abs(stem).max()), bed.STEM_PEAK, places=3)
            x = stem.astype(np.float64)                             # the seam step vs its neighbours
            near = max(np.abs(np.diff(x[-9:], axis=0)).max(), np.abs(np.diff(x[:9], axis=0)).max())
            self.assertLessEqual(float(np.abs(x[0] - x[-1]).max()), max(near * 1.5, 0.02), layer)

    def test_brushes_keep_a_soft_floor_and_stop_for_you(self):
        floor = bed.BEAT_FLOOR["cafe"]
        self.assertLess(floor, bed.BEAT_FLOOR["lofi"])
        self.assertAlmostEqual(bed.levels(0.0, beat_floor=floor)["beat"], floor)
        self.assertEqual(bed.levels(0.9, waiting=1, beat_floor=floor)["beat"], 0.0)


class PulseTests(unittest.TestCase):
    def test_the_cell_and_its_twin_repeat_every_bar(self):
        n = bed.loop_frames(104)
        bar = 16 * (n // bed.BEATS // 4)
        for layer in ("motion", "phase"):
            stem = bed.render_stem("wood", layer, A, 104, "pulse", 9)
            self.assertLess(float(np.abs(stem[bar:2 * bar] - stem[2 * bar:3 * bar]).max()), 0.02, layer)
            inner = float(np.abs(np.diff(stem, axis=0)).max())
            self.assertLessEqual(float(np.abs(stem[0] - stem[-1]).max()), inner, layer)

    def test_the_rhythm_is_fixed_per_family_and_pitches_follow_the_chord(self):
        onsets, order = bed.pulse_cell("wood")
        self.assertEqual((onsets[0], len(onsets)), (0, bed.PULSE["onsets"]))
        self.assertEqual(bed.pulse_cell("wood"), (onsets, order))
        pa, pe = bed.pulse_pitches(A, 9), bed.pulse_pitches(E, 9)
        self.assertEqual(len(pa), 5)
        self.assertNotEqual(pa, pe)
        self.assertTrue(all(64 <= m <= 79 for m in pa + pe))

    def test_the_twin_drifts_a_16th_at_a_time_and_comes_home(self):
        hold, glide = bed.PULSE["hold_loops"], bed.PULSE["glide_loops"]
        cycle = hold + glide
        self.assertEqual(bed.phase_at(0), (0, 0.0))
        self.assertEqual(bed.phase_at(hold - 0.01), (0, 0.0))            # locked
        k, x = bed.phase_at(hold + glide / 2)
        self.assertEqual(k, 0); self.assertAlmostEqual(x, 0.5)           # mid-glide
        self.assertEqual(bed.phase_at(cycle), (1, 0.0))                  # next 16th
        self.assertEqual(bed.phase_at(cycle * bed.PULSE["cell16"]), (0, 0.0))   # full circle
        stem = np.tile(np.arange(64, dtype=np.float32)[:, None], (1, 2))
        out = bed._phase_read(stem, np.arange(4), 4, (2, 0.0))
        self.assertTrue(np.array_equal(out[:, 0], np.arange(8, 12)))     # integer: no pitch bend

    def test_focus_needs_a_long_busy_stretch_and_a_calm_spell_to_leave(self):
        st, t = {}, 0.0
        for _ in range(19):                                              # 19 busy minutes
            t += 60; st = bed.focus_step(st, 0.6, t)
        self.assertFalse(st["focus"])
        t += 60; st = bed.focus_step(st, 0.1, t)                         # a short lull ...
        t += 60; st = bed.focus_step(st, 0.6, t)                         # ... does not reset it
        t += 60; st = bed.focus_step(st, 0.6, t)
        self.assertTrue(st["focus"])
        t += 1; st = bed.focus_step(st, 0.1, t)                          # the calm starts here
        t += 290; st = bed.focus_step(st, 0.1, t)
        self.assertTrue(st["focus"])                                     # under 5 min calm: stays
        t += 20; st = bed.focus_step(st, 0.1, t)
        self.assertFalse(st["focus"])
        st2, t = {}, 0.0
        for _ in range(10):
            t += 60; st2 = bed.focus_step(st2, 0.6, t)
        t += 1; st2 = bed.focus_step(st2, 0.1, t)                        # a lull starts
        t += 200; st2 = bed.focus_step(st2, 0.1, t)                      # past the grace: resets
        self.assertIsNone(st2["busy_since"])

    def test_only_auto_uses_focus(self):
        self.assertEqual(bed.style_for("evening", "auto", focus=True), "pulse")
        self.assertEqual(bed.style_for("evening", "lofi", focus=True), "lofi")
        self.assertEqual(bed.deck_bpm("night", "pulse"), 92)


class StyleMixerTests(MixerTests):
    def test_auto_in_the_morning_plays_village(self):
        self.cfg["bed"]["style"] = "auto"
        self.t[0] = time.mktime((2026, 4, 10, 8, 30, 0, 0, 0, -1))
        self.settle()
        (deck,) = self.bed.decks.values()
        self.assertEqual((deck.style, deck.bpm), ("village", 96))
        self.assertIn(deck.family, ("bells", "air"))

    def test_auto_at_midday_plays_cafe(self):
        self.cfg["bed"]["style"] = "auto"
        self.t[0] = time.mktime((2026, 4, 10, 12, 30, 0, 0, 0, -1))
        self.settle()
        (deck,) = self.bed.decks.values()
        self.assertEqual((deck.style, deck.bpm), ("cafe", 126))
        self.assertEqual(set(deck.layers), set(bed.STYLE_LAYERS["cafe"]))
        self.assertTrue(all(l.stem is not None for l in deck.layers.values()))
        self.assertLess(float(np.abs(self.bed.mix_block()).max()), 1.0)

    def test_a_long_busy_stretch_crossfades_auto_into_pulse_and_back(self):
        self.cfg["bed"]["style"] = "auto"
        self.sig["intensity"] = 0.7
        self.settle(10.0)
        self.assertEqual({d.style for d in self.bed.decks.values()}, {"ambient"})
        self.t[0] += 1250
        self.settle(60.0)
        self.assertEqual({d.style for d in self.bed.decks.values()}, {"pulse"})
        (deck,) = self.bed.decks.values()
        self.assertGreater(deck.layers["phase"].gain, 0.1)
        self.sig["intensity"] = 0.05
        self.settle(400.0)
        self.assertEqual({d.style for d in self.bed.decks.values()}, {"ambient"})

    def test_auto_at_night_plays_lofi_with_drums(self):
        self.cfg["bed"]["style"] = "auto"
        self.t[0] = time.mktime((2026, 4, 10, 23, 0, 0, 0, 0, -1))
        self.settle()
        (deck,) = self.bed.decks.values()
        self.assertEqual((deck.style, deck.bpm), ("lofi", 72))
        self.assertGreater(deck.layers["beat"].gain, 0.1)
        self.sig.update(intensity=0.0, quiet_s=600.0)                          # you stop to listen
        self.settle(30.0)
        self.assertGreater(deck.layers["beat"].gain, 0.1)                       # the groove stays
        self.sig.update(waiting=1)
        self.settle(30.0)
        self.assertLess(deck.layers["beat"].gain, 0.01)                         # until it is your move

    def test_switching_style_crossfades_decks(self):
        self.settle()
        self.cfg["bed"]["style"] = "lofi"
        self.settle(2.0)
        styles = {d.style: d for d in self.bed.decks.values()}
        self.assertEqual(set(styles), {"ambient", "lofi"})
        self.assertLess(styles["ambient"].target, styles["ambient"].weight)
        self.settle(60.0)
        self.assertEqual({d.style for d in self.bed.decks.values()}, {"lofi"})


if __name__ == "__main__":
    unittest.main()
