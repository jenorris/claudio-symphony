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
    "dayparts": {},
}
NAMES = ["a", "b", "c", "x", "y"]
TTL = 600
H = 3600.0


def seat_of(doc, sid):
    s = doc["active"][sid]["room_seat"]
    return s["family"], s["preset"]


class DayClock:
    """Patch the day part: `part` and `day` are read at call time."""

    def __init__(self, test, part="midday", day=0):
        self.part, self.day = part, day
        for name, fn in (("part", lambda now=None: self.part),
                         ("day_index", lambda now=None: self.day)):
            p = mock.patch.object(rooms.daypart, name, side_effect=fn)
            p.start()
            test.addCleanup(p.stop)


class EnsembleTests(unittest.TestCase):
    def test_ensemble_rotates_to_the_days_anchor_and_skips_missing(self):
        self.assertEqual(rooms.ensemble(ROOMS, "wood", NAMES, 0), ["a", "b", "c"])
        self.assertEqual(rooms.ensemble(ROOMS, "wood", NAMES, 4), ["b", "c", "a"])
        self.assertEqual(rooms.ensemble(ROOMS, "wood", ["a", "c"], 1), ["c", "a"])
        self.assertEqual(rooms.ensemble(ROOMS, "ghost", NAMES), [])
        self.assertEqual(rooms.order(ROOMS, NAMES), ["wood", "bells"])

    def test_rooms_json_overrides_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rooms.json"
            p.write_text(json.dumps({"dayparts": {"night": ["keys"]}}))
            loaded = rooms.load(p)
        self.assertEqual(loaded["dayparts"], {"night": ["keys"]})
        self.assertEqual(loaded["order"], rooms.DEFAULT_ROOMS["order"])


class SettleTests(unittest.TestCase):
    def setUp(self):
        self.clock = DayClock(self)
        self.dayparts = {"midday": ["wood"], "night": ["bells"]}
        self.rooms = dict(ROOMS, dayparts=self.dayparts)

    def test_every_session_sits_on_the_anchor(self):
        doc, now = {"active": {}}, 1000.0
        for i in range(3):
            doc["active"][f"s{i}"] = {"last_seen": now}
            rooms.allocate(doc, f"s{i}", self.rooms, NAMES, now, TTL)
        self.assertEqual({seat_of(doc, f"s{i}") for i in range(3)}, {("wood", "a")})
        self.assertEqual(doc["room"]["ensemble"], ["a", "b", "c"])

    def test_back_to_back_sessions_keep_the_family(self):
        doc, now = {"active": {}}, 1000.0
        got = []
        for i in range(3):
            doc["active"][f"s{i}"] = {"last_seen": now}
            rooms.allocate(doc, f"s{i}", self.rooms, NAMES, now, TTL)
            got.append(seat_of(doc, f"s{i}"))
            now += 6 * H                                 # long gaps, same day part
        self.assertEqual(got, [("wood", "a")] * 3)

    def test_a_new_day_part_waits_for_a_quiet_gap(self):
        doc, now = {"active": {"s": {"last_seen": 1000.0}}}, 1000.0
        rooms.allocate(doc, "s", self.rooms, NAMES, now, TTL)
        self.clock.part = "night"
        now += 30                                        # still busy: hold
        rooms.allocate(doc, "s", self.rooms, NAMES, now, TTL)
        self.assertEqual(seat_of(doc, "s"), ("wood", "a"))
        now += rooms.QUIET_SWITCH_S + 1                  # a pause: switch
        rooms.allocate(doc, "s", self.rooms, NAMES, now, TTL)
        self.assertEqual(seat_of(doc, "s"), ("bells", "x"))
        self.assertEqual(doc["room"]["part"], "night")

    def test_activity_counts_toward_the_quiet_gap(self):
        doc, now = {"active": {"s": {"last_seen": 1000.0}}}, 1000.0
        rooms.allocate(doc, "s", self.rooms, NAMES, now, TTL)
        self.clock.part = "night"
        rooms.touch(doc, now + 500)                      # still playing
        rooms.allocate(doc, "s", self.rooms, NAMES, now + 560, TTL)
        self.assertEqual(seat_of(doc, "s")[0], "wood")

    def test_next_room_is_held_until_the_day_part_turns(self):
        doc, now = {"active": {}}, 1000.0
        for i, sid in enumerate(("old", "new")):
            doc["active"][sid] = {"last_seen": now, "first_seen": now + i}
            rooms.allocate(doc, sid, self.rooms, NAMES, now, TTL)
        doc["active"]["gone"] = {"last_seen": now - TTL - 5,
                                 "room_seat": {"family": "wood", "preset": "c", "transpose": 0}}
        self.assertEqual(rooms.next_room(doc, self.rooms, NAMES, now, TTL), "bells")
        self.assertEqual(seat_of(doc, "old"), ("bells", "x"))
        self.assertEqual(seat_of(doc, "new"), ("bells", "x"))
        self.assertNotIn("room_seat", doc["active"]["gone"])
        rooms.allocate(doc, "old", self.rooms, NAMES, now + H, TTL)     # quiet, same part
        self.assertEqual(seat_of(doc, "old")[0], "bells")

    def test_next_room_seats_unseated_sessions_but_not_pinned_ones(self):
        now = 1000.0
        doc = {"active": {
            "was_random": {"last_seen": now, "first_seen": 1},
            "pinned": {"last_seen": now, "first_seen": 2, "preset_pinned": "y"},
        }}
        self.assertEqual(rooms.next_room(doc, self.rooms, NAMES, now, TTL), "wood")
        self.assertEqual(seat_of(doc, "was_random"), ("wood", "a"))
        self.assertNotIn("room_seat", doc["active"]["pinned"])


class EngineRoomTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        self.sessions = root / "sessions.json"
        DayClock(self)
        for p in (
            mock.patch.object(event, "SESSIONS_FILE", self.sessions),
            mock.patch.object(event, "TIMELINE", root / "timeline"),
            mock.patch.object(event, "read_config", return_value={"new_session_preset": "room"}),
            mock.patch.object(event, "load_rules", return_value={"rules": []}),
            mock.patch.object(event.rooms_mod, "load",
                              return_value=dict(ROOMS, dayparts={"midday": ["wood"]})),
            mock.patch.object(event.preset_store, "list_names", return_value=NAMES),
            mock.patch.object(event.preset_store, "source_dir", return_value=root),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_room_sessions_resolve_to_the_anchor_without_transpose(self):
        self.assertEqual(event.resolve_preset("s1", ""), ("a", "room"))
        self.assertEqual(event.resolve_preset("s2", ""), ("a", "room"))
        self.assertEqual(event.session_transpose("s2", "room"), 0)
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
             mock.patch.object(event.quant_mod, "quant_delay", return_value=0.0):
            played = event.trigger("p", preset, "v", transpose=7)
        self.assertEqual(play.call_args.kwargs["shift_semitones"], -5)   # +7 folds to -5
        self.assertEqual(played, 64)


class ModeTests(unittest.TestCase):
    def test_room_is_a_valid_mode(self):
        self.assertEqual(config_store.new_session_mode({"new_session_preset": "room"}), "room")


if __name__ == "__main__":
    unittest.main()
