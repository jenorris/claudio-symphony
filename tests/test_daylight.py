import tests  # noqa: F401  (first: isolates ROOMTONE_HOME before any app import)
import calendar
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import daypart

NYC = (40.714, -74.006)


def utc_hm(epoch):
    t = time.gmtime(epoch)
    return t.tm_hour * 60 + t.tm_min


def minutes_apart(a, b):
    """Clock-face distance in minutes (a June sunset in New York is after 00:00 UTC)."""
    d = abs(a - b) % 1440
    return min(d, 1440 - d)


class SunTests(unittest.TestCase):
    def test_new_york_matches_published_times(self):
        # NOAA / USNO: 2026-12-10 rise 07:08, set 16:28 EST; 2026-06-21 rise 05:25, set 20:31 EDT
        for (y, m, d), rise, sset, off in (((2026, 12, 10), 7 * 60 + 8, 16 * 60 + 28, 5),
                                           ((2026, 6, 21), 5 * 60 + 25, 20 * 60 + 31, 4)):
            sun = daypart.sun_times(y, m, d, *NYC)
            self.assertLessEqual(minutes_apart(utc_hm(sun["sunrise"]), rise + off * 60), 3)
            self.assertLessEqual(minutes_apart(utc_hm(sun["sunset"]), sset + off * 60), 3)
            self.assertLess(sun["sunrise"], sun["noon"])
            self.assertLess(sun["noon"], sun["sunset"])

    def test_equator_at_the_equinox_is_six_to_six(self):
        sun = daypart.sun_times(2026, 3, 20, 0.0, 0.0)
        self.assertLessEqual(abs(utc_hm(sun["sunrise"]) - 6 * 60), 12)
        self.assertLessEqual(abs(utc_hm(sun["sunset"]) - 18 * 60), 12)

    def test_polar_night_has_no_sun(self):
        self.assertIsNone(daypart.sun_times(2026, 12, 21, 78.2, 15.6))


class ZoneTests(unittest.TestCase):
    def test_reads_iso6709_coordinates_from_zone_tab(self):
        with tempfile.TemporaryDirectory() as td:
            tab = Path(td) / "zone.tab"
            tab.write_text("# comment\nUS\t+404251-0740023\tAmerica/New_York\tEastern\n"
                           "AU\t-3352+15113\tAustralia/Sydney\tNSW\n")
            lat, lon = daypart.zone_location("America/New_York", tab)
            self.assertAlmostEqual(lat, 40.7142, places=3)
            self.assertAlmostEqual(lon, -74.0064, places=3)
            self.assertEqual(daypart.zone_location("Australia/Sydney", tab), (-33 - 52 / 60, 151 + 13 / 60))
            self.assertIsNone(daypart.zone_location("Mars/Olympus", tab))

    def test_tz_env_names_the_zone(self):
        with mock.patch.dict(os.environ, {"TZ": "Europe/Paris"}):
            self.assertEqual(daypart.zone_name(), "Europe/Paris")


class SettingsTests(unittest.TestCase):
    def setUp(self):
        daypart._settings_cache[:] = [0.0, None]
        self.addCleanup(daypart._settings_cache.__setitem__, slice(None), [0.0, None])
        p = mock.patch.dict(os.environ, {"ROOMTONE_DAYLIGHT": ""})
        p.start()
        self.addCleanup(p.stop)

    def test_sun_by_default_with_the_zone_city(self):
        with mock.patch.object(daypart, "zone_location", return_value=NYC), \
             mock.patch.object(daypart, "zone_name", return_value="America/New_York"):
            st = daypart.daylight_settings({})
        self.assertEqual((st["mode"], st["lat"], st["lon"]), ("sun", *NYC))
        self.assertIn("America/New_York", st["source"])

    def test_config_location_and_clock_mode_win(self):
        st = daypart.daylight_settings({"daylight": {"lat": 51.5, "lon": -0.1}})
        self.assertEqual((st["lat"], st["lon"], st["source"]), (51.5, -0.1, "config"))
        self.assertEqual(daypart.daylight_settings({"daylight": {"mode": "clock"}})["mode"], "clock")

    def test_the_env_forces_clock(self):
        with mock.patch.dict(os.environ, {"ROOMTONE_DAYLIGHT": "clock"}):
            self.assertEqual(daypart.daylight_settings({})["mode"], "clock")


class SunPartsTests(unittest.TestCase):
    def setUp(self):
        daypart._bounds_cache.clear()
        self.addCleanup(daypart._bounds_cache.clear)
        self.settings = {"mode": "sun", "lat": NYC[0], "lon": NYC[1], "source": "test"}
        p = mock.patch.object(daypart, "daylight_settings", side_effect=lambda cfg=None: self.settings)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {"TZ": "America/New_York"})
        p.start()
        self.addCleanup(p.stop)
        time.tzset()
        self.addCleanup(time.tzset)

    def at(self, y, m, d, h, mi):
        return time.mktime((y, m, d, h, mi, 0, 0, 0, -1))

    def test_parts_rotate_around_sunrise_and_sunset(self):
        b = dict((n, t) for n, t in daypart.boundaries(self.at(2026, 12, 10, 12, 0))[1:5])
        sun = daypart.sun_times(2026, 12, 10, *NYC)
        self.assertEqual(b["morning"], sun["sunrise"])
        self.assertEqual(b["evening"], sun["sunset"] - 3600)       # golden hour
        self.assertEqual(daypart.part(self.at(2026, 12, 10, 6, 50)), "night")
        self.assertEqual(daypart.part(self.at(2026, 12, 10, 7, 30)), "morning")
        self.assertEqual(daypart.part(self.at(2026, 12, 10, 15, 45)), "evening")   # winter: early
        self.assertEqual(daypart.part(self.at(2026, 6, 21, 15, 45)), "afternoon")  # summer: not yet
        self.assertEqual(daypart.part(self.at(2026, 6, 21, 20, 0)), "evening")

    def test_night_starts_three_hours_after_sunset_within_limits(self):
        winter = dict(daypart.boundaries(self.at(2026, 12, 10, 12, 0))[-1:])
        summer = dict(daypart.boundaries(self.at(2026, 6, 21, 12, 0))[-1:])
        self.assertEqual(time.localtime(winter["night"]).tm_hour, 21)              # not before 21:00
        self.assertEqual(time.strftime("%H:%M", time.localtime(summer["night"])), "23:30")  # capped

    def test_the_blend_centres_on_sunrise(self):
        rise = daypart.sun_times(2026, 12, 10, *NYC)["sunrise"]
        self.assertEqual(daypart.blend(rise - 1200), {"night": 1.0})
        self.assertEqual(daypart.blend(rise), {"night": 0.5, "morning": 0.5})
        w = daypart.blend(rise + 600)
        self.assertAlmostEqual(w["morning"], 15 / 30 + 10 / 30)
        self.assertAlmostEqual(sum(w.values()), 1.0)

    def test_no_sun_or_no_location_falls_back_to_clock_hours(self):
        self.settings = {"mode": "sun", "lat": 78.2, "lon": 15.6, "source": "test"}
        names = [n for n, _ in daypart.boundaries(self.at(2026, 12, 21, 12, 0))]
        self.assertEqual(names, [n for n, _ in daypart.PARTS])
        daypart._bounds_cache.clear()
        self.settings = {"mode": "sun", "lat": None, "lon": None, "source": None}
        b = daypart.boundaries(self.at(2026, 12, 10, 12, 0))
        self.assertEqual(time.localtime(b[1][1]).tm_hour, 6)


if __name__ == "__main__":
    unittest.main()
