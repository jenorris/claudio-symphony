import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import math
import unittest
from pathlib import Path
from unittest import mock

import event
import orchestra
import spans
import working

A_PENT = [57, 59, 61, 64, 66, 69, 71, 73, 76, 78, 81]


def span(label, session="s1", tool=None):
    attrs = {"gen_ai.conversation.id": session, spans.EVENT_ATTR: label}
    if tool:
        attrs[spans.TOOL_ATTRS[0]] = tool
    return spans.SpanEvent(name=label, attributes=attrs)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class PagerTests(unittest.TestCase):
    def make(self, **cfg):
        self.clock = Clock()
        self.pages = []
        return working.WorkTracker(
            {"working": cfg}, lambda s, g: None, clock=self.clock,
            play_page=lambda s, g, n: self.pages.append((s.session, round(g, 3), n)))

    def run_for(self, t, seconds, step=1.0):
        for _ in range(int(seconds / step)):
            self.clock.t += step
            t.tick()

    def test_a_permission_prompt_pages_after_a_pause_with_growing_gaps(self):
        t = self.make()
        t.observe(span("PermissionRequest"))
        self.run_for(t, 19)
        self.assertEqual(self.pages, [])
        self.run_for(t, 1)
        self.assertEqual(len(self.pages), 1)                 # at 20 s
        self.run_for(t, 29)
        self.assertEqual(len(self.pages), 1)
        self.run_for(t, 1)
        self.assertEqual(len(self.pages), 2)                 # +30 s
        self.run_for(t, 45)
        self.assertEqual(len(self.pages), 3)                 # +45 s
        gains = [g for _, g, _ in self.pages]
        self.assertEqual(gains, sorted(gains))               # a little more insistent

    def test_gaps_and_gain_are_capped(self):
        t = self.make()
        t.observe(span("Notification"))
        self.run_for(t, 1200, step=2.0)
        times = []
        t2 = self.make()
        t2.observe(span("Notification"))
        last = None
        for _ in range(1200):
            self.clock.t += 1
            before = len(self.pages)
            t2.tick()
            if len(self.pages) > before:
                if last is not None:
                    times.append(self.clock.t - last)
                last = self.clock.t
        self.assertLessEqual(max(times), 120)
        self.assertLessEqual(max(g for _, g, _ in self.pages), 1.1)

    def test_any_other_activity_answers_the_page(self):
        for answer in ("PostToolUse", "UserPromptSubmit", "Stop", "SessionEnd", "PreToolUse"):
            with self.subTest(answer=answer):
                t = self.make()
                t.observe(span("PermissionRequest"))
                self.run_for(t, 10)
                t.observe(span(answer))
                self.run_for(t, 300)
                self.assertEqual(self.pages, [])

    def test_bookkeeping_events_do_not_answer_it(self):
        t = self.make()
        t.observe(span("Notification"))
        t.observe(span("SubagentStop"))
        t.observe(span("PreCompact"))
        self.run_for(t, 20)
        self.assertEqual(len(self.pages), 1)

    def test_a_working_pulse_answers_it(self):
        t = self.make()
        t.observe(span("Notification"))
        t.pulse(span("Working"))
        self.run_for(t, 60)
        self.assertEqual(self.pages, [])

    def test_ask_tools_page_and_their_answer_clears(self):
        t = self.make()
        t.observe(span("PreToolUse", tool="AskUserQuestion"))
        self.run_for(t, 20)
        self.assertEqual(len(self.pages), 1)
        t.observe(span("PostToolUse", tool="AskUserQuestion"))
        self.run_for(t, 300)
        self.assertEqual(len(self.pages), 1)
        t.observe(span("PreToolUse", tool="Read"))           # an ordinary tool never pages
        self.run_for(t, 60)
        self.assertEqual(len(self.pages), 1)

    def test_one_page_covers_several_waiting_sessions(self):
        t = self.make()
        t.observe(span("PermissionRequest", "a"))
        self.clock.t += 3
        t.observe(span("Notification", "b"))
        self.run_for(t, 60)
        self.assertEqual(self.pages[0][2], 2)                # it knows two are waiting
        stamps = []
        t2 = self.make()
        t2.observe(span("PermissionRequest", "a"))
        self.clock.t += 3
        t2.observe(span("Notification", "b"))
        for _ in range(200):
            self.clock.t += 1
            before = len(self.pages)
            t2.tick()
            if len(self.pages) > before:
                stamps.append(self.clock.t)
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertGreaterEqual(min(gaps), 6)                # never two pages at once

    def test_gives_up_and_can_be_turned_off(self):
        t = self.make()
        t.observe(span("Notification"))
        self.run_for(t, 1800, step=5.0)
        n = len(self.pages)
        self.run_for(t, 600, step=5.0)
        self.assertEqual(len(self.pages), n)
        off = self.make(page_first_s=0)
        off.observe(span("Notification"))
        self.run_for(off, 300)
        self.assertEqual(self.pages, [])

    def test_pages_play_even_when_echoes_are_off(self):
        t = self.make(mode="off")
        t.observe(span("PermissionRequest"))
        self.run_for(t, 20)
        self.assertEqual(len(self.pages), 1)


class FigureTests(unittest.TestCase):
    def test_rises_root_fifth_ninth_and_octave(self):
        pool = list(range(55, 84))                         # a 57-81 voice, ±2
        notes = [orchestra.page_target(i, pool, [9, 4]) for i in range(4)]
        self.assertEqual(notes[0] % 12, 9)
        self.assertEqual([n - notes[0] for n in notes], [0, 7, 14, 12])
        self.assertIsNone(orchestra.page_target(0, [], [9]))

    def test_the_shape_depends_on_the_voice_not_the_chord(self):
        for lo, hi, want in ((55, 83, [0, 7, 14]), (55, 78, [0, 5, 7])):
            pool = list(range(lo, hi + 1))
            for root in range(12):
                notes = [orchestra.page_target(i, pool, [root]) for i in range(3)]
                self.assertEqual([n - notes[0] for n in notes], want, (lo, hi, root))

    def test_a_narrow_voice_gets_the_compact_figure(self):
        pool = list(range(74, 95))                         # A only at 81 and 93
        notes = [orchestra.page_target(i, pool, [9, 4]) for i in range(4)]
        self.assertEqual(notes[0], 81)
        self.assertEqual([n - notes[0] for n in notes], [0, 5, 7, 12])

    def test_follows_the_chord(self):
        pool = list(range(48, 90))
        self.assertEqual(orchestra.page_target(0, pool, [2, 9]) % 12, 2)   # D chord


class PlayPageTests(unittest.TestCase):
    PRESET = {"voices": {"bell": {"gain": 0.5}, "tap": {"gain": 0.5}},
              "events": {"Notification": {"default": "bell"}, "PreToolUse": {"default": "tap"}}}

    def setUp(self):
        self.calls = []
        for p in (
            mock.patch.object(event, "resolve_preset", return_value=("p", "default")),
            mock.patch.object(event, "load_preset", return_value=self.PRESET),
            mock.patch.object(event, "ensure_rendered", return_value=True),
            mock.patch.object(event, "session_transpose", return_value=0),
            mock.patch.object(event.room_state, "muted", return_value=False),
            mock.patch.object(event, "trigger",
                              side_effect=lambda *a, **k: self.calls.append((a, k))),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_three_notes_on_the_alert_voice_without_rate_limit(self):
        event.play_page(span("PermissionRequest"), 0.8)
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(all(a[2] == "bell" for a, _ in self.calls))
        self.assertEqual([k["steer"] for _, k in self.calls], [("page", i) for i in range(3)])
        self.assertTrue(all(k["rate_limit"] is False for _, k in self.calls))
        delays = [k["extra_delay_s"] for _, k in self.calls]
        self.assertEqual(delays, sorted(delays))
        self.assertGreater(delays[-1], 0)

    def test_a_fourth_note_when_more_than_one_waits(self):
        event.play_page(span("PermissionRequest"), 0.8, waiting=3)
        self.assertEqual(len(self.calls), 4)

    def test_muted_pages_are_silent(self):
        with mock.patch.object(event.room_state, "muted", return_value=True):
            event.play_page(span("Notification"), 0.8)
        self.assertEqual(self.calls, [])


class PickTests(unittest.TestCase):
    def test_melodic_pick_shifts_a_sample_onto_the_page_note(self):
        import tempfile
        samples = [Path(f"/x/{i:02d}_m{m}.wav") for i, m in enumerate([57, 64, 69, 76, 81])]
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(event, "list_samples", return_value=samples), \
             mock.patch.object(event, "_melody_state_file", return_value=Path(td) / "m.json"):
            got = []
            for i in range(3):
                sample, shift = event.melodic_pick("p", "v", "v", steer=("page", i),
                                                   scale_override_roots=[9, 4])
                got.append(event._parse_midi(sample.name) + shift)
        self.assertEqual([g - got[0] for g in got], [0, 7, 14])


if __name__ == "__main__":
    unittest.main()


class NoteHeadroomTests(unittest.TestCase):
    def wav(self, seconds, level):
        import tempfile, wave
        import numpy as np
        t = np.arange(int(seconds * 44100)) / 44100
        x = (np.sin(2 * np.pi * 220 * t) * level * np.exp(-t / max(seconds / 6, 0.05)) * 32767)
        f = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        with wave.open(f.name, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(44100)
            w.writeframes(x.astype("<i2").tobytes())
        return f.name

    def test_a_loud_long_tone_is_trimmed_and_capped(self):
        import room_state
        long_loud = self.wav(6.0, 0.85)                # sustained: loud 400 ms well over -12 dB
        short = self.wav(0.3, 0.85)                    # a pluck: same peak, little energy
        g_long = room_state.note_gain(long_loud, 1.0)
        g_short = room_state.note_gain(short, 0.5)
        peak, loud = room_state.sample_stats(long_loud)
        self.assertLessEqual(g_long * peak, room_state.NOTE_PEAK_CEILING + 1e-6)
        self.assertLessEqual(loud + 20 * math.log10(g_long), room_state.NOTE_LOUD_REF_DB + 1e-6)
        self.assertAlmostEqual(g_short, 0.5)            # quiet enough: untouched, never boosted

    def test_unreadable_samples_still_get_the_ceiling(self):
        import room_state
        self.assertAlmostEqual(room_state.note_gain("/nonexistent.wav", 1.0),
                               room_state.NOTE_PEAK_CEILING / 0.8)


class WaitingListTests(unittest.TestCase):
    def test_the_waiting_list_is_published_when_it_changes(self):
        import json
        import tempfile
        clock = Clock()
        out = Path(tempfile.mkdtemp()) / "paging.json"
        t = working.WorkTracker({}, lambda s, g: None, clock=clock, state_file=out)
        t.tick()
        self.assertEqual(json.loads(out.read_text())["waiting"], [])
        t.observe(span("PermissionRequest", session="a"))
        clock.t += 5
        t.observe(span("PreToolUse", session="b", tool="AskUserQuestion"))
        t.tick()
        doc = json.loads(out.read_text())
        self.assertEqual(doc["version"], 1)
        self.assertEqual([(w["session"], w["reason"]) for w in doc["waiting"]],
                         [("a", "PermissionRequest"), ("b", "AskUserQuestion")])   # oldest first
        stamp = out.stat().st_mtime_ns
        clock.t += 1
        t.tick()
        self.assertEqual(out.stat().st_mtime_ns, stamp)                        # unchanged: not rewritten
        t.pulse(span("PostToolUse", session="a"))                              # a is working again
        t.tick()
        self.assertEqual([w["session"] for w in json.loads(out.read_text())["waiting"]], ["b"])

    def test_no_state_file_no_writes(self):
        t = working.WorkTracker({}, lambda s, g: None, clock=Clock())
        t.observe(span("Notification"))
        t.tick()                                                               # must not raise
        self.assertEqual(len(t.waiting_now()), 1)
