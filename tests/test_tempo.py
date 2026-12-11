import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import otlp_adapter
import quant
import spans
import tempo


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FoldTests(unittest.TestCase):
    def test_gaps_fold_by_octaves_into_the_band(self):
        self.assertAlmostEqual(tempo.fold(1.0), 60.0)
        self.assertAlmostEqual(tempo.fold(0.5), 60.0)      # 120 is the next octave
        self.assertAlmostEqual(tempo.fold(3.0), 80.0)      # 20 BPM x4
        self.assertAlmostEqual(tempo.fold(0.75), 80.0)

    def test_estimate_needs_enough_usable_gaps(self):
        self.assertIsNone(tempo.estimate([2.0, 2.0, 2.0]))
        self.assertIsNone(tempo.estimate([0.01, 30.0, 2.0, 2.0, 2.0]))  # junk ignored

    def test_steady_gaps_give_high_groove_and_octaves_agree(self):
        bpm, groove = tempo.estimate([3.0, 1.5, 3.0, 0.75, 6.0])        # all "80"
        self.assertAlmostEqual(bpm, 80.0, places=3)
        self.assertAlmostEqual(groove, 1.0, places=3)

    def test_wraparound_near_band_edges_averages_correctly(self):
        bpm, groove = tempo.estimate([60 / 61, 60 / 119, 60 / 61, 60 / 119])
        self.assertTrue(bpm > 115 or bpm < 63, bpm)                     # not 90
        self.assertGreater(groove, 0.9)

    def test_ragged_gaps_give_low_groove(self):
        _, groove = tempo.estimate([1.0, 1.19, 1.41, 1.68, 1.0, 1.19, 1.41, 1.68])
        self.assertLess(groove, 0.3)


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = Path(self.dir.name) / "tempo.json"
        self.clock = Clock()
        self.t = tempo.TempoTracker(self.state, clock=self.clock)

    def tearDown(self):
        self.dir.cleanup()

    def feed(self, gaps, start=500.0):
        at = start
        self.t.observe(at)
        for g in gaps:
            at += g
            self.clock.t += g
            self.t.observe(at)
        return at

    def test_tracks_event_times_not_arrival_and_writes_state(self):
        last = self.feed([2.5] * 6)                 # 24 BPM -> 96
        snap = json.loads(self.state.read_text())
        self.assertAlmostEqual(snap["bpm"], 96.0, places=1)
        self.assertEqual(snap["anchor"], last)
        self.assertEqual(tempo.read_live(self.state, now=self.clock.t)["bpm"], snap["bpm"])

    def test_same_gesture_onsets_do_not_add_gaps(self):
        self.feed([2.5] * 6)
        n = len(self.t.onsets)
        self.t.observe(self.t.onsets[-1] + 0.05)
        self.assertEqual(len(self.t.onsets), n)

    def test_smoothing_moves_gradually_then_goes_stale(self):
        last = self.feed([2.5] * 6)                 # 96
        self.feed([3.0] * 3, start=last + 3.0)      # toward 80
        mid = self.t.snapshot()["bpm"]
        self.assertTrue(80.0 < mid < 96.0, mid)
        self.clock.t += tempo.STALE_S + 1
        self.assertIsNone(self.t.snapshot()["bpm"])
        self.assertIsNone(tempo.read_live(self.state, now=self.clock.t))


class GridTests(unittest.TestCase):
    def test_follow_uses_live_tempo_and_anchor(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tempo.json"
            f.write_text(json.dumps({"bpm": 80.0, "groove": 0.9, "anchor": 100.0,
                                     "updated": 10_000.0}))
            cfg = {"quant": {"enabled": True, "bpm": 120, "grid": 1.0, "follow": True}}
            with mock.patch.object(quant, "TEMPO_FILE", f), \
                 mock.patch.object(quant.config_store, "load", return_value=cfg), \
                 mock.patch("tempo.time.time", return_value=10_000.0):
                q = quant.quant_settings()
            self.assertEqual((q["bpm"], q["anchor"]), (80.0, 100.0))
            with mock.patch("quant.time.time", return_value=100.0 + 0.75 * 3 + 0.5):
                self.assertAlmostEqual(quant.quant_delay_for(q), 0.25)   # 0.75 s cells

    def test_follow_off_or_stale_keeps_fixed_bpm(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tempo.json"
            f.write_text(json.dumps({"bpm": 80.0, "anchor": 1.0, "updated": 0.0}))
            for follow in (False, True):
                cfg = {"quant": {"enabled": True, "bpm": 120, "follow": follow}}
                with mock.patch.object(quant, "TEMPO_FILE", f), \
                     mock.patch.object(quant.config_store, "load", return_value=cfg):
                    q = quant.quant_settings()
                self.assertEqual(q["bpm"], 120.0)
                self.assertNotIn("anchor", q)


class ReceiverTests(unittest.TestCase):
    def test_kept_events_feed_tempo_with_span_end_time(self):
        seen = []
        tracker = mock.Mock(observe=lambda t: seen.append(t))
        cfg = dict(otlp_adapter.DEFAULTS) if hasattr(otlp_adapter, "DEFAULTS") \
            else otlp_adapter.settings({})
        r = otlp_adapter.Receiver(cfg, lambda *a, **k: None, tempo=tracker)
        body = {"resourceSpans": [{"scopeSpans": [{"spans": [
            {"name": "execute_tool", "startTimeUnixNano": "1000000000",
             "endTimeUnixNano": "3500000000", "parentSpanId": "ab",
             "attributes": [{"key": "gen_ai.operation.name",
                             "value": {"stringValue": "execute_tool"}}]}]}]}]}
        r.ingest(body)
        self.assertEqual(seen, [3.5])


if __name__ == "__main__":
    unittest.main()
