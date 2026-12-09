"""Setting × play-path matrix: what every global setting does on every path.

This is the behaviour spec for the room's playback rules (see room_state.py
and docs/goals/consistency.md). Each path is driven down to audio._spawn_one,
below the mute gate, so a test sees exactly what would reach a player.

    path      mute     master   root offset  harmony   quant
    live      silent   scales   shifts       follows   follows
    echo      silent   scales   shifts       follows   follows
    drone     exits    scales   shifts       -         -
    nudge     silent   scales   shifts       -         -
    jukebox   silent   scales   - (MIDI)     - (MIDI)  - (own clock)
    replay    silent   scales   shifts       follows   - (own clock)
    preview   PLAYS    -        -            -         -

"-" means the setting does not apply to that path, by design.
"""
import tests  # noqa: F401  (first: isolates CLAUDIO_HOME before any app import)
import json
import time
import unittest
from pathlib import Path
from unittest import mock

import audio
import config_store
import conductor
import drone
import event
import midiplay
import music
import paths
import room_state
import spans

SAMPLE = "/s/v/60_m69.wav"
PRESET = {"master_gain": 0.5, "drone_gain": 0.4,
          "voices": {"v": {"gain": 0.4, "mioi": 0.0}},
          "events": {"PreToolUse": {"default": "v"}}}
SHIFT = 3
D_MAJOR_PCS = sorted(music.CHORDS["D"][0])


def span(name="PreToolUse", session="s1"):
    return spans.SpanEvent(name=name, attributes={
        "gen_ai.conversation.id": session, spans.EVENT_ATTR: name})


class Matrix(unittest.TestCase):
    """Each path runs once per setting; `plays` holds what reached a player."""

    def setUp(self):
        self.base = {"preset": "p", "progression": {"enabled": False},
                     "quant": {"enabled": False}}
        self.plays, self.picks = [], []
        conductor.current = None

        def spawn(path, gain, rate, delay_s, tag, block=False):
            self.plays.append({"path": str(path), "gain": gain, "rate": rate,
                               "delay": delay_s, "tag": tag})

        def pick(*a, **k):
            self.picks.append(k.get("scale_override_pcs"))
            return SAMPLE, 0

        state = Path(paths.STATE_DIR) / "matrix"
        state.mkdir(parents=True, exist_ok=True)
        for p in (
            mock.patch.object(audio, "_spawn_one", side_effect=spawn),
            mock.patch.object(event, "melodic_pick", side_effect=pick),
            mock.patch.object(event, "check_mioi", return_value=(True, 0.0)),
            mock.patch.object(event, "load_preset", return_value=PRESET),
            mock.patch.object(event, "resolve_preset", return_value=("p", "default")),
            mock.patch.object(event, "ensure_rendered", return_value=True),
            mock.patch.object(event, "update_session_record"),
            mock.patch.object(event, "_timeline_log"),
            mock.patch.object(event, "session_transpose", return_value=0),
            mock.patch.object(event, "list_samples", return_value=[Path(SAMPLE)]),
            mock.patch.object(event, "preset_state_dir", return_value=state),
            mock.patch.object(event.song_mod, "quant_delay_for",
                              side_effect=lambda q: 0.42 if (q or {}).get("enabled") else 0.0),
            mock.patch.object(drone, "load_preset", return_value=PRESET),
            mock.patch.object(drone, "active_preset_name", return_value="p"),
            mock.patch.object(drone, "nudge_source", return_value=Path("/s/drone.wav")),
            mock.patch.object(drone, "swell_clip", return_value=Path("/c/swell.wav")),
        ):
            p.start()
            self.addCleanup(p.stop)

    def config(self, **values):
        cfg = dict(self.base, **values)
        config_store.save(cfg)
        return cfg

    # one call per path; each returns after its sound reached _spawn_one
    def live(self):
        event.handle_span(span())

    def echo(self):
        event.play_echo(span(), 0.5)

    def nudge(self):
        drone.play_nudge(gain=0.2, seconds=1.0)

    def jukebox(self):
        midiplay._fire("p", PRESET, "PreToolUse", "v", 69, 127)

    def replay(self):
        midiplay._replay_fire("p", PRESET, {}, "PreToolUse", "Read", False)

    def preview(self):
        audio.play_simple(SAMPLE, 0.3)

    PLAYING = ("live", "echo", "nudge", "jukebox", "replay")

    def run_path(self, name, **cfg):
        self.config(**cfg)
        self.plays.clear(); self.picks.clear()
        getattr(self, name)()
        return list(self.plays)

    # ---- mute ----
    def test_mute_silences_every_path_but_previews(self):
        for name in self.PLAYING:
            with self.subTest(path=name):
                self.assertTrue(self.run_path(name), f"{name} plays unmuted")
                self.assertEqual(self.run_path(name, muted=True), [], f"{name} ignores mute")
        self.assertEqual(len(self.run_path("preview", muted=True)), 1)

    def test_mute_stops_the_drone_loop(self):
        drone.ACTIVE_PRESET_FILE.write_text("p")
        drone.HEARTBEAT_FILE.write_text(str(time.time()))
        self.config()
        self.assertFalse(drone.should_exit())
        self.config(muted=True)
        self.assertTrue(drone.should_exit())

    # ---- master volume ----
    def test_master_scales_every_playing_path(self):
        for name in self.PLAYING:
            with self.subTest(path=name):
                full = self.run_path(name)[0]["gain"]
                half = self.run_path(name, master_gain=0.25)[0]["gain"]
                self.assertAlmostEqual(half / full, 0.5, places=3)
                self.assertEqual(self.run_path(name, master_gain=0.0)[0]["gain"], 0.0)

    def test_master_scales_the_drone_bed(self):
        cfg = self.config(drone_gain=0.4)
        full = room_state.drone_gain(PRESET, cfg)
        cfg = self.config(drone_gain=0.4, master_gain=0.25)
        self.assertAlmostEqual(room_state.drone_gain(PRESET, cfg), full * 0.5)

    def test_bad_master_values_fall_back_to_the_preset(self):
        for bad in (None, "loud", float("nan")):
            with self.subTest(value=bad):
                self.assertEqual(room_state.master(PRESET, {"master_gain": bad}), 0.5)
        self.assertEqual(room_state.master({}, {}), 0.5)
        self.assertEqual(room_state.master(PRESET, {"master_gain": 3}), 1.0)

    # ---- root offset ----
    def test_root_offset_shifts_room_paths_not_the_jukebox(self):
        for name in ("live", "echo", "nudge", "replay"):
            with self.subTest(path=name):
                rate = self.run_path(name, root_offset=SHIFT)[0]["rate"]
                self.assertAlmostEqual(rate, 2 ** (SHIFT / 12.0), places=5)
        self.assertIsNone(self.run_path("jukebox", root_offset=SHIFT)[0]["rate"])

    def test_root_offset_shifts_the_drone(self):
        self.assertEqual(room_state.drone_semis(self.config(root_offset=SHIFT)), SHIFT)

    # ---- harmony (chord, then scale override) ----
    def test_chord_steers_live_echo_and_replay(self):
        prog = {"enabled": True, "steps": ["D"], "step_s": 8}
        for name in ("live", "echo", "replay"):
            with self.subTest(path=name):
                self.run_path(name, progression=prog)
                self.assertEqual(sorted(self.picks[0]), D_MAJOR_PCS)

    def test_scale_override_steers_live_echo_and_replay(self):
        lydian = sorted(music.SCALES["A_lydian"][0])
        for name in ("live", "echo", "replay"):
            with self.subTest(path=name):
                self.run_path(name, scale_override="A_lydian")
                self.assertEqual(sorted(self.picks[0]), lydian)

    def test_chord_beats_scale_override(self):
        pcs, _ = room_state.harmony(cfg={"scale_override": "A_lydian",
                                         "progression": {"enabled": True, "steps": ["D"]}})
        self.assertEqual(sorted(pcs), D_MAJOR_PCS)

    # ---- quantize ----
    def test_quant_delays_live_and_echo_only(self):
        q = {"enabled": True, "bpm": 60, "grid": 1}
        for name in ("live", "echo"):
            with self.subTest(path=name):
                self.assertAlmostEqual(self.run_path(name, quant=q)[0]["delay"], 0.42)
        for name in ("jukebox", "replay"):
            with self.subTest(path=name):
                self.assertEqual(self.run_path(name, quant=q)[0]["delay"], 0.0)

    def test_preset_quant_beats_global(self):
        own = {"enabled": True, "bpm": 90, "grid": 0.5}
        self.assertEqual(room_state.quant(dict(PRESET, quant=own)), own)


if __name__ == "__main__":
    unittest.main()
