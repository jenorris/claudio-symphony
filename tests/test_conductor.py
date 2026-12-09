import tests  # noqa: F401  (first: isolates CLAUDIO_HOME before any app import)
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import conductor
import room_state
import event
import music
import spans


def span(slot, session="s1", tool=None, failed=False):
    attrs = {"gen_ai.conversation.id": session, spans.EVENT_ATTR: slot}
    if tool:
        attrs[spans.TOOL_ATTRS[0]] = tool
    return spans.SpanEvent(name=slot, attributes=attrs,
                           status=spans.ERROR if failed else spans.UNSET)


class Clock:
    def __init__(self):
        self.t = 10_000.0

    def __call__(self):
        return self.t


POOL = list(range(57, 89))                       # chromatic is fine for shape tests
A_PENT = music.expand_pcs_to_midis([9, 11, 1, 4, 6])


class PureTests(unittest.TestCase):
    def test_fifth_moves_wrap_into_range(self):
        self.assertEqual(conductor.fifth_move(0), -5)          # A -> E (a fifth up)
        self.assertEqual(conductor.fifth_move(0, up=False), 5)  # A -> D
        offs, o = set(), 0
        for _ in range(12):
            o = conductor.fifth_move(o); offs.add(o)
            self.assertTrue(-6 <= o <= 5)
        self.assertEqual(len(offs), 12)                         # the whole circle

    def test_mood(self):
        self.assertEqual(conductor.mood_for(0.0, 0.8), "bright")
        self.assertEqual(conductor.mood_for(0.0, 0.1), "neutral")
        self.assertEqual(conductor.mood_for(0.6, 0.9), "dark")

    def test_chord_length_and_grid_follow_tempo(self):
        self.assertEqual(conductor.chord_step_s(120, 4), 8.0)
        self.assertEqual(conductor.chord_step_s(60, 4), 16.0)
        self.assertEqual(conductor.chord_step_s(300, 4), 4.0)   # clamped
        self.assertEqual(conductor.grid_for(0.6), 0.5)
        self.assertEqual(conductor.grid_for(0.1), 1.0)

    def test_motif_is_stable_per_tool_and_in_pool(self):
        a = [conductor.motif_target("Read", i, A_PENT) for i in range(3)]
        self.assertEqual(a, [conductor.motif_target("Read", i, A_PENT) for i in range(3)])
        self.assertTrue(all(m in A_PENT for m in a))
        self.assertEqual(conductor.motif_target("Read", 3, A_PENT), a[0])   # loops
        tools = ["Read", "Edit", "Bash", "Grep", "Write", "WebFetch"]
        shapes = {tuple(conductor.motif_target(t, i, A_PENT) for i in range(3)) for t in tools}
        self.assertGreater(len(shapes), 3)                       # tools sound different
        self.assertIsNone(conductor.motif_target("Read", 0, []))

    def test_cadences(self):
        roots = [9, 4]
        self.assertEqual(conductor.cadence_target("home", A_PENT, roots, near=70) % 12, 9)
        self.assertEqual(conductor.cadence_target("home", A_PENT, roots, near=70), 69)
        self.assertEqual(conductor.cadence_target("half", A_PENT, roots, near=70), 64)   # E, tie goes low
        low = conductor.cadence_target("open", A_PENT, roots)
        self.assertEqual(low % 12, 9)
        self.assertLess(low, A_PENT[len(A_PENT) // 2])
        self.assertIsNone(conductor.cadence_target("home", [60, 62], roots))

    def test_chord_step_t0(self):
        prog = {"steps": ["A", "E", "F#m", "D"], "step_s": 8, "t0": 1000.0}
        self.assertEqual(music.chord_step(prog, 1000.0), (0, "A"))
        self.assertEqual(music.chord_step(prog, 1017.0), (2, "F#m"))
        self.assertEqual(music.chord_step({"steps": ["A", "E"], "step_s": 8}, 8.5), (1, "E"))


class FastLayerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.c = conductor.Conductor({}, clock=self.clock)

    def test_failures_raise_tension_onto_the_dominant_and_resolve(self):
        self.assertIsNone(self.c.chord_override())
        self.c.observe(span("PostToolUseFailure"))
        self.assertIsNone(self.c.chord_override())                # 0.3
        self.c.observe(span("PostToolUseFailure"))
        self.assertEqual(self.c.chord_override(), "E")            # 0.6
        self.assertEqual(self.c.steer(span("Stop")), ("cadence", "half"))
        self.clock.t += 90                                        # one half-life
        self.assertIsNone(self.c.chord_override())
        self.c.observe(span("Stop"))                              # clean end resolves
        self.assertEqual(self.c.tension, 0.0)
        self.assertEqual(self.c.steer(span("Stop")), ("cadence", "home"))

    def test_successes_bring_relief(self):
        self.c.observe(span("PostToolUseFailure")); self.c.observe(span("PostToolUseFailure"))
        for _ in range(3):
            self.c.observe(span("PostToolUse"))
        self.assertLess(self.c.tension, 0.5)

    def test_prompt_opens_and_tools_walk_their_motif(self):
        self.assertEqual(self.c.steer(span("UserPromptSubmit")), ("cadence", "open"))
        steps = [self.c.steer(span("PreToolUse", tool="Read"))[2] for _ in range(3)]
        self.assertEqual(steps, [0, 1, 2])
        self.assertEqual(self.c.steer(span("PreToolUse", tool="Edit"))[2], 0)
        self.assertEqual(self.c.steer(span("PreToolUse", "s2", tool="Read"))[2], 0)  # per session
        self.clock.t += 31
        self.assertEqual(self.c.steer(span("PreToolUse", tool="Read"))[2], 0)        # restarts
        self.assertIsNone(self.c.steer(span("PostToolUse", tool="Read")))

    def test_disabled_is_silent(self):
        c = conductor.Conductor({"conductor": {"enabled": False}}, clock=self.clock)
        c.observe(span("PostToolUseFailure")); c.observe(span("PostToolUseFailure"))
        self.assertIsNone(c.chord_override())
        self.assertIsNone(c.steer(span("Stop")))


class SlowLayerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.cfg = {"quant": {"enabled": True}}           # the user's config.json
        self.ov = {"root_offset": 0, "progression": {"enabled": True, "preset": "pop",
                   "steps": list(music.PROGRESSIONS["pop"]), "step_s": 8},
                   "quant": {"grid": 0.5}}                # the conductor's overlay
        self.tempo = None
        self.rooms = []
        self.dir = tempfile.TemporaryDirectory()
        self.c = conductor.Conductor(
            self.cfg, load_config=lambda: self.cfg,
            read_overlay=lambda: self.ov,
            update_overlay=lambda m: m(self.ov),
            read_tempo=lambda: self.tempo,
            next_room=lambda: self.rooms.append(1) or "bells",
            state_file=Path(self.dir.name) / "conductor.json", clock=self.clock)

    def tearDown(self):
        self.dir.cleanup()

    def turns(self, n):
        for _ in range(n):
            self.c.observe(span("UserPromptSubmit"))
            self.c.observe(span("Stop"))
            self.clock.t += 5

    def test_sections_every_n_turns_move_key_and_material(self):
        self.turns(5); self.c.tick()
        self.assertEqual(self.ov["root_offset"], 0)
        self.turns(1); self.c.tick()                                  # section 1
        self.assertEqual(self.ov["root_offset"], -5)                 # up a fifth
        self.assertNotEqual(self.ov["progression"]["preset"], "pop")
        self.assertEqual(self.ov["progression"]["t0"], self.clock.t)
        self.assertEqual(self.rooms, [1])
        self.turns(12); self.c.tick(); self.c.tick()                  # section 2 (pending once)
        self.turns(6); self.c.tick()                                  # section 3: modal
        self.assertFalse(self.ov["progression"]["enabled"])
        self.assertIn(self.ov["scale_override"], conductor.SCALES["neutral"])
        status = json.loads((Path(self.dir.name) / "conductor.json").read_text())
        self.assertEqual(status["section"], 3)

    def test_returning_after_quiet_starts_a_section(self):
        self.c.observe(span("PreToolUse", tool="Read"))
        self.clock.t += 181
        self.c.observe(span("UserPromptSubmit"))
        self.c.tick()
        self.assertEqual(self.c.section, 1)

    def test_dark_sections_move_down_and_choose_dark_material(self):
        self.c.observe(span("PostToolUseFailure")); self.c.observe(span("PostToolUseFailure"))
        self.c.pending_section = True
        self.c.tick()
        self.assertEqual(self.c.mood, "dark")
        self.assertEqual(self.ov["root_offset"], 5)
        self.assertIn(self.ov["progression"]["preset"], conductor.PROGRESSIONS["dark"])

    def test_tempo_sets_chord_length_without_jumping_chords(self):
        self.ov["progression"]["t0"] = self.clock.t - 17      # on chord 2 (F#m)
        self.tempo = {"bpm": 60.0, "groove": 0.1}
        self.c.tick()
        prog = self.ov["progression"]
        self.assertEqual(prog["step_s"], 16.0)
        self.assertEqual(music.chord_step(prog, self.clock.t), (2, "F#m"))
        self.assertEqual(self.ov["quant"]["grid"], 1.0)
        self.tempo = {"bpm": 62.0, "groove": 0.6}               # < 10%: leave chords be
        self.c.tick()
        self.assertEqual(prog["step_s"], 16.0)
        self.assertEqual(self.ov["quant"]["grid"], 0.5)

    def test_user_held_keys_survive_a_section(self):
        self.cfg["root_offset"] = 2
        self.cfg["progression"] = {"enabled": True, "preset": "canon",
                                   "steps": list(music.PROGRESSIONS["canon"])}
        self.c.pending_section = True
        self.c.tick()
        self.assertEqual(self.cfg["root_offset"], 2)                # never written
        self.assertEqual(self.cfg["progression"]["preset"], "canon")
        self.assertEqual(self.ov["root_offset"], 0)                 # skipped: held
        room = room_state.effective(self.cfg, self.ov)
        self.assertEqual(room["root_offset"], 2)
        self.assertEqual(room["progression"]["preset"], "canon")

    def test_conductor_moves_the_room_through_the_overlay(self):
        self.c.pending_section = True
        self.c.tick()
        room = room_state.effective(self.cfg, self.ov)
        self.assertEqual(room["root_offset"], -5)
        self.assertNotIn("root_offset", self.cfg)

    def test_disabled_writes_nothing(self):
        self.cfg["conductor"] = {"enabled": False}
        self.turns(6); self.tempo = {"bpm": 60.0, "groove": 0.1}
        self.c.tick()
        self.assertEqual(self.ov["root_offset"], 0)
        self.assertEqual(self.ov["progression"]["step_s"], 8)


class EventIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.samples = [d / f"{i:02d}_m{m}.wav" for i, m in enumerate(A_PENT)]
        self.patches = [
            mock.patch.object(event, "list_samples", return_value=self.samples),
            mock.patch.object(event, "_melody_state_file", return_value=d / "melody.json"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        conductor.current = None
        self.dir.cleanup()

    def test_motif_steers_the_pick_and_keeps_history(self):
        want = conductor.motif_target("Read", 1, A_PENT)
        sample, shift = event.melodic_pick("p", "v", "v", steer=("motif", "Read", 1))
        self.assertEqual((event._parse_midi(sample.name), shift), (want, 0))
        state = json.loads((Path(self.dir.name) / "melody.json").read_text())
        self.assertEqual(state["last_pitches"][-1], want)

    def test_home_cadence_lands_on_the_chord_root(self):
        sample, _ = event.melodic_pick("p", "v", "v", scale_override_pcs=[4, 8, 11],
                                       scale_override_roots=[4, 11], steer=("cadence", "home"))
        self.assertEqual(event._parse_midi(sample.name) % 12, 4)

    def test_resolve_chord_holds_the_dominant_under_tension(self):
        c = conductor.Conductor({})
        c.tension = 0.9; c.tension_at = c.clock()
        conductor.current = c
        with mock.patch.object(room_state.config_store, "load", return_value={}):
            pcs, roots, label = event.resolve_chord()
        self.assertEqual(label, "E")
        self.assertEqual(roots, [4, 11])

    def test_user_held_progression_is_not_overridden(self):
        c = conductor.Conductor({})
        c.tension = 0.9; c.tension_at = c.clock()
        conductor.current = c
        held = {"progression": {"enabled": True, "steps": ["D"]}}
        self.assertEqual(room_state.chord(held)[2], "D")

    def test_dominant_hold_reaches_other_processes_while_fresh(self):
        conductor.current = None              # e.g. drone.py: no live conductor
        ov = {"chord_override": "E", "updated": 1000.0}
        with mock.patch.object(room_state, "overlay", return_value=ov):
            self.assertEqual(room_state.chord({}, now=1010.0)[2], "E")
            self.assertEqual(room_state.chord({}, now=1120.0)[2], "A")  # stale: pop's I
            off = {"conductor": {"enabled": False}}
            self.assertNotEqual(room_state.chord(off, now=1010.0)[2], "E")


class RuleTableTests(unittest.TestCase):
    """The rules alone: plain signals in, moves out, no engine or files."""

    def test_event_rules(self):
        def steer(slot, tool=None, tense=False, step=None):
            return conductor.decide(conductor.EVENT_RULES, {
                "slot": slot, "tool": tool, "tense": tense, "motif_step": step},
                first=True).get("steer")
        self.assertEqual(steer("UserPromptSubmit"), ("cadence", "open"))
        self.assertEqual(steer("Stop"), ("cadence", "home"))
        self.assertEqual(steer("Stop", tense=True), ("cadence", "half"))
        self.assertEqual(steer("PreToolUse", "Read", step=2), ("motif", "Read", 2))
        self.assertIsNone(steer("PreToolUse"))
        self.assertIsNone(steer("PostToolUse", "Read"))

    def test_mood_and_section_rules(self):
        self.assertEqual(conductor.mood_for(0.5, 0.9), "dark")
        self.assertEqual(conductor.mood_for(0.1, 0.5), "bright")
        self.assertEqual(conductor.mood_for(0.3, 0.5), "neutral")
        sig = {"section": 1, "mood": "dark", "root_offset": 0, "scale": None,
               "progression": "pop", "modal": False}
        moves = conductor.decide(conductor.SECTION_RULES, sig)
        self.assertEqual(moves["root_offset"], 5)                   # down a fifth
        self.assertIn(moves["preset"], conductor.PROGRESSIONS["dark"])
        moves = conductor.decide(conductor.SECTION_RULES, dict(sig, modal=True))
        self.assertFalse(moves["progression_enabled"])
        self.assertIn(moves["scale"], conductor.SCALES["dark"])

    def test_tempo_and_harmony_rules(self):
        self.assertEqual(conductor.decide(conductor.TEMPO_RULES,
                         {"bpm": 60.0, "groove": 0.1, "bars": 4}), {"step_s": 16.0, "grid": 1.0})
        self.assertEqual(conductor.decide(conductor.TEMPO_RULES,
                         {"bpm": None, "groove": 0.1, "bars": 4}), {})
        self.assertEqual(conductor.decide(conductor.HARMONY_RULES, {"tense": True}),
                         {"chord_override": "E"})

    def test_every_rule_has_a_name(self):
        for table in (conductor.EVENT_RULES, conductor.HARMONY_RULES, conductor.MOOD_RULES,
                      conductor.SECTION_RULES, conductor.TEMPO_RULES):
            for name, when, then in table:
                self.assertTrue(name and callable(when) and callable(then))


class AdoptTests(unittest.TestCase):
    def test_moves_conducted_keys_out_of_config_once(self):
        cfg = {"preset": "p", "root_offset": -5, "progression": {"preset": "lofi"},
               "quant": {"enabled": True, "grid": 1.0}}
        ov = {}
        moved = conductor.adopt_config(lambda m: m(cfg), lambda: ov,
                                       lambda m: ov.update(m(ov)))
        self.assertEqual(moved, ["progression", "quant", "root_offset"])
        self.assertEqual(cfg, {"preset": "p", "quant": {"enabled": True}})
        self.assertEqual(ov["root_offset"], -5)
        self.assertEqual(ov["quant"], {"grid": 1.0})
        cfg["root_offset"] = 3                                      # the user holds it
        self.assertEqual(conductor.adopt_config(lambda m: m(cfg), lambda: ov,
                                                lambda m: ov.update(m(ov))), [])
        self.assertEqual(cfg["root_offset"], 3)


if __name__ == "__main__":
    unittest.main()
