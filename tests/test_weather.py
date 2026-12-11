import tests  # noqa: F401  (first: isolates CLAUDIO_HOME before any app import)
import io
import json
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

import bed
import weather
from tests import test_bed

CFG = {"weather": {"enabled": True}, "daylight": {"lat": 43.0201, "lon": -71.6003}}
RAIN = {"temperature_2m": 6.0, "weather_code": 63}
SNOW = {"temperature_2m": -6.0, "weather_code": 73}


class MoodTests(unittest.TestCase):
    def test_codes_become_rain_snow_and_storm(self):
        self.assertEqual(weather.mood({"weather_code": 0})["wet"], 0.0)
        self.assertEqual(weather.mood({"weather_code": 65})["wet"], 1.0)
        self.assertGreater(weather.mood({"weather_code": 73})["snow"], 0.5)
        self.assertEqual(weather.mood({"weather_code": 95})["storm"], 1.0)
        self.assertEqual(weather.mood(None), weather.NEUTRAL)

    def test_temperature_runs_cold_to_warm_and_clamps(self):
        temps = [weather.mood({"temperature_2m": c})["temp"] for c in (-30, -10, 8, 26, 40)]
        self.assertEqual(temps, [-1.0, -1.0, 0.0, 1.0, 1.0])


class FetchTests(unittest.TestCase):
    def test_sends_only_the_rounded_location(self):
        seen = {}

        class Reply(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def opener(req, timeout):
            seen["url"], seen["ua"] = req.full_url, req.get_header("User-agent")
            return Reply(json.dumps({"current": RAIN}).encode())

        self.assertEqual(weather.fetch(43.0, -71.6, opener=opener), RAIN)
        self.assertIn("latitude=43.0&longitude=-71.6", seen["url"])
        self.assertTrue(seen["url"].startswith("https://api.open-meteo.com/"))
        self.assertEqual(seen["ua"], "claudio-symphony")
        self.assertEqual(weather.location(CFG), (43.0, -71.6))


class WeatherTests(unittest.TestCase):
    def make(self, fetcher):
        self.t = [1_000_000.0]
        self.calls = []

        def f(lat, lon):
            self.calls.append((lat, lon))
            return fetcher()
        self.cache = Path(tempfile.mkdtemp()) / "weather.json"
        return weather.Weather(fetcher=f, clock=lambda: self.t[0], cache_file=self.cache,
                               background=False)

    def test_off_means_no_fetch_and_neutral(self):
        w = self.make(lambda: RAIN)
        self.assertEqual(w.mood({"daylight": CFG["daylight"]}), weather.NEUTRAL)
        self.assertEqual(self.calls, [])

    def test_fetches_every_half_hour_and_caches(self):
        w = self.make(lambda: RAIN)
        self.assertEqual(w.mood(CFG)["wet"], 0.75)
        self.t[0] += 600
        w.mood(CFG)
        self.assertEqual(len(self.calls), 1)
        self.t[0] += weather.POLL_S
        w.mood(CFG)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(json.loads(self.cache.read_text())["obs"], RAIN)

    def test_offline_is_neutral_and_retries_later(self):
        def down():
            raise OSError("offline")
        w = self.make(down)
        self.assertEqual(w.mood(CFG), weather.NEUTRAL)
        self.t[0] += 60
        w.mood(CFG)
        self.assertEqual(len(self.calls), 1)
        self.t[0] += weather.RETRY_S
        w.mood(CFG)
        self.assertEqual(len(self.calls), 2)

    def test_stale_conditions_fade_to_neutral(self):
        state = {"ok": True}

        def flaky():
            if state["ok"]:
                return SNOW
            raise OSError("offline")
        w = self.make(flaky)
        self.assertGreater(w.mood(CFG)["snow"], 0.5)
        state["ok"] = False
        self.t[0] += weather.STALE_S - 60
        self.assertGreater(w.mood(CFG)["snow"], 0.5)        # an old answer still counts
        self.t[0] += 120
        self.assertEqual(w.mood(CFG), weather.NEUTRAL)


class StemTests(unittest.TestCase):
    def test_weather_stems_loop_seamlessly(self):
        for layer in bed.WEATHER_LAYERS:
            s = bed.render_weather(layer, 9).astype(np.float64)
            self.assertEqual(len(s), int(bed.WX_LOOP_S[layer] * bed.SR))
            self.assertAlmostEqual(float(np.abs(s).max()), bed.STEM_PEAK, places=3)
            typical = float(np.percentile(np.abs(np.diff(s, axis=0)), 99))
            self.assertLess(float(np.abs(s[0] - s[-1]).max()), typical * 2, layer)

    def test_snow_chimes_stay_on_the_keys_root_second_and_fifth(self):
        s = bed.render_weather("snow", 9).mean(axis=1).astype(np.float64)
        spec = np.abs(np.fft.rfft(s))
        freqs = np.fft.rfftfreq(len(s), 1 / bed.SR)
        band = (freqs > 900) & (freqs < 4500)
        top = freqs[band][np.argsort(spec[band])[-6:]]
        pcs = {int(round(12 * np.log2(f / 440.0))) % 12 for f in top}
        self.assertTrue(pcs <= {0, 2, 7}, pcs)              # A, B, E above A440


class LevelTests(unittest.TestCase):
    def test_rain_and_snow_soften_the_drums(self):
        dry = bed.levels(0.8)
        wet = bed.levels(0.8, wx={"wet": 1.0})
        snowy = bed.levels(0.8, wx={"snow": 1.0})
        self.assertEqual((dry["rain"], dry["snow"]), (0.0, 0.0))
        self.assertGreater(wet["rain"], 0.5)
        self.assertLess(wet["beat"], dry["beat"] * 0.6)
        self.assertLess(snowy["beat"], dry["beat"])
        self.assertLess(snowy["motion"], dry["motion"])

    def test_cold_is_bright_and_warm_is_dark(self):
        rng = np.random.default_rng(1)
        x = rng.standard_normal((bed.SR, 2)).astype(np.float32) * 0.1

        def hi_lo(temp):
            b = bed.Bed(load_config=lambda: {}, names=[], weather=object())
            b.wx["temp"] = temp
            y = np.concatenate([b._tilt(x[i:i + bed.BLOCK]) for i in range(0, len(x), bed.BLOCK)])
            spec = np.abs(np.fft.rfft(y[:, 0]))
            f = np.fft.rfftfreq(len(y), 1 / bed.SR)
            return spec[f > 4000].mean() / spec[(f > 50) & (f < 200)].mean()
        cold, mild, warm = hi_lo(-1.0), hi_lo(0.0), hi_lo(1.0)
        self.assertGreater(cold, mild * 1.6)            # about +5 dB tilt each way
        self.assertLess(warm, mild / 1.6)


class FakeWeather:
    def __init__(self):
        self.now = dict(weather.NEUTRAL)

    def mood(self, cfg=None, now=None):
        return dict(self.now)


class WeatherMixerTests(test_bed.MixerTests):
    def setUp(self):
        super().setUp()
        self.wx = FakeWeather()
        self.bed.weather = self.wx

    def test_rain_eases_in_over_minutes(self):
        self.settle(5.0)
        self.assertIsNone(self.bed.wx_layers["rain"].stem)       # dry: never rendered
        self.wx.now = {"wet": 1.0, "snow": 0.0, "storm": 0.0, "temp": 0.0}
        self.settle(60.0)
        early = self.bed.wx["wet"]
        self.assertGreater(early, 0.2)
        self.assertLess(early, 0.5)
        for _ in range(int(600 / 0.37)):                          # control only: fast
            self.bed.control(0.37)
            self.bed.render_pending(block=False)
            self.t[0] += 0.37
        self.settle(3.0)
        self.assertGreater(self.bed.wx["wet"], 0.95)
        rain = self.bed.wx_layers["rain"]
        self.assertIsNotNone(rain.stem)
        self.assertGreater(rain.gain, 0.2)
        block = self.bed.mix_block()
        self.assertLess(float(np.abs(block).max()), 1.0)


if __name__ == "__main__":
    unittest.main()
