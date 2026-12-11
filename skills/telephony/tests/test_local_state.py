"""Pure local settings/usage checks; no companion, SIP, Host Service or voice connection."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # skill layout, under stdlib and pytest discovery

from telephony import plugin
from telephony.phone import config as cfg
from telephony.phone.daemon import Daemon
from telephony.phone.manager import CallManager
from telephony.phone import policy
from telephony.phone.provider import ProviderError


NUMBER = "+12025550123"  # fictional NANP number


class LocalStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".telephony-state-test-")
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.usage = self.state / "usage.json"
        self.settings = self.state / cfg.CONFIG_FILE

    def _policy(self):
        return policy.Policy({"outbound": {"allowed_prefixes": ["+1"]}, "inbound": {"policy": "all"},
                              "limits": {"calls_per_day": 3, "dial_cooldown_seconds": 30}}, self.state)

    def test_legacy_counts_and_one_outbound_stamp_survive_reopen(self):
        local_noon = datetime(2026, 6, 1, 12)
        tick = int(local_noon.timestamp()) * 10**9
        self.usage.write_text('{"2026-06-01": 1, "2020-01-01": 5}', encoding="utf-8")
        first = self._policy()
        with patch.object(policy.time, "time_ns", return_value=tick):
            self.assertEqual(first.check_outbound(NUMBER, 10), NUMBER)
            self.assertEqual(first.reserve_outbound(10), 2)
        reopened = self._policy()
        with patch.object(policy.time, "time_ns", return_value=tick + 29 * 10**9):
            with self.assertRaisesRegex(policy.PolicyRefusal, "1 s") as issue:
                reopened.check_outbound(NUMBER, 2000)
            self.assertEqual(issue.exception.code, "PHONE_COOLDOWN")
            self.assertEqual(reopened.reserve_inbound(), 3)
        self.assertEqual(json.loads(self.usage.read_text()),
                         {"2026-06-01": 3, "2020-01-01": 5, "last_dial_utc_ns": tick})
        with patch.object(policy.time, "time_ns", return_value=tick + 30 * 10**9):
            with self.assertRaises(policy.PolicyRefusal) as issue:
                reopened.reserve_outbound(2001)
            self.assertEqual(issue.exception.code, "PHONE_DAILY_LIMIT")

    def test_reservation_resamples_local_day_after_admission(self):
        midnight = datetime(2026, 6, 2)
        previous = (midnight - timedelta(seconds=1)).timestamp()
        self.usage.write_text('{"2026-06-01": 1, "2026-06-02": 3}', encoding="utf-8")
        current = self._policy()
        with patch.object(policy.time, "time_ns", return_value=int(previous) * 10**9):
            self.assertEqual(current.check_outbound(NUMBER, 10), NUMBER)
        with patch.object(policy.time, "time_ns", return_value=int(midnight.timestamp()) * 10**9):
            with self.assertRaises(policy.PolicyRefusal) as issue:
                current.reserve_outbound(11)
            self.assertEqual(issue.exception.code, "PHONE_DAILY_LIMIT")
        self.assertEqual(json.loads(self.usage.read_text()), {"2026-06-01": 1, "2026-06-02": 3})

    def test_corrupt_or_unreadable_usage_is_not_a_zero(self):
        for text in ("{", "[]", '{"2026-06-01": "5"}', '{"2026-06-01": -1}', '{"bad date": 8}'):
            with self.subTest(text=text):
                self.usage.write_text(text, encoding="utf-8")
                current = self._policy()
                with self.assertRaises(policy.PolicyRefusal) as issue:
                    current.reserve_inbound()
                self.assertEqual(issue.exception.code, "PHONE_USAGE_UNAVAILABLE")
                self.assertEqual(self.usage.read_text(), text)
        with patch.object(Path, "read_text", side_effect=PermissionError("unavailable")):
            with self.assertRaises(policy.PolicyRefusal):
                self._policy().usage.today()

    def test_new_usage_is_private_and_not_reinitialized_after_loss_in_process(self):
        current = self._policy()
        self.assertEqual(current.usage.today(), 0)
        self.assertEqual(current.reserve_inbound(), 1)
        if os.name == "posix":
            self.assertEqual(self.usage.stat().st_mode & 0o777, 0o600)
        self.usage.unlink()
        with self.assertRaises(policy.PolicyRefusal) as issue:
            current.reserve_inbound()
        self.assertEqual(issue.exception.code, "PHONE_USAGE_UNAVAILABLE")
        self.assertFalse(self.usage.exists())

    def test_form_validation_and_omitted_values(self):
        cfg.save(self.state, cfg._merge(cfg.DEFAULTS, {"sip": {"local_host": "127.0.0.1",
                                                              "sdp_address": "192.0.2.42"},
                                                       "limits": {"ring_timeout_seconds": 20}}))
        updated = cfg.update_from_form(self.state, {"extra_blocked_prefixes": "+120255501231234",
                                                   "inbound_allowlist": "+1 (202) 555-0123, 202 555 0123",
                                                   "dial_cooldown_seconds": "5"})
        self.assertEqual(updated["sip"]["sdp_address"], "192.0.2.42")
        self.assertEqual(updated["limits"]["ring_timeout_seconds"], 20)
        blocked = policy.Policy(cfg._merge(updated, {"outbound": {"allowed_prefixes": ["+1"]}}), self.state)
        with self.assertRaises(policy.PolicyRefusal) as issue:
            blocked.check_outbound("+120255501231234", 101.0)
        self.assertEqual(issue.exception.code, "PHONE_NUMBER_BLOCKED")
        original = self.settings.read_bytes()
        for field, value in (("calls_per_day", "0"), ("max_call_seconds", "1801"),
                             ("dial_cooldown_seconds", "4"), ("registrar", "2001:db8::1"),
                             ("outbound_proxy", "proxy.example:"), ("extra_blocked_prefixes", "not a prefix"),
                             ("allowed_prefixes", "+1202555012312345"), ("inbound_allowlist", "not a number")):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, field):
                    cfg.update_from_form(self.state, {field: value})
                self.assertEqual(self.settings.read_bytes(), original)
        for key in ("local_host", "sdp_address"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    cfg.validate(cfg._merge(updated, {"sip": {key: "2001:db8::1"}}))

    def test_partial_settings_saves_do_not_lose_each_other(self):
        cfg.save(self.state, cfg.DEFAULTS)
        first_inside, release_first, second_started = (threading.Event() for _ in range(3))
        save = cfg._save_document

        def hold_first(state, data):
            if not first_inside.is_set():
                first_inside.set()
                if not release_first.wait(2):
                    raise AssertionError("first writer did not receive release")
            save(state, data)

        def second():
            second_started.set()
            return cfg.update_from_form(self.state, {"port": "5070"})

        with patch.object(cfg, "_save_document", side_effect=hold_first), ThreadPoolExecutor(2) as pool:
            one = pool.submit(cfg.update_from_form, self.state, {"display_name": "Local demo"})
            self.assertTrue(first_inside.wait(2))
            two = pool.submit(second)
            try:
                self.assertTrue(second_started.wait(2))
                self.assertFalse(two.done())
            finally:
                release_first.set()
            one.result(timeout=2)
            two.result(timeout=2)
        current = cfg.load(self.state)
        self.assertEqual(current["sip"]["display_name"], "Local demo")
        self.assertEqual(current["sip"]["port"], 5070)

    def test_settings_route_reports_read_write_and_field_errors(self):
        def request(method, data=None):
            return asyncio.run(plugin._settings_route(SimpleNamespace(method=method, json=AsyncMock(return_value=data))))

        with patch.object(plugin, "_STATE_DIR", self.state), patch.object(plugin, "_json", side_effect=lambda p, s=200: (p, s)), \
                patch.object(plugin, "apply_saved_password") as refresh:
            self.assertEqual(request("GET")[0]["calls_per_day"], "20")
            payload, status = request("POST", {"calls_per_day": "0"})
            self.assertEqual(status, 400)
            self.assertIn("calls_per_day", payload["error"])
            self.settings.write_text("{", encoding="utf-8")
            for method in ("GET", "POST"):
                payload, status = request(method, {"port": "5070"})
                self.assertEqual((payload["code"], status), ("PHONE_SETTINGS_UNAVAILABLE", 503))
                self.assertEqual(self.settings.read_text(), "{")
            self.settings.write_text("{}", encoding="utf-8")
            with patch.object(cfg.os, "replace", side_effect=PermissionError("write refused")):
                payload, status = request("POST", {"port": "5070"})
                self.assertEqual((payload["code"], status), ("PHONE_SETTINGS_UNAVAILABLE", 503))
                self.assertEqual(self.settings.read_text(), "{}")
                self.assertEqual(list(self.state.iterdir()), [self.settings])
            refresh.assert_not_called()
            payload, status = request("POST", {"port": "5070"})
            self.assertEqual((payload["ok"], status), (True, 200))
            self.assertEqual(request("GET")[0]["port"], "5070")
            refresh.assert_called_once()

    def _manager(self):
        provider = SimpleNamespace(status=lambda: {"registration": "registered"}, dial=AsyncMock(), bind_events=Mock())
        host = SimpleNamespace(open_call=AsyncMock(return_value="fixture-call"))
        config = cfg._merge(cfg.DEFAULTS, {"outbound": {"allowed_prefixes": ["+1"]}, "inbound": {"policy": "all"}})
        manager = CallManager(self.state, config, "", host, provider=provider)
        manager._start_clock = AsyncMock()
        manager._attach = AsyncMock()
        manager._finish = AsyncMock()
        manager._event = Mock(return_value={})  # call identity and Host Service facts are out of scope here
        return manager, provider

    def test_outbound_durable_debit_precedes_provider_and_failure_is_not_refunded(self):
        manager, provider = self._manager()

        async def provider_failure(number, callback):
            self.assertEqual(number, NUMBER)
            self.assertEqual(manager.policy.usage.today(), 1)
            raise ProviderError("unavailable", "fixture provider returned no leg")

        provider.dial.side_effect = provider_failure
        result = asyncio.run(manager.dial(number=NUMBER, purpose="State check", owner_approved=True))
        self.assertEqual(result["code"], "PHONE_DIAL_FAILED")
        self.assertEqual(manager.policy.usage.today(), 1)
        provider.dial.assert_awaited_once()

    def test_inbound_debit_precedes_accept_and_keeps_status_on_fault(self):
        manager, _ = self._manager()

        async def accept():
            self.assertEqual(manager.policy.usage.today(), 1)
            leg.state = "answered"

        leg = SimpleNamespace(remote_number=NUMBER, state="incoming", ringing=Mock(), facts=lambda: {},
                              accept=AsyncMock(side_effect=accept), reject=AsyncMock())
        asyncio.run(manager._incoming(leg))
        leg.accept.assert_awaited_once()
        self.usage.write_text("{", encoding="utf-8")
        status = manager.status()
        self.assertTrue(status["line_busy"])
        self.assertEqual(status["line"]["registration"], "registered")
        self.assertIsNone(status["limits"]["calls_today"])
        self.assertEqual(status["usage_error"]["code"], "PHONE_USAGE_UNAVAILABLE")

    def test_refused_reservation_has_no_provider_effect(self):
        manager, provider = self._manager()
        with patch.object(cfg.os, "replace", side_effect=PermissionError("write refused")):
            result = asyncio.run(manager.dial(number=NUMBER, purpose="State check", owner_approved=True))
        self.assertEqual(result["code"], "PHONE_USAGE_UNAVAILABLE")
        provider.dial.assert_not_awaited()
        self.assertFalse(self.usage.exists())

        manager, _ = self._manager()
        leg = SimpleNamespace(remote_number=NUMBER, state="incoming", ringing=Mock(),
                              accept=AsyncMock(), reject=AsyncMock(), end_reason="", end_status=0)
        with patch.object(cfg.os, "replace", side_effect=PermissionError("write refused")):
            asyncio.run(manager._incoming(leg))
        leg.accept.assert_not_awaited()
        leg.reject.assert_awaited_once_with(480, "usage_unavailable")
        self.assertFalse(self.usage.exists())

    def test_formatted_outbound_destination_is_not_passed_to_provider(self):
        manager, provider = self._manager()
        result = asyncio.run(manager.dial(number="+1 (202) 555-0123", purpose="State check", owner_approved=True))
        self.assertEqual(result["code"], "PHONE_NUMBER_INVALID")
        provider.dial.assert_not_awaited()
        self.assertFalse(self.usage.exists())

    def test_corrupt_settings_keep_the_registered_busy_manager(self):
        manager, _ = self._manager()
        manager.active = SimpleNamespace(snapshot=lambda: {"state": "answered"})
        manager.stop = AsyncMock()
        daemon = Daemon(self.state, None, "")
        daemon.manager = manager
        daemon._fingerprint = cfg.fingerprint(manager.config)
        self.settings.write_text("{", encoding="utf-8")
        asyncio.run(daemon._check_settings())
        manager.stop.assert_not_awaited()
        self.assertIs(daemon.manager, manager)
        failed = asyncio.run(daemon.handle("reload", {}))
        self.assertEqual(failed["code"], "PHONE_SETTINGS_UNAVAILABLE")
        self.assertEqual(failed["status"]["line"]["registration"], "registered")
        self.assertTrue(failed["status"]["line_busy"])
        self.assertEqual(self.settings.read_text(), "{")
        self.settings.write_text(json.dumps(manager.config), encoding="utf-8")
        asyncio.run(daemon._check_settings())
        self.assertEqual(manager.settings_error, "")
        self.assertNotIn("settings_error", asyncio.run(daemon.handle("status", {})))
        manager.stop.assert_not_awaited()

    def test_plugin_status_keeps_live_facts_without_a_connect_account_on_read_error(self):
        self.settings.write_text("{", encoding="utf-8")
        live = {"ok": True, "line": {"registration": "registered"}, "line_busy": True}
        with patch.object(plugin, "_STATE_DIR", self.state), patch.object(plugin, "_ask", return_value=live), \
                patch.object(plugin, "apply_saved_password"), patch.object(plugin, "_json", side_effect=lambda p: p):
            result = asyncio.run(plugin._status_route(None))
        self.assertEqual(result["line"]["registration"], "registered")
        self.assertTrue(result["on_call"])
        self.assertEqual(result["connect"], [])
        self.assertEqual(result["settings_error"]["code"], "PHONE_SETTINGS_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
