"""Weather tool and widget route, with an in-memory wttr.in and private temporary state."""
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import httpx
from starlette.applications import Starlette
from starlette.routing import Route


PATH = Path(__file__).resolve().parents[1] / "skills/weather/plugin.py"
spec = importlib.util.spec_from_file_location("weather_under_test", PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


def report(temp):
    return {
        "current_condition": [{
            "temp_C": temp, "FeelsLikeC": "-2", "humidity": "50", "windspeedKmph": "0",
            "pressure": "1008", "visibility": "10", "uvIndex": "0",
            "weatherDesc": [{"value": "Clear"}], "weatherCode": "113",
        }],
        "weather": [{
            "date": "2026-01-02", "maxtempC": "3", "mintempC": "-5",
            "hourly": [{"time": "1200", "tempC": "0", "chanceofrain": "0",
                        "chanceofsnow": "20", "windspeedKmph": "11"}],
        }],
    }


class WeatherTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        api = MagicMock()
        api.get_state_dir.return_value = self.state
        plugin.register(api)
        name, self.tool = api.register_tool.call_args.args
        self.assertEqual(name, "fetch")
        path, handler = api.register_route.call_args.args
        app = Starlette(routes=[Route("/" + path, handler, methods=api.register_route.call_args.kwargs["methods"])])
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)
        self.now = 1_800_000_000
        clock = patch.object(plugin, "time")
        clock.start().time.side_effect = lambda: self.now
        self.addCleanup(clock.stop)
        provider = patch.object(plugin._OPENER, "open")
        self.open = provider.start()
        self.addCleanup(provider.stop)

    def reply(self, data):
        self.open.side_effect = lambda *args, **kwargs: io.BytesIO(json.dumps(data).encode())

    async def check_route(self, status, **args):
        result = json.loads(self.tool(**args))
        response = await self.client.get("/forecast", params=args)
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json(), result)
        return result

    async def test_zero_is_real_and_fresh_cache_does_not_request_again(self):
        for value, units, display in [(0, "metric", "0°C"), ("0", "imperial", "32°F")]:
            with self.subTest(value=value):
                self.reply(report(value))
                args = {"city": " New Town ", "units": units}
                live = json.loads(self.tool(**args))
                self.assertEqual(live["cache_state"], "live")
                self.assertEqual(live["temp_display"], display)
                self.assertIn(display, live["weather_summary"][0]["now"])
                self.assertEqual(live["temp_c"], 0)
                self.assertEqual(live["hourly_chart"]["datasets"][1]["data"], [0])
                self.assertEqual(live["forecast_rows"][0]["rain_chance"], "0%")
                self.assertIsNot(live.get("complete"), False)
                self.assertEqual(self.open.call_args.args[0].full_url, "https://wttr.in/New%20Town?format=j1")
                cached = await self.check_route(200, city="New Town", units=units)
                self.assertEqual(cached["temp_c"], 0)
                self.assertEqual(cached["cache_state"], "fresh cache")
                self.assertIsNot(cached.get("complete"), False)
        self.assertEqual(self.open.call_count, 2)

    async def test_invalid_current_never_becomes_a_cached_zero(self):
        bad = [None, [], {}, {"current_condition": []}, {"current_condition": [None]},
               {"current_condition": [{}]}, {"current_condition": {"temp_C": "0"}}]
        bad.extend(report(v) for v in (None, False, True, "", "?", [], "NaN", "Infinity", "-1e500"))
        for data in bad:
            with self.subTest(data=data):
                self.reply(data)
                result = await self.check_route(502, city="Test")
                self.assertIs(result["ok"], False)
                self.assertTrue(result["error"])
                self.assertNotIn("temp_c", result)
        self.assertEqual(list(self.state.iterdir()), [])

    async def test_stale_fallback_survives_bad_data_and_expires(self):
        self.reply(report("-7"))
        live = json.loads(self.tool(city="Test"))
        self.now += plugin._CACHE_TTL_SEC
        self.reply(report("n/a"))
        for cause in ("temperature", "timed out"):
            stale = await self.check_route(200, city="Test")
            self.assertEqual(stale["cache_state"], "stale fallback")
            self.assertIs(stale["complete"], False)
            self.assertEqual(stale["temp_c"], -7)
            self.assertEqual(stale["cached_at_epoch"], live["cached_at_epoch"])
            self.assertIn(cause, stale["warning"])
            self.assertIn(stale["warning"], stale["advisory_markdown"])
            self.open.side_effect = TimeoutError
        self.now = live["cached_at_epoch"] + plugin._CACHE_MAX_AGE_SEC
        expired = await self.check_route(502, city="Test")
        self.assertIs(expired["ok"], False)
        self.assertIn("timed out", expired["error"])
        self.assertEqual(json.loads(next(self.state.iterdir()).read_text()), live)

    async def test_missing_metrics_keep_useful_data_but_are_incomplete_even_on_cache_hit(self):
        data = report(8)
        del data["current_condition"][0]["humidity"]
        self.reply(data)
        result = json.loads(self.tool(city="Test"))
        self.assertIsNone(result["humidity_pct"])
        self.assertIsNone(result["comfort_index"])
        self.assertEqual(result["weather_summary"][0]["humidity"], "—")
        self.assertIs(result["complete"], False)
        cached = await self.check_route(200, city="Test")
        self.assertIs(cached["complete"], False)
        self.assertEqual(cached["temp_c"], 8)
        self.assertTrue(cached["warning"])
        self.open.assert_called_once()

    async def test_missing_forecast_numbers_do_not_add_false_zeroes(self):
        data = report(2)
        data["weather"][0]["hourly"][0]["tempC"] = "unknown"
        self.reply(data)
        with patch.object(plugin, "_STATE_DIR", None):
            result = await self.check_route(200, city="Test")
            self.assertIs(result["complete"], False)
            self.assertEqual(result["hourly_chart"]["labels"], [])
            self.assertEqual(result["forecast_rows"][0]["high"], "3°C")
            data = report(2)
            del data["weather"][0]["mintempC"]
            self.reply(data)
            result = await self.check_route(200, city="Test")
            self.assertIs(result["complete"], False)
            self.assertEqual(result["forecast_rows"][0]["low"], "—")
            self.assertEqual(result["hourly_chart"]["datasets"][0]["data"], [0])

    async def test_cache_key_distinguishes_old_collisions_and_ignores_unvalidated_files(self):
        legacy = self.state / "cache_a_b_metric.json"
        contents = json.dumps({"city": "A-B", "unit_mode": "°C", "temp_c": 0, "cached_at_epoch": self.now})
        legacy.write_text(contents)
        for city, temp in [("A-B", 4), ("A B", 12)]:
            self.reply(report(temp))
            self.assertEqual(json.loads(self.tool(city=city))["temp_c"], temp)
        self.assertEqual((await self.check_route(200, city="A-B"))["temp_c"], 4)
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(legacy.read_text(), contents)

    async def test_wrong_city_units_or_invalid_cache_fields_cannot_supply_a_reading(self):
        self.reply(report(1))
        live = json.loads(self.tool(city="Test"))
        path = next(self.state.iterdir())
        self.open.side_effect = TimeoutError
        for wrong in ({"city": "Other"}, {"unit_mode": "°F"}, {"temp_c": False}, {"cached_at_epoch": "bad"}):
            with self.subTest(wrong=wrong):
                path.write_text(json.dumps({**live, **wrong}))
                self.assertIs((await self.check_route(502, city="Test"))["ok"], False)

    async def test_long_city_fails_without_any_request(self):
        self.assertIs((await self.check_route(502, city="x" * 81))["ok"], False)
        self.open.assert_not_called()
