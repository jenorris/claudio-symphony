import tests  # noqa: F401  (first: isolates CLAUDIO_HOME before any app import)
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import config_store
import event
import rooms

ROOMS = {
    "order": ["wood", "bells"],
    "families": {"wood": ["a", "b", "c"], "bells": ["x", "y"], "ghost": ["nope"]},
    "pitches": [0, 7, -5],
}
NAMES = ["a", "b", "c", "x", "y"]
TTL = 600


def seat_of(doc, sid):
    s = doc["active"][sid]["room_seat"]
    return s["family"], s["preset"], s["transpose"]


class SeatOrderTests(unittest.TestCase):
    def test_every_preset_pitch_pair_once_neighbours_differ(self):
        seats = rooms.seats(ROOMS, "wood", NAMES)
        pairs = [(s["preset"], s["transpose"]) for s in seats]
        self.assertEqual(pairs[:3], [("a", 0), ("b", 7), ("c", -5)])
        self.assertEqual(len(set(pairs)), 9)

    def test_missing_presets_and_families_are_skipped(self):
        self.assertEqual(rooms.order(ROOMS, NAMES), ["wood", "bells"])
        self.assertEqual([s["preset"] for s in rooms.seats(ROOMS, "wood", ["a", "c"])][:2], ["a", "c"])

    def test_transpose_is_clamped(self):
        r = dict(ROOMS, pitches=[0, 40, "junk"])
        self.assertEqual({s["transpose"] for s in rooms.seats(r, "bells", NAMES)}, {0, 12})

    def test_rooms_json_overrides_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rooms.json"
            p.write_text(json.dumps({"pitches": [0, 5]}))
            loaded = rooms.load(p)
        self.assertEqual(loaded["pitches"], [0, 5])
        self.assertEqual(loaded["order"], rooms.DEFAULT_ROOMS["order"])


class AllocateTests(unittest.TestCase):
    def test_fills_one_family_then_wraps_to_new_pitches(self):
        doc, now = {"active": {}}, 1000.0
        for i in range(5):
            doc["active"][f"s{i}"] = {"last_seen": now, "first_seen": now + i}
            rooms.allocate(doc, f"s{i}", ROOMS, NAMES, now, TTL)
        got = [seat_of(doc, f"s{i}") for i in range(5)]
        self.assertTrue(all(f == "wood" for f, _, _ in got))
        self.assertEqual([(p, t) for _, p, t in got],
                         [("a", 0), ("b", 7), ("c", -5), ("a", 7), ("b", -5)])

    def test_seat_is_kept_and_freed_seats_are_reused(self):
        doc, now = {"active": {}}, 1000.0
        for sid in ("s1", "s2"):
            doc["active"][sid] = {"last_seen": now}
            rooms.allocate(doc, sid, ROOMS, NAMES, now, TTL)
        first = seat_of(doc, "s1")
        rooms.allocate(doc, "s1", ROOMS, NAMES, now, TTL)
        self.assertEqual(seat_of(doc, "s1"), first)
        doc["active"]["s1"]["ended"] = True          # s1 leaves; s2 keeps the room open
        doc["active"]["s3"] = {"last_seen": now}
        rooms.allocate(doc, "s3", ROOMS, NAMES, now, TTL)
        self.assertEqual(seat_of(doc, "s3"), first)

    def test_empty_room_opens_next_family_and_wraps(self):
        doc, now = {"active": {}}, 1000.0
        families = []
        for i in range(3):
            doc["active"][f"s{i}"] = {"last_seen": now}
            rooms.allocate(doc, f"s{i}", ROOMS, NAMES, now, TTL)
            families.append(seat_of(doc, f"s{i}")[0])
            now += TTL + 1                               # everyone idles out
        self.assertEqual(families, ["wood", "bells", "wood"])

    def test_next_room_reseats_live_sessions_oldest_first(self):
        doc, now = {"active": {}}, 1000.0
        for i, sid in enumerate(("old", "new")):
            doc["active"][sid] = {"last_seen": now, "first_seen": now + i}
            rooms.allocate(doc, sid, ROOMS, NAMES, now, TTL)
        doc["active"]["gone"] = {"last_seen": now - TTL - 5,
                                 "room_seat": {"family": "wood", "preset": "c", "transpose": 0}}
        self.assertEqual(rooms.next_room(doc, ROOMS, NAMES, now, TTL), "bells")
        self.assertEqual(seat_of(doc, "old"), ("bells", "x", 0))
        self.assertEqual(seat_of(doc, "new"), ("bells", "y", 7))
        self.assertNotIn("room_seat", doc["active"]["gone"])

    def test_next_room_seats_unseated_sessions_but_not_pinned_ones(self):
        now = 1000.0
        doc = {"active": {
            "was_random": {"last_seen": now, "first_seen": 1},
            "pinned": {"last_seen": now, "first_seen": 2, "preset_pinned": "y"},
        }}
        self.assertEqual(rooms.next_room(doc, ROOMS, NAMES, now, TTL), "wood")
        self.assertEqual(seat_of(doc, "was_random"), ("wood", "a", 0))
        self.assertNotIn("room_seat", doc["active"]["pinned"])


class EngineRoomTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        self.sessions = root / "sessions.json"
        for p in (
            mock.patch.object(event, "SESSIONS_FILE", self.sessions),
            mock.patch.object(event, "TIMELINE", root / "timeline"),
            mock.patch.object(event, "read_config", return_value={"new_session_preset": "room"}),
            mock.patch.object(event, "load_rules", return_value={"rules": []}),
            mock.patch.object(event.rooms_mod, "load", return_value=ROOMS),
            mock.patch.object(event.preset_store, "list_names", return_value=NAMES),
            mock.patch.object(event.preset_store, "source_dir", return_value=root),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_resolve_seats_session_and_reports_transpose(self):
        self.assertEqual(event.resolve_preset("s1", ""), ("a", "room"))
        self.assertEqual(event.resolve_preset("s2", ""), ("b", "room"))
        self.assertEqual(event.session_transpose("s2", "room"), 7)
        self.assertEqual(event.session_transpose("s2", "pin"), 0)
        rec = json.loads(self.sessions.read_text())["active"]["s1"]
        self.assertEqual(rec["room_seat"]["preset"], "a")

    def test_pin_beats_room(self):
        self.sessions.write_text(json.dumps({"active": {"s1": {"preset_pinned": "y"}}}))
        self.assertEqual(event.resolve_preset("s1", ""), ("y", "pin"))

    def test_trigger_adds_transpose_to_the_note_shift(self):
        preset = {"voices": {"v": {"gain": 0.5}}}
        with mock.patch.object(event, "check_mioi", return_value=(True, 0.0)), \
             mock.patch.object(event, "melodic_pick", return_value=("/x/60_m69.wav", 0)), \
             mock.patch.object(event, "play") as play, \
             mock.patch.object(event.song_mod, "quant_delay", return_value=0.0):
            played = event.trigger("p", preset, "v", transpose=7)
        self.assertEqual(play.call_args.kwargs["shift_semitones"], -5)   # +7 folds to -5
        self.assertEqual(played, 64)


class ModeTests(unittest.TestCase):
    def test_room_is_a_valid_mode(self):
        self.assertEqual(config_store.new_session_mode({"new_session_preset": "room"}), "room")


if __name__ == "__main__":
    unittest.main()
