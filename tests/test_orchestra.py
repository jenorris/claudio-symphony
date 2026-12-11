import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import time
import unittest
from unittest import mock

import conductor
import daypart
import event
import orchestra
import spans

A_PENT = [57, 59, 61, 64, 66, 69, 71, 73, 76, 78, 81]
BASS = [33, 35, 37, 40, 42, 45, 47, 49, 52]
ROLES = {"pulse": "tap", "melody": "lead", "bell": "chime", "bass": None}
ENS = [("anchor", dict(ROLES, bass="bass")), ("second", dict(ROLES, melody="lead2")),
       ("third", dict(ROLES, bell="glass"))]


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class PlanTests(unittest.TestCase):
    def test_roles_by_rank_cycle_after_four(self):
        self.assertEqual([orchestra.role_for(i) for i in range(6)],
                         ["lead", "counter", "bass", "bells", "counter", "bells"])

    def test_lead_alerts_and_lifecycle_play_the_kit(self):
        self.assertIs(orchestra.plan("lead", "PostToolUse", 1.0, ENS), orchestra.KIT)
        for slot in ("Notification", "PermissionRequest", "PostToolUseFailure", "SessionStart"):
            for role in ("counter", "bass", "bells"):
                self.assertIs(orchestra.plan(role, slot, 1.0, ENS), orchestra.KIT, (role, slot))

    def test_counter_answers_tool_ends_and_joins_tool_starts_when_busy(self):
        self.assertEqual(orchestra.plan("counter", "PostToolUse", 0.0, ENS),
                         ("second", "lead2", "harmony"))
        self.assertIsNone(orchestra.plan("counter", "PreToolUse", 0.1, ENS))
        self.assertEqual(orchestra.plan("counter", "PreToolUse", 0.8, ENS)[2], "harmony")
        self.assertEqual(orchestra.plan("counter", "Stop", 0.0, ENS)[2], "cadence")

    def test_bass_rests_on_tool_starts_and_finds_a_bass_voice(self):
        self.assertIsNone(orchestra.plan("bass", "PreToolUse", 1.0, ENS))
        self.assertEqual(orchestra.plan("bass", "PostToolUse", 0.5, ENS), ("anchor", "bass", "root"))
        no_bass = [(n, dict(r, bass=None)) for n, r in ENS]
        self.assertEqual(orchestra.plan("bass", "PostToolUse", 0.5, no_bass), ("anchor", "lead", "root"))

    def test_bells_thin_out_when_the_room_is_calm(self):
        self.assertIsNone(orchestra.plan("bells", "PostToolUse", 0.1, ENS))
        self.assertEqual(orchestra.plan("bells", "PostToolUse", 0.5, ENS), ("third", "glass", None))
        self.assertEqual(orchestra.plan("bells", "Stop", 0.0, ENS), ("third", "glass", "cadence"))

    def test_a_small_ensemble_wraps(self):
        self.assertEqual(orchestra.plan("bells", "Stop", 0.0, ENS[:1])[0], "anchor")

    def test_levels_swell_with_intensity_and_extras_start_softer(self):
        for role in orchestra.LEVELS:
            self.assertLess(orchestra.level(role, 0.0), orchestra.level(role, 1.0))
        self.assertLess(orchestra.level("counter", 0.0), orchestra.level("lead", 0.0))
        self.assertEqual(orchestra.level("lead", 5.0), orchestra.level("lead", 1.0))

    def test_motif_notes_crescendo(self):
        gains = [orchestra.phrase_gain(("motif", "Read", i, 0, 0)) for i in range(3)]
        self.assertEqual(gains, sorted(gains))
        self.assertEqual(orchestra.phrase_gain(("cadence", "home")), 1.0)
        self.assertEqual(orchestra.phrase_gain(None), 1.0)


class TargetTests(unittest.TestCase):
    def test_harmony_sits_a_third_or_sixth_below_the_lead(self):
        for ref in (69, 73, 76, 78):
            m = orchestra.harmony_target(ref, A_PENT)
            self.assertIn((ref - m) % 12, orchestra.HARMONY_INTERVALS)
            self.assertTrue(ref - 12 <= m < ref)
        m = orchestra.harmony_target(71, A_PENT)                 # B: no third/sixth in A pent
        self.assertIn((71 - m) % 12, orchestra.OPEN_INTERVALS)

    def test_harmony_voice_leads_from_its_last_note(self):
        self.assertEqual(orchestra.harmony_target(81, A_PENT, near=79), 78)
        self.assertEqual(orchestra.harmony_target(81, A_PENT, near=72), 73)

    def test_harmony_any_octave_and_nothing_to_answer(self):
        self.assertIn(orchestra.harmony_target(81, BASS) % 12, {(81 - i) % 12 for i in (3, 4, 8, 9)})
        self.assertIsNone(orchestra.harmony_target(None, A_PENT))
        self.assertIsNone(orchestra.harmony_target(69, []))

    def test_root_then_fifth(self):
        roots = [9, 4]
        self.assertEqual(orchestra.root_target(False, BASS, roots) % 12, 9)
        self.assertEqual(orchestra.root_target(True, BASS, roots, near=45), 40)
        self.assertIsNone(orchestra.root_target(False, [34], roots))

    def test_voice_roles_from_the_event_map_and_registers(self):
        roles = orchestra.voice_roles(
            {"PreToolUse": "tap", "PostToolUse": "lead", "Stop": "chime"},
            {"tap": None, "lead": (57, 81), "chime": (69, 88), "bass": (33, 52),
             "pizz": (45, 64)})
        self.assertEqual(roles, {"pulse": "tap", "melody": "lead", "bell": "chime", "bass": "bass"})
        roles = orchestra.voice_roles({"PostToolUse": "drop"},
                                      {"drop": None, "sine": (60, 84), "hi": (72, 90)})
        self.assertEqual(roles["melody"], "sine")          # unpitched melody: first mid voice
        self.assertIsNone(roles["bass"])


class StateTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.o = orchestra.Orchestra(clock=self.clock)

    def test_ranks_by_joining_and_promotes_when_the_lead_leaves(self):
        for sid in ("a", "b", "c"):
            self.o.observe(sid)
            self.clock.t += 1
        self.assertEqual(self.o.roster(), {"a": "lead", "b": "counter", "c": "bass"})
        self.clock.t = 1100.0
        self.o.observe("b")
        self.o.observe("c")
        self.clock.t = 1000.0 + orchestra.ACTIVE_S + 5       # a goes quiet past ACTIVE_S
        self.assertEqual(self.o.role("b"), "lead")
        self.assertEqual(self.o.role("c"), "counter")
        self.assertEqual(self.o.role("stranger"), "lead")

    def test_unranked_events_count_toward_intensity_only(self):
        self.o.observe("pinned", ranked=False)
        self.clock.t += 1
        self.assertEqual(self.o.roster(), {})
        self.assertGreater(self.o.intensity(), 0.0)

    def test_intensity_rises_fast_and_falls_slowly(self):
        for _ in range(30):                                   # 60 events/min for 15 s
            self.o.observe("a")
            self.clock.t += 0.5
        peak = self.o.intensity()
        self.assertGreater(peak, 0.8)
        self.clock.t += 10                                    # 10 s of quiet
        after = self.o.intensity()
        self.assertGreater(after, 0.4 * peak)
        self.clock.t += 300
        self.assertLess(self.o.intensity(), 0.05)

    def test_lead_note_is_answered_once_per_session_while_fresh(self):
        self.o.heard_lead(69)
        self.assertEqual(self.o.lead_ref("b"), 69)
        self.assertIsNone(self.o.lead_ref("b"))              # no repeats: walk freely
        self.assertEqual(self.o.lead_ref("c"), 69)
        self.o.heard_lead(69)                                # a new note, same pitch
        self.assertEqual(self.o.lead_ref("b"), 69)
        self.o.heard_lead(73)
        self.clock.t += orchestra.LEAD_FRESH_S + 1
        self.assertIsNone(self.o.lead_ref("b"))

    def test_bass_alternates_per_session(self):
        self.assertEqual([self.o.flip("a") for _ in range(3)], [False, True, False])
        self.assertFalse(self.o.flip("b"))


class DaypartTests(unittest.TestCase):
    def at(self, hour, yday=100):
        return time.struct_time((2026, 4, 10, hour, 30, 0, 4, yday, 0))

    def test_parts_cover_the_day(self):
        want = {3: "night", 7: "morning", 12: "midday", 15: "afternoon", 19: "evening", 23: "night"}
        for hour, name in want.items():
            with mock.patch.object(daypart, "_local", return_value=self.at(hour)):
                self.assertEqual(daypart.part(), name, hour)

    def test_family_rotates_by_day_and_honours_overrides(self):
        fams = ["wood", "bells", "strings", "keys", "air", "sparse"]
        with mock.patch.object(daypart, "_local", return_value=self.at(8, 100)):
            a = daypart.family_for(fams)
        with mock.patch.object(daypart, "_local", return_value=self.at(8, 101)):
            b = daypart.family_for(fams)
        self.assertEqual({a, b}, {"bells", "air"})
        with mock.patch.object(daypart, "_local", return_value=self.at(8)):
            self.assertEqual(daypart.family_for(fams, overrides={"morning": ["keys"]}), "keys")
            self.assertEqual(daypart.family_for(["wood"]), "wood")      # fallback
            self.assertIsNone(daypart.family_for([]))

    def test_evenings_are_lower_and_slower_than_mornings(self):
        m, e = daypart.PROFILES["morning"], daypart.PROFILES["evening"]
        self.assertGreater(m["register"], e["register"])
        self.assertLess(m["chord_scale"], e["chord_scale"])
        for prof in daypart.PROFILES.values():
            for prog in prof["progressions"]:
                self.assertIn(prog, conductor.music.PROGRESSIONS)
            for sc in prof["scales"]:
                self.assertIn(sc, conductor.music.SCALES)

    def test_register_leans_the_motif(self):
        pool = list(range(48, 96, 2))
        self.assertGreater(conductor.motif_target("Read", 0, pool, 0, 1),
                           conductor.motif_target("Read", 0, pool, 0, 0))
        self.assertLess(conductor.motif_target("Read", 0, pool, 0, -1),
                        conductor.motif_target("Read", 0, pool, 0, 0))

    def test_sections_pick_the_day_parts_material_unless_dark(self):
        c = conductor.Conductor({}, clock=Clock())
        with mock.patch.object(daypart, "part", return_value="night"):
            moves = c._section_changes(1, "neutral")
            self.assertIn(moves["preset"], daypart.PROFILES["night"]["progressions"])
            dark = c._section_changes(1, "dark")
            self.assertIn(dark["preset"], conductor.PROGRESSIONS["dark"])


class OrchestrateTests(unittest.TestCase):
    """event._orchestrate: role plans become a preset, voice and steer."""

    def setUp(self):
        self.clock = Clock()
        self.o = orchestra.Orchestra(clock=self.clock)
        presets = {n: {"voices": {v: {} for v in ("tap", "lead", "lead2", "chime", "glass", "bass")}}
                   for n, _ in ENS}
        ens = [(n, presets[n], r) for n, r in ENS]
        p = mock.patch.object(event, "_room_ensemble", return_value=ens)
        p.start()
        self.addCleanup(p.stop)

    def span(self, slot, session="s2"):
        return spans.SpanEvent(name=slot, attributes={
            "gen_ai.conversation.id": session, spans.EVENT_ATTR: slot,
            spans.TOOL_ATTRS[0]: "Read"})

    def test_counter_harmonises_the_last_lead_note(self):
        self.o.heard_lead(76)
        name, _, voice, steer = event._orchestrate(self.o, "counter", self.span("PostToolUse"), None)
        self.assertEqual((name, voice, steer), ("second", "lead2", ("harmony", 76)))

    def test_counter_without_a_fresh_lead_walks_freely(self):
        self.assertIsNone(event._orchestrate(self.o, "counter", self.span("PostToolUse"), None)[3])

    def test_bass_alternates_and_opens_turns_on_the_root(self):
        steers = [event._orchestrate(self.o, "bass", self.span("PostToolUse"), None)[3]
                  for _ in range(2)]
        self.assertEqual(steers, [("root", False), ("root", True)])
        self.assertEqual(event._orchestrate(self.o, "bass", self.span("Stop"), None)[3],
                         ("root", False))
        self.assertIsNone(event._orchestrate(self.o, "bass", self.span("PreToolUse"), None))

    def test_cadence_roles_keep_the_conductors_cadence(self):
        out = event._orchestrate(self.o, "bells", self.span("Stop"), ("cadence", "home"))
        self.assertEqual(out[3], ("cadence", "home"))

    def test_missing_voice_falls_back_to_the_kit(self):
        with mock.patch.object(event, "_room_ensemble",
                               return_value=[(n, {"voices": {}}, r) for n, r in ENS]):
            self.assertIs(event._orchestrate(self.o, "counter", self.span("PostToolUse"), None),
                          orchestra.KIT)


class HarmonyPickTests(unittest.TestCase):
    def test_melodic_pick_lands_the_counter_under_the_lead(self):
        from pathlib import Path
        samples = [Path(f"/x/{i:02d}_m{m}.wav") for i, m in enumerate(A_PENT)]
        with mock.patch.object(event, "list_samples", return_value=samples), \
             mock.patch.object(event, "_melody_state_file",
                               return_value=Path(self.tmp()) / "m.json"):
            sample, shift = event.melodic_pick("p", "v", "v", steer=("harmony", 76))
        played = event._parse_midi(sample.name) + shift
        self.assertIn(76 - played, (3, 4, 8, 9))

    def tmp(self):
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return d.name


if __name__ == "__main__":
    unittest.main()
