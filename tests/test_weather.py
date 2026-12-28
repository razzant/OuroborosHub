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
        self.open.side_effect = lambda *args, **kwargs: io.BytesIO(json.dumps(data).encode("utf-8"))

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
                self.assertEqual(live["uv_index"], 0)
                self.assertEqual(live["uv_display"], "0")
                self.assertEqual(live["alert_level"], "clear")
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
            self.assertEqual(stale["alert_level"], "unknown")
            self.assertNotIn("🟢", stale["advisory_markdown"])
            self.assertEqual(stale["temp_c"], -7)
            self.assertEqual(stale["cached_at_epoch"], live["cached_at_epoch"])
            self.assertIn(cause, stale["warning"])
            self.assertIn(stale["warning"], stale["advisory_markdown"])
            self.open.side_effect = TimeoutError
        self.now = live["cached_at_epoch"] + plugin._CACHE_MAX_AGE_SEC
        expired = await self.check_route(502, city="Test")
        self.assertIs(expired["ok"], False)
        self.assertIn("timed out", expired["error"])
        self.assertEqual(json.loads(next(self.state.iterdir()).read_text(encoding="utf-8")), live)

    async def test_incomplete_first_report_allows_immediate_recovery(self):
        data = report(8)
        del data["current_condition"][0]["humidity"]
        self.reply(data)
        result = await self.check_route(200, city="Test")
        self.assertIsNone(result["humidity_pct"])
        self.assertIsNone(result["comfort_index"])
        self.assertEqual(result["weather_summary"][0]["humidity"], "—")
        self.assertIs(result["complete"], False)
        self.assertTrue(result["warning"])
        self.assertNotIn("🟢", result["advisory_markdown"])
        self.assertEqual(list(self.state.iterdir()), [])
        self.reply(report(9))
        recovered = json.loads(self.tool(city="Test"))
        self.assertEqual(recovered["temp_c"], 9)
        self.assertIsNot(recovered.get("complete"), False)

    async def test_missing_condition_cannot_clear_a_storm_or_replace_the_fallback(self):
        storm = report(6)
        storm["current_condition"][0]["weatherDesc"] = [{"value": "Thunderstorm"}]
        self.reply(storm)
        live = json.loads(self.tool(city="Paris"))
        self.assertEqual(live["alert_level"], "watch")
        self.now += plugin._CACHE_TTL_SEC
        partial = report(8)
        del partial["current_condition"][0]["weatherDesc"]
        self.reply(partial)
        result = await self.check_route(200, city="Paris")
        self.assertEqual(result["temp_c"], 8)
        self.assertIs(result["complete"], False)
        self.assertEqual(result["alert_level"], "unknown")
        self.assertNotIn("🟢", result["advisory_markdown"])
        self.assertNotIn("No severe signal", result["alert_text"])
        self.open.side_effect = TimeoutError
        stale = await self.check_route(200, city="Paris")
        self.assertEqual(stale["cache_state"], "stale fallback")
        self.assertEqual(stale["cached_at_epoch"], live["cached_at_epoch"])
        self.assertEqual(stale["temp_c"], 6)
        self.assertEqual(stale["alert_level"], "watch")
        self.reply(report(10))
        recovered = json.loads(self.tool(city="Paris"))
        self.assertEqual(recovered["temp_c"], 10)
        self.assertEqual(recovered["alert_level"], "clear")
        self.assertIsNot(recovered.get("complete"), False)

    async def test_incomplete_advisory_preserves_known_signals(self):
        for field, value in (("weatherDesc", [{"value": 7}]), ("weatherDesc", [{"value": "Unknown"}]),
                             ("windspeedKmph", -1), ("humidity", 101), ("uvIndex", "NaN")):
            with self.subTest(field=field, value=value):
                data = report(2)
                current = data["current_condition"][0]
                current[field] = value
                self.reply(data)
                result = await self.check_route(200, city=field)
                self.assertIs(result["complete"], False)
                self.assertEqual(result["alert_level"], "unknown")
                self.assertNotIn("🟢", result["advisory_markdown"])
                if field == "weatherDesc":
                    current["windspeedKmph"] = 50
                else:
                    current["weatherDesc"] = [{"value": "Thunderstorm"}]
                result = json.loads(self.tool(city=field))
                self.assertIs(result["complete"], False)
                self.assertEqual(result["alert_level"], "watch")

    async def test_secondary_readings_do_not_block_a_temperature_watch(self):
        data = report(2)
        del data["current_condition"][0]["pressure"]
        data["weather"][0]["hourly"][0]["tempC"] = "unknown"
        tomorrow = report(3)["weather"][0]
        tomorrow["date"] = "2026-01-03"
        del tomorrow["hourly"][0]["chanceofsnow"]
        tomorrow["hourly"].append({"time": "bad"})
        data["weather"].append(tomorrow)
        self.reply(data)
        result = json.loads(self.tool(city="Paris"))
        self.assertIsNot(result.get("complete"), False)
        self.assertIsNone(result["pressure_hpa"])
        self.assertEqual(result["pressure_display"], "—")
        self.assertEqual(result["hourly_chart"]["labels"], [])
        self.assertEqual(result["forecast_rows"][1]["snow_chance"], "—")
        self.assertEqual((await self.check_route(200, city="Paris"))["cache_state"], "fresh cache")
        self.open.assert_called_once()

    async def test_missing_forecast_essentials_do_not_add_false_zeroes(self):
        for field, display in (("mintempC", "low"), ("maxtempC", "high"), ("date", "day"), ("chanceofrain", "rain_chance")):
            with self.subTest(field=field):
                data = report(2)
                day = data["weather"][0]
                source = day["hourly"][0] if field == "chanceofrain" else day
                del source[field]
                self.reply(data)
                result = await self.check_route(200, city="Test")
                self.assertIs(result["complete"], False)
                self.assertEqual(result["forecast_rows"][0][display], "—")
                self.assertEqual(result["hourly_chart"]["datasets"][0]["data"], [] if field == "chanceofrain" else [0])
        self.assertEqual(list(self.state.iterdir()), [])

    async def test_cache_key_distinguishes_old_collisions_and_ignores_unvalidated_files(self):
        legacy = self.state / "cache_a_b_metric.json"
        contents = json.dumps({"city": "A-B", "unit_mode": "°C", "temp_c": 0, "cached_at_epoch": self.now})
        legacy.write_text(contents, encoding="utf-8")
        for city, temp in [("A-B", 4), ("A B", 12)]:
            self.reply(report(temp))
            self.assertEqual(json.loads(self.tool(city=city))["temp_c"], temp)
        self.assertEqual((await self.check_route(200, city="A-B"))["temp_c"], 4)
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(legacy.read_text(encoding="utf-8"), contents)

    async def test_wrong_city_units_or_invalid_cache_fields_cannot_supply_a_reading(self):
        self.reply(report(1))
        live = json.loads(self.tool(city="Test"))
        path = next(self.state.iterdir())
        self.open.side_effect = TimeoutError
        for wrong in ({"city": "Other"}, {"unit_mode": "°F"}, {"temp_c": False}, {"cached_at_epoch": "bad"},
                      {"cached_at_epoch": self.now + 1}, {"complete": False}, {"condition": "Unknown"}, {"uv_index": None}):
            with self.subTest(wrong=wrong):
                path.write_text(json.dumps({**live, **wrong}), encoding="utf-8")
                self.assertIs((await self.check_route(502, city="Test"))["ok"], False)

    async def test_invalid_arguments_and_null_unit_default(self):
        self.assertIs((await self.check_route(502, city="x" * 81))["ok"], False)
        for args in ({"city": None}, {"city": 42}, {"city": "Test", "units": []}):
            self.assertIs(json.loads(self.tool(**args))["ok"], False)
        self.open.assert_not_called()
        self.reply(report(5))
        result = json.loads(self.tool(city="Test", units=None))
        self.assertEqual(result["unit_mode"], "°C")
        self.assertEqual((await self.check_route(200, city="Test"))["cache_state"], "fresh cache")
        self.open.assert_called_once()
