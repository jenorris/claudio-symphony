import tests  # noqa: F401  (first: isolates CLAUDIO_HOME before any app import)
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import config_store
import event
import session_names


class SessionNameTests(unittest.TestCase):
    def test_slug_is_stable_and_readable(self):
        a = session_names.slug("conv-123")
        self.assertEqual(a, session_names.slug("conv-123"))
        adj, noun = a.split("-")
        self.assertIn(adj, session_names.ADJECTIVES)
        self.assertIn(noun, session_names.NOUNS)
        self.assertEqual(session_names.slug(""), "—")

    def test_random_preset_skips_song_kits_and_is_stable(self):
        names = ["whittle", "meadow", "dnb", "lofi", "studio", "synthwave"]
        picks = {session_names.random_preset(f"s{i}", names) for i in range(200)}
        self.assertEqual(picks, {"whittle", "meadow"})
        self.assertEqual(session_names.random_preset("x", names),
                         session_names.random_preset("x", names))


class ConfigTests(unittest.TestCase):
    def test_defaults_and_bad_values(self):
        self.assertEqual(config_store.session_ttl_s({}), 600)
        self.assertEqual(config_store.session_ttl_s({"session_ttl_s": "junk"}), 600)
        self.assertEqual(config_store.session_ttl_s({"session_ttl_s": 5}), 60)
        self.assertEqual(config_store.new_session_mode({}), "default")
        self.assertEqual(config_store.new_session_mode({"new_session_preset": "nope"}), "default")
        self.assertEqual(config_store.new_session_mode({"new_session_preset": "random"}), "random")


class ResolveTests(unittest.TestCase):
    def _run(self, cfg, rules=None):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        patches = [
            mock.patch.object(event, "SESSIONS_FILE", root / "sessions.json"),
            mock.patch.object(event, "TIMELINE", root / "timeline"),
            mock.patch.object(event, "read_config", return_value=cfg),
            mock.patch.object(event, "load_rules", return_value={"rules": rules or []}),
            mock.patch.object(event, "active_preset_name", return_value="whittle"),
            mock.patch.object(event.preset_store, "list_names",
                              return_value=["whittle", "meadow", "glow", "dnb"]),
            mock.patch.object(event.preset_store, "source_dir", return_value=root),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return root

    def test_default_mode_uses_global_default(self):
        self._run({})
        self.assertEqual(event.resolve_preset("s1", ""), ("whittle", "default"))

    def test_random_mode_picks_and_records_per_session(self):
        root = self._run({"new_session_preset": "random"})
        preset, source = event.resolve_preset("s1", "")
        self.assertEqual(source, "random")
        self.assertIn(preset, {"whittle", "meadow", "glow"})
        event.update_session_record("s1", "", "SessionStart", preset, source)
        rec = json.loads((root / "sessions.json").read_text())["active"]["s1"]
        self.assertEqual(rec["preset_random"], preset)
        self.assertEqual(event.resolve_preset("s1", ""), (preset, "random"))

    def test_rules_beat_random(self):
        self._run({"new_session_preset": "random"}, rules=[{"pattern": "*", "preset": "glow"}])
        self.assertEqual(event.resolve_preset("s1", "/x")[0], "glow")

    def test_idle_sessions_pruned_after_ttl(self):
        root = self._run({"session_ttl_s": 120})
        event.update_session_record("old", "", "SessionStart", "whittle", "default")
        data = json.loads((root / "sessions.json").read_text())
        data["active"]["old"]["last_seen"] = time.time() - 300
        (root / "sessions.json").write_text(json.dumps(data))
        event.update_session_record("new", "", "SessionStart", "whittle", "default")
        active = json.loads((root / "sessions.json").read_text())["active"]
        self.assertEqual(set(active), {"new"})


class RecentSparkTests(unittest.TestCase):
    def test_recent_returns_times_inside_window_only(self):
        import timeline
        now = 10_000.0
        score = {"start": now - 100, "events": [
            {"t": 0}, {"t": 60},            # older than the 30 s window: ignored
            {"t": 75}, {"t": 99.5},
        ]}
        with mock.patch.object(timeline, "read_session", return_value=score):
            r = timeline.recent("s", window_s=30, now=now)
        self.assertEqual(r["times"], [now - 25, now - 0.5])
        self.assertEqual(r["count"], 2)
        self.assertEqual(r["now"], now)
        with mock.patch.object(timeline, "read_session", return_value=None):
            self.assertIsNone(timeline.recent("s"))

if __name__ == "__main__":
    unittest.main()
