import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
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


_daypart = None


def setUpModule():
    """Pin the day part: fake clocks start near the epoch, whose local hour
    (and so the material, register and chord length) depends on the TZ."""
    global _daypart
    import daypart
    _daypart = mock.patch.object(daypart, "part", return_value="afternoon")
    _daypart.start()


def tearDownModule():
    _daypart.stop()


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
        self.assertEqual(conductor.mood_for(0.0, 0), "bright")      # a clean stretch
        self.assertEqual(conductor.mood_for(0.0, 1), "neutral")     # one failure
        self.assertEqual(conductor.mood_for(0.2, 0), "neutral")
        self.assertEqual(conductor.mood_for(0.6, 3), "dark")

    def test_chord_length_follows_tempo_by_the_nearest_octave(self):
        self.assertEqual(conductor.chord_step_s(120, 4), 8.0)
        self.assertEqual(conductor.chord_step_s(60, 4), 16.0)
        self.assertEqual(conductor.chord_step_s(300, 4), 4.0)   # clamped
        # 61 and 119 BPM fold next to each other; neither doubles a 16 s chord
        self.assertEqual(conductor.nearest_step(conductor.chord_step_s(119, 4), 16.0), 16.2)
        self.assertEqual(conductor.nearest_step(15.7, 8.0), 7.8)

    def test_fold_offset_keeps_pitch_class_within_a_tritone(self):
        for total in range(-24, 25):
            f = conductor.fold_offset(total)
            self.assertTrue(-6 <= f <= 5)
            self.assertEqual(f % 12, total % 12)
        self.assertEqual(conductor.fold_offset(5 + 7), 0)        # IV key + fifth seat

    def test_motif_is_stable_per_tool_and_in_pool(self):
        a = [conductor.motif_target("Read", i, A_PENT) for i in range(3)]
        self.assertEqual(a, [conductor.motif_target("Read", i, A_PENT) for i in range(3)])
        self.assertTrue(all(m in A_PENT for m in a))
        first = conductor.motif_target("Read", 0, POOL)
        seq = conductor.motif_target("Read", 3, POOL)             # repeats climb a step
        self.assertEqual(POOL.index(seq), POOL.index(first) + 1)
        self.assertEqual(conductor.motif_target("Read", 9, POOL), first)   # then return
        top = ["Shell", "Read", "Edit", "Write", "Grep", "Glob"]
        self.assertEqual(len({conductor.motif_shape(t) for t in top}), len(top))  # all differ
        self.assertIsNone(conductor.motif_target("Read", 0, []))

    def test_each_session_plays_the_tool_shape_from_its_own_degree(self):
        self.assertEqual(conductor.session_degree(""), 0)
        self.assertEqual(conductor.session_degree("abc"), conductor.session_degree("abc"))
        degrees = {conductor.session_degree(f"session-{i}") for i in range(40)}
        self.assertEqual(degrees, set(range(conductor.MOTIF_DEGREES)))
        home = [conductor.motif_target("Read", i, POOL) for i in range(3)]
        up = [conductor.motif_target("Read", i, POOL, 1) for i in range(3)]
        self.assertNotEqual(home, up)
        contour = lambda ms: [POOL.index(b) - POOL.index(a) for a, b in zip(ms, ms[1:])]
        self.assertEqual(contour(home), contour(up))               # same tool shape
        self.assertEqual(conductor.motif_target("Read", 0, POOL, 0),
                         conductor.motif_target("Read", 0, POOL))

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
                   "steps": list(music.PROGRESSIONS["pop"]), "step_s": 8, "t0": 0.0},
                   "quant": {"grid": 0.5}}                # the conductor's overlay
        self.tempo = None
        self.dir = tempfile.TemporaryDirectory()
        self.c = conductor.Conductor(
            self.cfg, load_config=lambda: self.cfg,
            read_overlay=lambda: self.ov,
            update_overlay=lambda m: m(self.ov),
            read_tempo=lambda: self.tempo,
            state_file=Path(self.dir.name) / "conductor.json", clock=self.clock)

    def tearDown(self):
        self.dir.cleanup()

    def work(self, minutes, gap=20):
        """Steady work: a tool every `gap` s, a calm turn end every 2 min."""
        for i in range(int(minutes * 60 / gap)):
            self.c.observe(span("PreToolUse", tool="Read"))
            if i % 6 == 5:
                self.c.observe(span("Stop"))
            self.clock.t += gap

    def test_many_turns_alone_do_not_start_sections(self):
        for _ in range(30):                                   # 30 quick turns
            self.c.observe(span("UserPromptSubmit")); self.c.observe(span("Stop"))
            self.clock.t += 5
        self.c.tick()
        self.assertEqual(self.c.section, 0)

    def test_a_long_active_stretch_ends_at_a_calm_turn_end(self):
        self.work(19); self.c.tick()
        self.assertEqual(self.c.section, 0)
        self.work(3); self.c.tick()                            # past 20 active minutes
        self.assertEqual(self.c.section, 1)
        self.work(5); self.c.tick()
        self.assertEqual(self.c.section, 1)                    # the counter restarted

    def test_returning_after_quiet_starts_a_section_only_once_it_is_old(self):
        self.c.observe(span("PreToolUse", tool="Read"))
        self.clock.t += 181
        self.c.observe(span("UserPromptSubmit")); self.c.tick()
        self.assertEqual(self.c.section, 0)                    # section only 3 min old
        self.clock.t += 600
        self.c.observe(span("UserPromptSubmit")); self.c.tick()
        self.assertEqual(self.c.section, 1)

    def test_the_key_orbits_home(self):
        keys = []
        for _ in range(5):
            self.c.pending_section = True
            self.c.tick()
            keys.append(room_state.effective(self.cfg, self.ov)["root_offset"])
        self.assertEqual(keys, [-5, 0, 5, 0, -5])              # V, I, IV, I, V

    def test_dark_sections_turn_to_a_minor(self):
        self.c.observe(span("PostToolUseFailure")); self.c.observe(span("PostToolUseFailure"))
        self.c.pending_section = True
        self.c.tick()
        self.assertEqual(self.c.mood, "dark")
        self.assertEqual(self.ov["root_offset"], 0)
        self.assertIn(self.ov["progression"]["preset"], conductor.PROGRESSIONS["dark"])

    def test_a_new_progression_starts_on_its_tonic(self):
        self.c.pending_section = True
        self.c.tick()
        prog = self.ov["progression"]
        self.assertEqual(music.chord_step(prog, self.clock.t)[1], "A")

    def test_modal_sections_use_pentatonics_with_several_sessions(self):
        for sid in ("s1", "s2"):
            self.c.observe(span("PreToolUse", sid, tool="Read"))
        for _ in range(3):
            self.c.pending_section = True
            self.c.tick()
        self.assertFalse(self.ov["progression"]["enabled"])    # section 3 is modal
        self.assertIn(self.ov["scale_override"], conductor.PENTATONIC)

    def test_tempo_without_groove_settles_chords_and_waits_for_a_boundary(self):
        self.tempo = {"bpm": 60.0, "groove": 0.1}
        self.c.tick()                                          # no groove: no follow
        self.assertEqual(self.ov["progression"]["step_s"], 8)
        self.clock.t = 10_031.0                                # calm for 31 s
        self.c.tick()                                          # mid-chord: wait
        self.assertEqual(self.ov["progression"]["step_s"], 8)
        self.clock.t = 10_040.5                                # a chord starts at 10040
        self.c.tick()
        prog = self.ov["progression"]
        self.assertEqual(prog["step_s"], 12.0)
        self.assertEqual(music.chord_step(prog, 10_040.5)[0], music.chord_step(
            {"steps": prog["steps"], "step_s": 8, "t0": 0.0}, 10_040.5)[0])   # same chord

    def test_grid_has_hysteresis_and_dwell(self):
        self.tempo = {"bpm": 90.0, "groove": 0.2}
        self.c.tick()
        self.assertEqual(self.ov["quant"]["grid"], 0.5)        # too soon to change
        self.clock.t += 61; self.c.tick()
        self.assertEqual(self.ov["quant"]["grid"], 1.0)
        self.tempo = {"bpm": 90.0, "groove": 0.4}              # inside the band: hold
        self.clock.t += 61; self.c.tick()
        self.assertEqual(self.ov["quant"]["grid"], 1.0)
        self.tempo = {"bpm": 90.0, "groove": 0.5}
        self.clock.t += 10; self.c.tick()
        self.assertEqual(self.ov["quant"]["grid"], 0.5)        # 71 s since the change

    def test_the_hold_releases_onto_the_tonic_then_restarts_the_progression(self):
        self.c.observe(span("PostToolUseFailure")); self.c.observe(span("PostToolUseFailure"))
        self.c.tick()
        self.assertEqual(self.ov["chord_override"], "E")
        self.clock.t += 90; self.c.tick()                      # tension halves: released
        self.assertEqual(self.ov["chord_override"], "A")
        self.clock.t += 9; self.c.tick()                       # one chord later
        self.assertIsNone(self.ov["chord_override"])
        self.assertEqual(music.chord_step(self.ov["progression"], self.clock.t)[1], "A")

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

    def test_disabled_writes_nothing(self):
        self.cfg["conductor"] = {"enabled": False}
        self.c.pending_section = True; self.tempo = {"bpm": 60.0, "groove": 0.9}
        self.c.tick()
        self.assertEqual(self.ov["root_offset"], 0)
        self.assertEqual(self.ov["progression"]["step_s"], 8)


class LoudnessTests(unittest.TestCase):
    def test_common_events_are_soft_and_requests_loud(self):
        g = {e: conductor.event_loudness(e, 0) for e in
             ("PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit", "Notification")}
        self.assertLess(g["PreToolUse"], g["PostToolUse"])
        self.assertLess(g["PostToolUse"], g["Stop"])
        self.assertEqual(g["Stop"], g["UserPromptSubmit"])
        self.assertGreater(g["Notification"], g["Stop"])

    def test_a_crowded_room_softens_tool_events_only(self):
        self.assertAlmostEqual(conductor.event_loudness("PreToolUse", 40), 0.7 * 0.85)
        self.assertEqual(conductor.event_loudness("Stop", 40), 1.0)

    def test_user_event_gain_overrides_the_table(self):
        self.assertEqual(event.event_gain("PreToolUse", {"event_gain": {"PreToolUse": 2.0}}), 2.0)
        self.assertEqual(event.event_gain("PreToolUse", {}), 0.7)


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

    def test_motif_walks_the_scale_under_a_bare_chord(self):
        d_major = [2, 6, 9]
        seen = set()
        for step in range(3):
            sample, _ = event.melodic_pick("p", "v", "v", scale_override_pcs=d_major,
                                           scale_override_roots=[2, 9],
                                           steer=("motif", "Shell", step))
            seen.add(event._parse_midi(sample.name))
        self.assertEqual(len(seen), 3)                      # a real three-note cell
        self.assertTrue(all(m % 12 in (9, 11, 1, 4, 6) for m in seen))

    def test_answers_stay_on_the_pool(self):
        a_pent = {9, 11, 1, 4, 6}
        for note in range(60, 84):
            for call in range(55, 80):
                d = event.answer_nudge(note, call, allowed=a_pent)
                if d:
                    self.assertIn((note + d) % 12, a_pent)
        self.assertEqual(event.answer_nudge(64, 60, allowed={1}), 0)   # nothing fits: stay

    def test_home_cadence_lands_on_the_tonic(self):
        sample, _ = event.melodic_pick("p", "v", "v", scale_override_pcs=[2, 6, 9],
                                       scale_override_roots=[2, 9], steer=("cadence", "home"))
        self.assertEqual(event._parse_midi(sample.name) % 12, 9)     # A, not D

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
        conductor.current = None              # e.g. a CLI process: no live conductor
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
        self.assertEqual(steer("PreToolUse", "Read", step=2), ("motif", "Read", 2, 0, 0))
        self.assertIsNone(steer("PreToolUse"))
        self.assertIsNone(steer("PostToolUse", "Read"))

    def test_mood_and_section_rules(self):
        self.assertEqual(conductor.mood_for(0.5, 2), "dark")
        self.assertEqual(conductor.mood_for(0.05, 0), "bright")
        self.assertEqual(conductor.mood_for(0.3, 0), "neutral")
        sig = {"section": 1, "mood": "dark", "scale": None, "live_sessions": 1,
               "progression": "pop", "modal": False}
        moves = conductor.decide(conductor.SECTION_RULES, sig)
        self.assertEqual(moves["root_offset"], 0)                   # A minor: same tonic
        self.assertIn(moves["preset"], conductor.PROGRESSIONS["dark"])
        moves = conductor.decide(conductor.SECTION_RULES, dict(sig, modal=True))
        self.assertFalse(moves["progression_enabled"])
        self.assertIn(moves["scale"], conductor.SCALES["dark"])

    def test_tempo_and_harmony_rules(self):
        sig = {"bpm": 60.0, "groove": 0.6, "bars": 4, "step_s": 8.0, "calm_s": 0.0,
               "grid_age_s": 120.0}
        self.assertEqual(conductor.decide(conductor.TEMPO_RULES, sig),
                         {"step_s": 8.0, "grid": 0.5})          # 16 s folds to the 8 s octave
        self.assertEqual(conductor.decide(conductor.TEMPO_RULES, dict(sig, groove=0.35)), {})
        self.assertEqual(conductor.decide(conductor.TEMPO_RULES,
                         dict(sig, groove=0.1, calm_s=40.0)), {"step_s": 12.0, "grid": 1.0})
        self.assertEqual(conductor.decide(conductor.TEMPO_RULES,
                         dict(sig, groove=0.1, grid_age_s=10.0)), {})
        self.assertEqual(conductor.decide(conductor.HARMONY_RULES,
                         {"tense": True, "releasing": False}, first=True), {"chord_override": "E"})
        self.assertEqual(conductor.decide(conductor.HARMONY_RULES,
                         {"tense": False, "releasing": True}, first=True), {"chord_override": "A"})

    def test_every_rule_has_a_name(self):
        for table in (conductor.EVENT_RULES, conductor.HARMONY_RULES, conductor.MOOD_RULES,
                      conductor.SECTION_TRIGGER_RULES, conductor.SECTION_RULES,
                      conductor.TEMPO_RULES, conductor.LOUDNESS_RULES, conductor.DENSITY_RULES):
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


class ModeTests(unittest.TestCase):
    def test_a_minor_progression_holds_a_minor_tonic(self):
        minor = {"steps": ["Am", "G", "F", "E"]}
        self.assertEqual(conductor.in_mode("A", minor), "Am")
        self.assertEqual(conductor.in_mode("E", minor), "E")          # V stays major
        self.assertEqual(conductor.in_mode("A", {"steps": ["A", "E", "F#m", "D"]}), "A")
        self.assertEqual(conductor.in_mode("A", None), "A")


class MotifModeTests(unittest.TestCase):
    def test_minor_progression_keeps_motifs_minor_over_its_major_v(self):
        import event
        from unittest import mock
        e_major = [4, 8, 11]
        with mock.patch.object(event, "_minor_progression", return_value=True):
            self.assertEqual(sorted(event._motif_pcs(e_major)), sorted(event.music.SCALES["A_minor_pent"][0]))
        with mock.patch.object(event, "_minor_progression", return_value=False):
            self.assertEqual(sorted(event._motif_pcs(e_major)), sorted(event.music.SCALES["A_pent"][0]))
            self.assertEqual(sorted(event._motif_pcs([5, 9, 0])), sorted(event.music.SCALES["A_minor_pent"][0]))


if __name__ == "__main__":
    unittest.main()
