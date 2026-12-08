import unittest
from unittest import mock

import otlp_adapter
import spans
import working


def span(event, session="s1"):
    return spans.SpanEvent(name=event, attributes={
        "gen_ai.conversation.id": session, spans.EVENT_ATTR: event})


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TrackerTests(unittest.TestCase):
    def make(self, **cfg):
        self.clock = Clock()
        self.played, self.drone = [], []
        return working.WorkTracker(
            {"working": cfg}, lambda s, g: self.played.append((spans.label(s), round(g, 3))),
            lambda: self.drone.append("on") or True, lambda: self.drone.append("off"),
            clock=self.clock)

    def test_echoes_quieter_with_growing_gaps_until_stop(self):
        t = self.make()
        t.observe(span("PreToolUse"))
        self.clock.t += 7.9; t.tick()
        self.assertEqual(self.played, [])
        self.clock.t += 0.2; t.tick()                  # 8.1 s quiet: first echo
        self.assertEqual(self.played, [("PreToolUse", 0.35)])
        self.clock.t += 8.0; t.tick()                  # next gap is 12.8 s
        self.assertEqual(len(self.played), 1)
        self.clock.t += 5.0; t.tick()
        self.assertEqual(self.played[-1], ("PreToolUse", 0.28))
        t.observe(span("Stop"))
        self.clock.t += 100; t.tick()
        self.assertEqual(len(self.played), 2)

    def test_permission_prompt_pauses_and_new_activity_resets(self):
        t = self.make()
        t.observe(span("UserPromptSubmit"))
        t.observe(span("PermissionRequest"))
        self.clock.t += 30; t.tick()
        self.assertEqual(self.played, [])
        t.observe(span("PostToolUse"))
        self.clock.t += 9; t.tick()
        self.assertEqual(self.played, [("PostToolUse", 0.35)])

    def test_late_subagent_stop_does_not_revive_idle_session(self):
        t = self.make()
        t.observe(span("PreToolUse"))
        t.observe(span("Stop"))
        t.observe(span("SubagentStop"))
        self.clock.t += 30; t.tick()
        self.assertEqual(self.played, [])

    def test_gives_up_on_dead_turns(self):
        t = self.make(give_up_s=60, max_gap_s=10)
        t.observe(span("PreToolUse"))
        for _ in range(20):
            self.clock.t += 10; t.tick()
        n = len(self.played)
        self.clock.t += 100; t.tick()
        self.assertEqual(len(self.played), n)
        self.assertEqual(t.busy, {})

    def test_pulse_echoes_busy_session_only(self):
        t = self.make()
        t.pulse(span(working.PULSE_EVENT))
        self.assertEqual(self.played, [])
        t.observe(span("PreToolUse"))
        t.pulse(span(working.PULSE_EVENT))
        self.assertEqual(self.played, [("PreToolUse", 0.35)])

    def test_drone_mode_holds_then_lingers(self):
        t = self.make(mode="drone", drone_linger_s=10)
        t.observe(span("PreToolUse"))
        self.clock.t += 9; t.tick()
        self.assertEqual(self.drone, ["on"])
        self.assertEqual(self.played, [])
        t.observe(span("Stop"))
        self.clock.t += 5; t.tick()
        self.assertEqual(self.drone, ["on"])
        self.clock.t += 6; t.tick()
        self.assertEqual(self.drone, ["on", "off"])

    def test_off_and_bad_config(self):
        t = self.make(mode="off")
        t.observe(span("PreToolUse"))
        self.clock.t += 60; t.tick()
        self.assertEqual(self.played, [])
        s = working.settings({"working": {"mode": "loud", "first_gap_s": "x", "bogus": 1}})
        self.assertEqual(s, working.DEFAULTS)


class EventGainTests(unittest.TestCase):
    def test_event_gain_lookup_and_clamp(self):
        import event
        cfg = {"event_gain": {"PreToolUse": 2.0, "Stop": 9, "Bad": "x"}}
        self.assertEqual(event.event_gain("PreToolUse", cfg), 2.0)
        self.assertEqual(event.event_gain("Stop", cfg), 4.0)
        self.assertEqual(event.event_gain("Bad", cfg), 1.0)
        self.assertEqual(event.event_gain("PostToolUse", cfg), 1.0)
        self.assertEqual(event.event_gain("PreToolUse", {}), 1.0)


class GestureTests(unittest.TestCase):
    def tool(self, event, tool, **attrs):
        return spans.SpanEvent(name=event, attributes={
            "gen_ai.conversation.id": "s1", spans.EVENT_ATTR: event,
            "gen_ai.tool.name": tool, **attrs})

    def test_gap_grows_with_duration_and_caps(self):
        g = otlp_adapter.gesture_gap_s
        quick = g(self.tool("PostToolUse", "a", duration_ms=50))
        slow = g(self.tool("PostToolUse", "a", duration_ms=30000))
        self.assertLess(quick, slow)
        self.assertAlmostEqual(quick, 0.168, places=2)
        self.assertLessEqual(g(self.tool("PostToolUse", "a", duration_ms=1e9)), 0.6)
        self.assertEqual(g(self.tool("PostToolUse", "a")), 0.2)

    def test_pairs_reordered_and_end_answers_start(self):
        calls = []
        def sink(s, **kw):
            calls.append((spans.label(s), _call(s), kw))
            return 60 if spans.label(s) == "PreToolUse" else None
        _call = otlp_adapter._call_id
        r = otlp_adapter.Receiver(otlp_adapter.settings({}), sink)
        r.limiter.allow = lambda s: True
        evs = [self.tool("PostToolUse", "x", duration_ms=50), self.tool("Stop", ""),
               self.tool("PreToolUse", "x"), self.tool("PreToolUse", "lonely")]
        with mock.patch.object(otlp_adapter, "spans_from_otlp", return_value=evs):
            r.ingest({}, "traces")
        self.assertEqual([(c[0], c[1]) for c in calls],
                         [("PreToolUse", "s1|x"), ("PostToolUse", "s1|x"), ("Stop", ""),
                          ("PreToolUse", "s1|lonely")])
        self.assertEqual(calls[0][2], {})
        self.assertEqual(calls[1][2]["answer_to"], 60)
        self.assertGreater(calls[1][2]["extra_delay_s"], 0.1)
        self.assertEqual(calls[3][2], {})
        # a later batch's end for "lonely" answers the remembered start, no extra gap
        with mock.patch.object(otlp_adapter, "spans_from_otlp",
                               return_value=[self.tool("PostToolUse", "lonely")]):
            r.ingest({}, "traces")
        self.assertEqual(calls[4][2], {"answer_to": 60})

    def test_answer_nudge(self):
        import event
        self.assertEqual(event.answer_nudge(64, 60), 0)    # already a major third
        self.assertEqual(event.answer_nudge(66, 60), 1)    # F# -> G (fifth)
        self.assertIn(event.answer_nudge(61, 60), (2, -2))
        self.assertEqual((61 + event.answer_nudge(61, 60) - 60) % 12 in (3, 4, 7), True)


class VoiceSettingsTests(unittest.TestCase):
    def test_trigger_uses_voice_gain_not_global(self):
        import event
        preset = {"voices": {"v": {"gain": 0.2, "mioi": 0.0}}, "master_gain": 0.5}
        played = []
        with mock.patch.object(event, "check_mioi", return_value=(True, 0.0)), \
             mock.patch.object(event, "melodic_pick", return_value=("x_m60.wav", 0)), \
             mock.patch.object(event, "read_config", return_value={"gain": 0.9}), \
             mock.patch.object(event.song_mod, "quant_delay", return_value=0.0), \
             mock.patch.object(event, "play", side_effect=lambda s, g, **k: played.append(g)):
            event.trigger("p", preset, "v")
        self.assertAlmostEqual(played[0], 0.2 * 0.5)


class ReceiverWiringTests(unittest.TestCase):
    def test_pulse_events_go_to_tracker_not_sink(self):
        sunk, seen, pulsed = [], [], []

        class FakeTracker:
            def observe(self, s): seen.append(spans.label(s))
            def pulse(self, s): pulsed.append(spans.label(s))

        cfg = otlp_adapter.settings({})
        r = otlp_adapter.Receiver(cfg, sunk.append, tracker=FakeTracker())
        r.limiter.allow = lambda s: True
        body = {"resourceLogs": [{"resource": {"attributes": []}, "scopeLogs": [{"logRecords": [
            {"timeUnixNano": "1", "attributes": [
                {"key": "event.name", "value": {"stringValue": "api_request"}},
                {"key": "session.id", "value": {"stringValue": "s1"}}]}]}]}]}
        r.cfg = dict(cfg, log_map={"api_request": working.PULSE_EVENT})
        r.ingest(body, "logs")
        self.assertEqual(pulsed, [working.PULSE_EVENT])
        self.assertEqual(sunk, [])
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
