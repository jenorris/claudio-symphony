import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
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


class SongTests(unittest.TestCase):
    def test_aaba_one_chord_per_bar_two_for_eight(self):
        labels = bed.song_labels(("A", "E", "F#m", "D"), ("D", "E", "C#m", "F#m"))
        self.assertEqual(len(labels), 16)
        self.assertEqual(labels[0:4], labels[4:8])
        self.assertEqual(labels[0:4], labels[12:16])
        self.assertEqual([b[0] for b in labels[8:12]], ["D", "E", "C#m", "F#m"])
        canon = bed.song_labels(tuple(bed.music.PROGRESSIONS["canon"]), bed.BRIDGES["canon"])
        self.assertEqual(canon[0], ("A", "E"))
        self.assertEqual(bed.song_labels(("A", "E"), ("D",))[0:4], (("A",), ("A",), ("E",), ("E",)))

    def test_the_plan_follows_style_part_day_and_your_hold(self):
        self.assertEqual(bed.song_plan("night", "lofi", {}, 0)[2], "lofi")
        days = {bed.song_plan("morning", "village", {}, d * 86400.0)[2] for d in range(10)}
        self.assertGreater(len(days), 1)                                    # varies by day
        held = {"progression": {"enabled": True, "steps": ["Am", "G", "F", "E"], "preset": "andalusian"}}
        a, b, name = bed.song_plan("night", "lofi", held, 0)
        self.assertEqual((a, b, name), (("Am", "G", "F", "E"), bed.BRIDGES["andalusian"], "andalusian"))

    def test_the_song_follows_the_key_and_the_dominant_hold(self):
        labels, song = bed.song_for("night", "lofi", {"root_offset": 2, "conductor": {"enabled": False}}, 0)
        self.assertEqual(len(song), 16)
        self.assertEqual(song[0][0][0], (bed.music.CHORDS[labels[0][0]][1] + 2) % 12)
        with mock.patch.object(bed.room_state, "_dominant_hold", return_value="E"):
            labels, song = bed.song_for("night", "lofi", {}, 0)
        self.assertEqual(labels, (("E",),) * 4)

    def test_one_melody_per_part_all_day(self):
        lab = bed.song_labels(("A", "E", "F#m", "D"), ("D", "E", "C#m", "F#m"))
        day = time.mktime((2026, 12, 11, 9, 0, 0, 0, 0, -1))
        self.assertEqual(bed.melody_seed("morning", "village", "air", lab, day),
                         bed.melody_seed("morning", "village", "air", lab, day + 3 * 3600))
        self.assertNotEqual(bed.melody_seed("morning", "village", "air", lab, day),
                            bed.melody_seed("morning", "village", "air", lab, day + 86400))

    def test_song_stems_change_chord_on_the_bar(self):
        song = bed.song_chords(bed.song_labels(("A", "E", "F#m", "D"), ("D", "E", "C#m", "F#m")))
        stem = bed.render_stem("keys", "bass", song, 80)
        bar = bed.loop_frames(80) // 4
        self.assertEqual(len(stem), 4 * bed.loop_frames(80))
        x = stem[:, 0].astype(np.float64)
        f = np.fft.rfftfreq(bar // 2, 1 / bed.SR)
        def low_pc(b):                                  # strongest pitch in the bar's first half
            spec = np.abs(np.fft.rfft(x[b * bar:b * bar + bar // 2]))
            band = (f > 60) & (f < 130)
            hz = f[band][np.argmax(spec[band])]
            return int(round(12 * np.log2(hz / 440.0))) % 12
        self.assertEqual([low_pc(b) for b in range(4)], [0, 7, 9, 5])   # A E F# D, relative to A

    def test_seams_hold_for_whole_songs(self):
        song = bed.song_chords(bed.song_labels(("Bm", "E", "A", "F#m"), ("D", "C#m", "Bm", "E")))
        for style, layers in (("ambient", ("pad", "motion")), ("lofi", ("pad", "motion")), ("cafe", ("pad", "sparkle")),
                              ("village", ("motion",))):
            for layer in layers:
                x = bed.render_stem("keys", layer, song, 84, style, 9, 5).astype(np.float64)
                near = max(np.abs(np.diff(x[-9:], axis=0)).max(), np.abs(np.diff(x[:9], axis=0)).max())
                self.assertLessEqual(float(np.abs(x[0] - x[-1]).max()), max(near * 1.5, 0.02), (style, layer))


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


_RENDERED = {}
_render = bed.render_stem


def _memo_render(*key):
    """Stems are pure functions of their key: render each once per test run."""
    if key not in _RENDERED:
        _RENDERED[key] = _render(*key)
    return _RENDERED[key].copy()


class MixerBase(unittest.TestCase):
    """A mixer on a fake player and clock. No tests of its own, so the
    classes built on it do not re-run each other's."""

    def setUp(self):
        patcher = mock.patch.object(bed, "render_stem", _memo_render)
        patcher.start()
        self.addCleanup(patcher.stop)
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


class MixerTests(MixerBase):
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
        self.assertEqual(bed.chord_at(pad.key[2], 0), E)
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


class SongClockTests(MixerBase):
    def test_the_notes_follow_the_beds_bar_line(self):
        self.cfg["progression"] = {"enabled": True, "steps": ["A", "E", "F#m", "D"], "preset": "pop"}
        self.settle(4.0)
        deck = next(iter(self.bed.decks.values()))
        self.assertEqual(len(deck.labels), 16)
        bar = deck.n / 4.0
        now = self.t[0]
        seen = []
        for k in range(5):                                  # the middle of bars 0..4 at the ear
            self.bed.pos = int(bed.LATENCY_FRAMES + (k + 0.5) * bar)
            self.bed.pos_wall = now
            seen.append(self.bed.label_at(now))
        self.assertEqual(seen, ["A", "E", "F#m", "D", "A"])
        old = bed.current
        bed.current = self.bed
        try:
            self.assertEqual(bed.room_state.chord(self.cfg, now)[2], "A")
        finally:
            bed.current = old

    def test_silent_bed_leaves_the_chords_to_the_conductor(self):
        self.settle(2.0)
        self.bed.proc = None
        self.assertIsNone(self.bed.label_at())


class LiveTests(MixerBase):
    def test_song_snapshot_matches_what_the_listener_hears(self):
        self.cfg["bed"]["style"] = "village"
        self.cfg["progression"] = {"enabled": True, "steps": ["A", "E", "F#m", "D"], "step_s": 8, "t0": 0,
                                   "preset": "pop"}
        self.settle(3.0)
        snap = self.bed.song_snapshot()
        self.assertTrue(snap["playing"])
        self.assertEqual((snap["bars"], snap["form"], snap["key"]["fifths"]), (16, "AABA", 3))
        self.assertEqual([b[0]["name"] for b in snap["chords"][:4]], ["A", "E", "F♯m", "D"])
        self.assertTrue(snap["melody"])
        self.assertTrue(all(0 <= i < 128 and ln >= 1 for i, _, ln in snap["melody"]))
        deck, bar, _ = self.bed.position(ear=True)
        now = self.t[0]
        self.assertEqual(int((now - snap["t_bar1"]) // snap["bar_s"]) % 16, bar)

    def test_bar_events_are_published_once_per_bar(self):
        import live
        self.settle(2.0)
        seq = live.BUS.last
        self.bed.publish_live()
        self.bed.publish_live()
        bars = [e for e in live.BUS.since(seq, timeout=0) if e["kind"] == "bar"]
        self.assertLessEqual(len(bars), 1)


class DeviceTests(MixerBase):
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

    def _stuck_player(self):
        """A player whose pipe stops draining, as SoX does when its device vanishes."""
        import threading

        class Stuck(FakeProc):
            def __init__(self):
                super().__init__()
                self.gone = threading.Event()

            def write(self, b):
                self.gone.wait(5.0)
                raise BrokenPipeError

            def kill(self):
                self.gone.set()
        p = Stuck()
        self.procs.append(p)
        return p

    def test_watchdog_unblocks_a_write_stuck_on_a_vanished_device(self):
        import threading
        dev = [98]
        self.bed.device = lambda: dev[0]
        self.bed.player = self._stuck_player
        block = np.zeros((bed.BLOCK, 2))
        writer = threading.Thread(target=self.bed._write, args=(block,))
        writer.start()
        time.sleep(0.05)
        self.assertTrue(writer.is_alive())                    # the mixer is blocked
        self.assertIsNone(self.bed.watchdog_step())           # same device, not stalled yet
        dev[0] = 61                                           # unplugged from the dock
        self.assertIn("output device changed", self.bed.watchdog_step())
        writer.join(2.0)
        self.assertFalse(writer.is_alive())
        self.assertIsNone(self.bed.proc)
        self.assertLessEqual(self.bed.retry_at, self.t[0])    # restart at once, not after a pause
        self.bed.player = lambda: (self.procs.append(FakeProc()) or self.procs[-1])
        self.bed._write(block)
        self.assertEqual(self.bed.proc_device, 61)

    def test_watchdog_kills_a_player_that_stalls_on_the_same_device(self):
        self.bed.device = lambda: 98
        self.settle(1.0)
        self.bed.writing_since = 100.0
        self.assertIsNone(self.bed.watchdog_step(now=100.0 + bed.WRITE_STALL_S - 0.1))
        self.assertIn("stalled", self.bed.watchdog_step(now=100.0 + bed.WRITE_STALL_S + 0.1))

    def test_the_real_query_answers_on_macos(self):
        dev = bed.output_device()
        self.assertTrue(dev is None or isinstance(dev, int))


class SettingsTests(unittest.TestCase):
    def test_off_by_default_and_clamped(self):
        self.assertEqual(bed.settings({}), {"enabled": False, "gain": 0.5, "style": "ambient", "soundfont": True})
        self.assertEqual(bed.settings({"bed": {"enabled": 1, "gain": 7, "style": "jazz"}}),
                         {"enabled": True, "gain": 1.0, "style": "ambient", "soundfont": True})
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
        self.assertEqual(intervals((1, (1, 4, 8))), [3, 5, 7, 10])     # C♯m11: no D♯ in A major

    def test_voicings_stay_in_a_minor_key(self):
        song = bed.song_chords(bed.song_labels(("Am", "G", "F", "E"), bed.BRIDGES["andalusian"]))
        scale = bed.song_scale(song)
        for bar in song:
            for chord in bar:
                self.assertLessEqual({m % 12 for m in bed.lofi_chord(chord, 9, scale)}, scale, chord)
        g = sorted((m - 7) % 12 for m in bed.lofi_chord((7, (7, 11, 2)), 9, scale))
        self.assertEqual(g, [2, 4, 7, 10])                             # G9 (F♮), not Gmaj7 (F♯)
        e = sorted((m - 4) % 12 for m in bed.lofi_chord((4, (4, 8, 11)), 9, scale))
        self.assertEqual(e, [1, 4, 7, 10])                             # E7♭9

    def test_bridges_turn_back_to_the_a_section(self):
        for name, bridge in bed.BRIDGES.items():
            a = bed.music.PROGRESSIONS[name] if name in bed.music.PROGRESSIONS else None
            if a is None:
                continue
            last = bed.music.CHORDS[bridge[-1]][1]
            first = bed.music.CHORDS[a[0]][1]
            self.assertIn((last - first) % 12, (7, 0), name)           # V of A's first chord, or the same chord
            self.assertNotEqual(bridge[0], a[-1], name)                # B enters on a new chord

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
    def test_the_melody_is_a_song_in_aaba(self):
        song = bed.song_chords(bed.song_labels(*bed.song_plan("morning", "village", {}, 0)[:2]))
        pent = {(9 + i) % 12 for i in (0, 2, 4, 7, 9)}
        for seed in range(8):
            mel = bed.song_melody(song, 9, seed, "village")
            self.assertTrue(all(m % 12 in pent and 67 <= m <= 86 for _, m, _ in mel))
            self.assertTrue(all(length >= 1 for _, _, length in mel))
            bars = lambda lo, hi: [(i - lo * 8, m) for i, m, _ in mel if lo * 8 <= i < hi * 8]
            self.assertEqual(bars(0, 3), bars(4, 7))            # A again ...
            self.assertNotEqual(bars(0, 4), bars(4, 8))         # ... with a new ending
            self.assertEqual(bars(4, 7), bars(12, 15))          # the last A repeats the second ...
            self.assertNotEqual(bars(4, 8), bars(12, 16))       # ... but ends home
            self.assertNotEqual(bars(8, 12), bars(0, 4))        # B contrasts
            rhythm = lambda b: [i - b * 8 for i, _, ln in mel if b * 8 <= i < b * 8 + 8
                                and not (i % 8 == 7 and ln >= 2)]   # a note tied over the bar line belongs to the next bar
            self.assertEqual(rhythm(0), rhythm(1))              # bar 2 sequences the motif
            for i, m, _ in mel:                                 # strong beats are chord tones
                if i % 4 == 0:
                    self.assertIn(m % 12, bed.chord_at(song, i // 8, (i % 8) // 2)[1], (seed, i))
            closed = [m for i, m, _ in mel if 15 * 8 <= i][-1]
            self.assertIn(closed % 12, {9, bed.chord_at(song, 15, 3)[0]})  # only A3 closes home (or on the last chord's root)
            self.assertGreater(min(m for i, m, _ in mel if 64 <= i < 88),   # the bridge sits higher
                               min(m for i, m, _ in mel if i < 24) - 1)

    def test_the_melody_rests_every_eight_bars(self):
        """A1's last bar keeps moving, A2 pauses on a non-final tone, B leans
        back, and only A3 resolves - for every style and progression."""
        def third_fifth(chord):
            root, pcs = chord
            return {pc for pc in pcs if pc != root}
        for name in ("pop", "doo_wop", "canon", "lofi"):
            song = bed.song_chords(bed.song_labels(tuple(bed.music.PROGRESSIONS[name]), bed.BRIDGES[name]))
            early = name == "lofi"                    # its 4th bar is a vi turnaround
            rest = 6 if early else 7                  # the bar A2 pauses in
            for kind in ("village", "cafe", "lofi"):
                for seed in range(8):
                    mel = bed.song_melody(song, 9, seed, kind)
                    tag = (name, kind, seed)
                    self.assertTrue(all(ln <= 2 for i, _, ln in mel if 24 <= i < 32), tag)   # A1 moves on
                    self.assertTrue(all(ln >= 1 for *_, ln in mel), tag)
                    long_ = [(i, m) for i, m, ln in mel if ln >= 4 and i < 64]   # a rest stops at a mid-bar chord change
                    self.assertTrue(long_, tag)
                    at, m = long_[-1]
                    bar = at // 8
                    self.assertEqual(bar, rest, tag)                          # the first rest
                    self.assertNotEqual(m % 12, 9, tag)                       # ... is not home
                    self.assertIn(m % 12, third_fifth(bed.chord_at(song, bar, (at % 8) // 2)), tag)
                    last_b = [m for i, m, _ in mel if 88 <= i < 96][-1]
                    self.assertNotEqual(last_b % 12, bed.chord_at(song, 11, 2)[0], tag)   # B leans back
                    home_bar = rest + 8
                    end = [(i, m) for i, m, ln in mel if i // 8 == home_bar and ln >= 4]
                    self.assertTrue(end, tag)
                    root, pcs = bed.chord_at(song, home_bar, (end[-1][0] % 8) // 2)   # the chord under the last note
                    end = [m for _, m in end]
                    pool = {x % 12 for x in bed._melody_pool(kind, (root, pcs), 9)}
                    want = 9 if 9 in pcs and 9 in pool else root if root in pool else None
                    if want is not None:                                      # cafe's rootless pool may lack both
                        self.assertEqual(end[-1] % 12, want, tag)
                    ix = [i for i, _, _ in mel]
                    self.assertEqual(ix, sorted(ix), tag)
                    self.assertEqual(len(ix), len(set(ix)), tag)

    def test_grace_notes_grow_on_each_return(self):
        scale = {(9 + i) % 12 for i in (0, 2, 4, 5, 7, 9, 11)}
        for name in ("pop", "doo_wop", "canon", "lofi"):
            song = bed.song_chords(bed.song_labels(tuple(bed.music.PROGRESSIONS[name]), bed.BRIDGES[name]))
            for kind in ("village", "cafe", "lofi"):
                spec = bed.MELODY[kind]
                for seed in range(12):
                    tag = (name, kind, seed)
                    mel = bed.song_melody(song, 9, seed, kind)
                    g = bed.ornaments(mel, 9, seed, kind)
                    self.assertEqual(g, bed.ornaments(mel, 9, seed, kind), tag)          # deterministic
                    main = {i: m for i, m, _ in mel}
                    prev = {mel[k][0]: mel[k - 1][1] for k in range(1, len(mel))}
                    for i, (x, side) in g.items():
                        self.assertIn(i, main, tag)
                        self.assertTrue(spec["lo"] <= x <= spec["hi"], tag)
                        self.assertNotEqual(x, main[i], tag)
                        self.assertNotEqual(x, prev.get(i), tag)
                        self.assertEqual(side, -1 if x < main[i] else 1, tag)
                        if kind == "lofi":
                            self.assertEqual(x, main[i] - 1, tag)                   # a slide from below
                        else:
                            self.assertIn(x % 12, scale, tag)
                            between = [y for y in range(min(x, main[i]) + 1, max(x, main[i])) if y % 12 in scale]
                            self.assertEqual(between, [], tag)                      # the next scale step
                            self.assertLessEqual(abs(x - main[i]), 2, tag)
                    count = lambda lo, hi: sum(lo <= i < hi for i in g)
                    self.assertEqual(count(0, 32), 0, tag)                          # A1 is plain
                    self.assertGreaterEqual(count(96, 128), count(32, 64), tag)     # A3 >= A2

    def test_anticipations_tie_over_the_beat_the_same_in_every_a(self):
        fired = 0
        for name in ("pop", "doo_wop", "canon", "lofi"):
            song = bed.song_chords(bed.song_labels(tuple(bed.music.PROGRESSIONS[name]), bed.BRIDGES[name]))
            for kind in ("village", "cafe", "lofi"):
                for seed in range(24):
                    tag = (name, kind, seed)
                    with mock.patch.object(bed, "_anticipate", lambda m, *a: m):
                        plain = bed.song_melody(song, 9, seed, kind)
                    mel = bed.song_melody(song, 9, seed, kind)
                    self.assertEqual(len(mel), len(plain), tag)
                    moved = [(p, q) for p, q in zip(plain, mel) if p[0] != q[0]]
                    fired += bool(moved)
                    for p, q in moved:
                        self.assertEqual((q[0], q[1], q[2]), (p[0] - 1, p[1], p[2] + 1), tag)   # an 8th early, tied
                        self.assertEqual(p[0] % 4, 0, tag)                                       # from a strong beat
                        sec = p[0] - (0 if p[0] < 32 else 32 if p[0] < 64 else 96)
                        self.assertIn(sec, (4, 12, 16, 20), tag)                                 # A's opening bars only
                        self.assertNotIn(p[0], range(64, 96), tag)                               # never B
                    a = lambda lo: [(i - lo, m, ln) for i, m, ln in mel if lo <= i < lo + 16]
                    self.assertEqual(a(0), a(32), tag)                                           # A still repeats
                    self.assertEqual(a(32), a(96), tag)
                    ends = [i + ln for i, _, ln in mel]
                    starts = [i for i, _, _ in mel]
                    self.assertTrue(all(e <= s for e, s in zip(ends, starts[1:])), tag)         # no overlaps
                    self.assertTrue(all(ln >= 1 for *_, ln in mel), tag)
        self.assertGreater(fired, 0)

    def test_turns_and_mordents(self):
        scale = [m for m in range(50, 100) if m % 12 in {(9 + i) % 12 for i in (0, 2, 4, 5, 7, 9, 11)}]
        seen = set()
        for name in ("pop", "doo_wop", "canon", "lofi"):
            song = bed.song_chords(bed.song_labels(tuple(bed.music.PROGRESSIONS[name]), bed.BRIDGES[name]))
            for kind in ("village", "cafe", "lofi"):
                spec = bed.MELODY[kind]
                for seed in range(12):
                    tag = (name, kind, seed)
                    mel = bed.song_melody(song, 9, seed, kind)
                    g = bed.ornaments(mel, 9, seed, kind)
                    f = bed.figures(mel, 9, seed, kind, skip=g)
                    self.assertEqual(f, bed.figures(mel, 9, seed, kind, skip=g), tag)   # deterministic
                    self.assertFalse(set(f) & set(g), tag)                              # never on a grace
                    self.assertFalse(any(i < 32 for i in f), tag)                       # A1 is plain
                    final = [i for i, _, ln in mel if i >= 96 and ln >= 4][-1]
                    self.assertNotIn(final, f, tag)                                     # the ending stays clean
                    main = {i: (m, ln) for i, m, ln in mel}
                    for i, fig in f.items():
                        m, ln = main[i]
                        seen.add(fig[0])
                        up = next(x for x in scale if x > m)
                        self.assertEqual(fig[1], up, tag)
                        if fig[0] == "turn":
                            self.assertGreaterEqual(ln, 4, tag)
                            self.assertEqual(fig[2], next(x for x in reversed(scale) if x < m), tag)
                        else:
                            self.assertEqual(kind, "village", tag)
                        self.assertTrue(all(spec["lo"] <= x <= spec["hi"] for x in fig[1:]), tag)
        self.assertEqual(seen, {"turn", "mordent"})

    def test_a_figure_never_overlaps_its_own_pitch(self):
        for fig in (("turn", 78, 74), ("mordent", 78)):
            for lead in ("vibes", "flute"):
                for written, sounding in ((4 * 0.238, 4 * 0.238 * 1.2), (6 * 0.3, 6 * 0.3 * 1.4), (2 * 0.238, 0.5)):
                    notes = bed.figure_notes(76, fig, written, sounding, lead)
                    self.assertEqual(notes[0][:2], (0.0, 76))                          # starts as the main note
                    self.assertEqual(notes[-1][1], 76)                                 # and ends on it
                    for p in {x for _, x, *_ in notes}:
                        spans = sorted((s, s + ln) for s, x, ln, *_ in notes if x == p)
                        for (_, e), (s2, _) in zip(spans, spans[1:]):
                            self.assertLessEqual(e, s2 + 1e-9, (fig, lead, written))
                    self.assertTrue(all(ln > 0 for _, _, ln, *_ in notes))
                    self.assertTrue(all(cut for *_, cut in notes[:-1]) and not notes[-1][-1])
        buf = np.zeros(bed.SR * 2)
        bed._figure(buf, 1000, 76, ("turn", 78, 74), 0.952, 1.14, "vibes", 1.0)
        self.assertTrue(np.all(np.isfinite(buf)) and np.abs(buf).max() > 0)

    def test_a_grace_ends_as_its_note_starts(self):
        for lead in ("vibes", "flute", "glock"):
            ms = bed.grace_ms(lead)
            buf = np.zeros(bed.SR)
            bed._grace(buf, 10_000, 76, lead, 1.0)
            hit = np.nonzero(buf)[0]
            self.assertGreater(len(hit), 0, lead)
            self.assertLessEqual(hit.max(), 10_000, lead)
            self.assertGreaterEqual(hit.min(), 10_000 - int(ms / 1000 * bed.SR), lead)
            self.assertLess(abs(buf[hit.max()]), 0.05 * np.abs(buf).max(), lead)   # damped: no click
        buf = np.zeros(bed.SR)
        bed._grace(buf, 100, 76, "vibes", 1.0)                                       # before frame 0 ...
        self.assertTrue(np.any(buf[-2000:]), "a grace before the loop start wraps to its end")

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
    def test_melody_moves_through_each_bars_colour_tones(self):
        song = bed.song_chords(bed.song_labels(*bed.song_plan("midday", "cafe", {}, 0)[:2]))
        for seed in range(40):                          # enough seeds to include anticipations
            mel = bed.song_melody(song, 9, seed, "cafe")
            for i, m, ln in mel[:-1]:                   # the closing note may land on the tonic
                j = i + 1 if i % 4 == 3 and ln >= 2 else i     # an anticipation belongs to the chord it ties into
                colour = {x % 12 for x in bed.lofi_chord(bed.chord_at(song, j // 8, (j % 8) // 2), 9)}
                self.assertIn(m % 12, colour, (seed, i))
            off = [i for i, _, _ in mel if i % 2]
            self.assertGreaterEqual(len(off), 4, "bossa melodies sit off the beat")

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


class StyleMixerTests(MixerBase):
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
