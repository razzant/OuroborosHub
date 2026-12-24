"""Exercise the optional MCP session contract and the prepared search source through the shipped client."""
from __future__ import annotations

import copy
import email.message
import http.client
import io
import json
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request
import urllib.response

from skills.keenable import keenable_client as client
from skills.keenable import plugin


ROOT = Path(__file__).resolve().parents[1]
# Actual 2026-10-04 keyless InitializeResult, without request/network identifiers.
INITIALIZE = json.loads((ROOT / "tests/fixtures/keenable/initialize-sessionless.json")
                        .read_text(encoding="utf-8"))


class MCPTransport:
    """In-process MCP peer; tool text is synthetic, never copied from a website."""

    def __init__(self, session_id=None):
        self.session_id = session_id
        self.initialize_body = copy.deepcopy(INITIALIZE)
        self.initialize_status = 200
        self.notify_response = (202, {}, "")
        self.tool_responses = []
        self.calls = []

    @property
    def methods(self):
        return [call["payload"]["method"] for call in self.calls]

    def __call__(self, url, body, headers, timeout):
        payload = json.loads(body.decode("utf-8"))
        self.calls.append({"url": url, "payload": payload, "headers": dict(headers), "timeout": timeout})
        method = payload["method"]
        if method == "initialize":
            # Mixed case covers the same normalization as the urllib transport.
            reply_headers = {"Mcp-Session-Id": self.session_id} if self.session_id else {}
            text = self.initialize_body
            if not isinstance(text, str):
                text = json.dumps(text)
            return self.initialize_status, reply_headers, text
        if method == "notifications/initialized":
            return self.notify_response
        if self.tool_responses:
            response = self.tool_responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        text = "Title: Test source\nURL: https://example.org/\n"
        if payload["params"]["name"] == "search_web_pages":
            text += "Published: 2026-10-01\nAcquired: 2026-10-04\nSnippets: Synthetic search result."
        else:
            text += "\nSynthetic page content."
        return 200, {}, json.dumps({"jsonrpc": "2.0", "id": 2,
                                   "result": {"content": [{"type": "text", "text": text}]}})


class KeenableTransportTests(unittest.TestCase):
    def setUp(self):
        client.reset_session_cache()
        self.addCleanup(client.reset_session_cache)

    def call(self, transport, key=""):
        return client.search({"query": "Synthetic test"}, key=key, transport=transport)

    def test_stateful_and_sessionless_search_fetch_share_initialization(self):
        for session_id in (None, "issued-session"):
            with self.subTest(session_id=session_id):
                client.reset_session_cache()
                peer = MCPTransport(session_id)
                search = self.call(peer)
                fetch = client.fetch({"url": "https://example.org/"}, transport=peer)
                self.assertTrue(search["ok"], search)
                self.assertEqual(search["results"][0]["url"], "https://example.org/")
                self.assertTrue(fetch["ok"], fetch)
                self.assertIn("Synthetic page content.", fetch["content"])
                self.assertEqual(peer.methods, ["initialize", "notifications/initialized",
                                                "tools/call", "tools/call"])
                self.assertNotIn("MCP-Protocol-Version", peer.calls[0]["headers"])
                self.assertNotIn("Mcp-Session-Id", peer.calls[0]["headers"])
                for call in peer.calls[1:]:
                    self.assertEqual(call["headers"]["MCP-Protocol-Version"], client.PROTOCOL_VERSION)
                    self.assertEqual(call["headers"].get("Mcp-Session-Id"), session_id)

    def test_key_change_reinitializes_both_modes_without_auth_fallback(self):
        for session_id in (None, "issued-session"):
            with self.subTest(session_id=session_id):
                client.reset_session_cache()
                peer = MCPTransport(session_id)
                for key in ("", "synthetic-key-a", "synthetic-key-a", "synthetic-key-b", ""):
                    before = len(peer.calls)
                    self.assertTrue(self.call(peer, key)["ok"])
                    for call in peer.calls[before:]:
                        self.assertEqual(call["headers"].get("X-API-Key", ""), key)
                self.assertEqual(peer.methods.count("initialize"), 4)
                self.assertEqual(peer.methods.count("tools/call"), 5)

    def test_reset_and_plugin_unload_forget_id_version_and_key(self):
        for session_id in (None, "issued-session"):
            for reset in (client.reset_session_cache, plugin._on_unload):
                with self.subTest(session_id=session_id, reset=reset.__name__):
                    client.reset_session_cache()
                    peer = MCPTransport(session_id)
                    self.assertTrue(self.call(peer, "synthetic-key")["ok"])
                    reset()
                    self.assertTrue(all(value is None for value in client._SESSION.values()))
                    self.assertTrue(self.call(peer, "synthetic-key")["ok"])
                    self.assertEqual(peer.methods.count("initialize"), 2)

    def test_call_uses_its_session_snapshot_after_shared_cache_changes(self):
        peer = MCPTransport("issued-session")
        ensure = client._ensure_session

        def replace_cache(*args, **kwargs):
            snapshot = ensure(*args, **kwargs)
            client.reset_session_cache()
            return snapshot

        with patch.object(client, "_ensure_session", side_effect=replace_cache):
            self.assertTrue(self.call(peer)["ok"])
        self.assertEqual(peer.calls[-1]["headers"]["Mcp-Session-Id"], "issued-session")
        self.assertEqual(peer.calls[-1]["headers"]["MCP-Protocol-Version"], client.PROTOCOL_VERSION)

    def test_expired_stateful_session_recovers_once(self):
        for next_session in (None, "new-session"):
            with self.subTest(next_session=next_session):
                client.reset_session_cache()
                peer = MCPTransport("issued-session")
                peer.tool_responses = [(404, {}, "Session expired")]

                def expire(*args):
                    response = peer(*args)
                    if response[0] == 404:
                        peer.session_id = next_session
                    return response

                self.assertTrue(self.call(expire)["ok"])
                self.assertEqual(peer.methods, ["initialize", "notifications/initialized", "tools/call"] * 2)
                self.assertEqual(peer.calls[2]["headers"]["Mcp-Session-Id"], "issued-session")
                self.assertNotIn("Mcp-Session-Id", peer.calls[3]["headers"])
                self.assertEqual(peer.calls[-1]["headers"].get("Mcp-Session-Id"), next_session)

    def test_repeated_session_loss_stops_after_one_retry(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(404, {}, "Session expired")] * 2
        response = self.call(peer)
        self.assertEqual(response["error"], "keenable_protocol_error")
        self.assertEqual(peer.methods.count("initialize"), 2)
        self.assertEqual(peer.methods.count("tools/call"), 2)

    def test_stateless_404_and_jsonrpc_errors_do_not_invent_session_recovery(self):
        error = json.dumps({"jsonrpc": "2.0", "id": 2,
                            "error": {"code": -32001, "message": "Not found"}})
        for status, body in ((404, "Endpoint not found"), (200, error)):
            with self.subTest(status=status):
                client.reset_session_cache()
                peer = MCPTransport()
                peer.tool_responses = [(status, {}, body)]
                response = self.call(peer)
                self.assertEqual(response["error"], "keenable_protocol_error")
                self.assertEqual(response["error_class"], "not_read")
                self.assertEqual(peer.methods.count("initialize"), 1)
                self.assertEqual(peer.methods.count("tools/call"), 1)

    def test_stateful_jsonrpc_session_loss_recovers_once(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(200, {}, json.dumps({"jsonrpc": "2.0", "id": 2,
                               "error": {"code": -32001, "message": "Session expired"}}))]
        self.assertTrue(self.call(peer)["ok"])
        self.assertEqual(peer.methods.count("initialize"), 2)

    def test_invalid_initialize_is_not_cached_or_used_for_a_tool(self):
        invalid = ["", "{", "not JSON", "[]", {}, {**INITIALIZE, "result": {}},
                   {**INITIALIZE, "result": None}, {**INITIALIZE, "id": 2},
                   {**INITIALIZE, "id": True}, {**INITIALIZE, "jsonrpc": "1.0"},
                   {"jsonrpc": "2.0", "id": 1,
                    "error": {"code": -32001, "message": "Initialization failed"}}]
        for field, value in (("protocolVersion", None), ("protocolVersion", "1900-01-01"),
                             ("capabilities", None), ("serverInfo", {})):
            invalid.append({**INITIALIZE, "result": {**INITIALIZE["result"], field: value}})
        for body in invalid:
            with self.subTest(body=body):
                client.reset_session_cache()
                peer = MCPTransport()
                peer.initialize_body = body
                response = self.call(peer)
                self.assertEqual(response["error"], "keenable_protocol_error")
                self.assertEqual(peer.methods, ["initialize"])
                peer.initialize_body = copy.deepcopy(INITIALIZE)
                self.assertTrue(self.call(peer)["ok"])
                self.assertEqual(peer.methods.count("initialize"), 2)

    def test_http_failures_remain_typed_without_retry_or_keyless_fallback(self):
        cases = [(400, "keenable_protocol_error"), (401, "keenable_auth_invalid_key"),
                 (429, "keenable_rate_limited"), (503, "keenable_server_error")]
        for stage in ("initialize", "tools/call"):
            for status, expected in cases:
                with self.subTest(stage=stage, status=status):
                    client.reset_session_cache()
                    peer = MCPTransport("issued-session")
                    if stage == "initialize":
                        peer.initialize_status = status
                    else:
                        peer.tool_responses = [(status, {}, "Synthetic vendor failure")]
                    response = self.call(peer, "synthetic-key")
                    self.assertEqual(response["error"], expected)
                    self.assertEqual(peer.methods.count("initialize"), 1)
                    self.assertEqual(peer.methods.count("tools/call"), int(stage == "tools/call"))
                    self.assertTrue(all(call["headers"].get("X-API-Key") == "synthetic-key"
                                        for call in peer.calls))

    def test_initialize_404_is_not_a_lost_session(self):
        peer = MCPTransport()
        peer.initialize_status = 404
        self.assertEqual(self.call(peer)["error"], "keenable_protocol_error")
        self.assertEqual(peer.methods, ["initialize"])

    def test_keyless_auth_failure_is_distinct(self):
        peer = MCPTransport()
        peer.initialize_status = 401
        self.assertEqual(self.call(peer)["error"], "keenable_auth_required")
        self.assertEqual(peer.methods, ["initialize"])

    def test_transport_and_tool_failures_keep_existing_taxonomy(self):
        cases = [(TimeoutError(), "keenable_timeout"),
                 (urllib.error.URLError("Synthetic offline"), "keenable_transport_error"),
                 (http.client.IncompleteRead(b""), "keenable_transport_error"),
                 ((200, {}, json.dumps({"result": {"isError": True, "content": [
                     {"type": "text", "text": "Synthetic extraction failure"}]}})), "keenable_tool_error"),
                 ((200, {}, "{}"), "keenable_protocol_error")]
        for failure, expected in cases:
            with self.subTest(expected=expected):
                client.reset_session_cache()
                peer = MCPTransport()
                peer.tool_responses = [failure]
                self.assertEqual(self.call(peer)["error"], expected)
                self.assertEqual(peer.methods.count("tools/call"), 1)

    def test_key_that_cannot_travel_in_a_header_is_refused_without_quoting_it(self):
        peer = MCPTransport()
        response = self.call(peer, "synthetic\nkey")
        self.assertEqual(response["error"], "keenable_auth_invalid_key")
        self.assertNotIn("synthetic", json.dumps(response))
        self.assertEqual(peer.calls, [])

    def test_notification_failure_still_leaves_tools_usable(self):
        peer = MCPTransport()
        peer.notify_response = (503, {}, "Synthetic notification failure")
        self.assertTrue(self.call(peer)["ok"])
        self.assertTrue(self.call(peer)["ok"])
        self.assertEqual(peer.methods.count("initialize"), 1)

    def test_recovery_spends_the_original_operation_budget(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(404, {}, "Session expired")]
        clock = Mock(return_value=100.0)
        durations = iter((20, 5, 15, 15, 5, 1))

        def timed_transport(*args):
            response = peer(*args)
            clock.return_value += next(durations)
            return response

        with patch.object(client.time, "monotonic", clock):
            self.assertTrue(self.call(timed_transport)["ok"])
        self.assertEqual([call["timeout"] for call in peer.calls], [45, 10, 45, 40, 10, 20])

    def test_exhausted_budget_does_not_start_another_request(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(404, {}, "Session expired")]
        clock = Mock(return_value=100.0)

        def slow_transport(*args):
            response = peer(*args)
            if peer.methods[-1] == "tools/call":
                clock.return_value = 179.0
            return response

        with patch.object(client.time, "monotonic", clock):
            self.assertEqual(self.call(slow_transport)["error"], "keenable_timeout")
        self.assertEqual(peer.methods, ["initialize", "notifications/initialized", "tools/call"])

    def test_shipped_envelope_verifier(self):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "skills/keenable/verify_envelope_bounds.py")],
                                capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ALL ENVELOPE BOUNDS HOLD", result.stdout)


KEYLESS = {"status": "ok", "values": {}, "missing": ["KEENABLE_API_KEY"]}
SAVED = {"status": "ok", "values": {"KEENABLE_API_KEY": "synthetic-key"}, "missing": []}
LEGS = ["initialize", "notifications/initialized", "tools/call"]


class SourceHost:
    """The two PluginAPI reads web_search makes; ``stop_at`` counts the asks from one. ``events`` keeps their order.

    ``stop`` is the status answered at ``stop_at``, or what that ask does instead: an exception is raised, any other
    value is returned as the whole answer.
    """

    def __init__(self, settings=KEYLESS, stop_at=None, stop="stop"):
        self.settings = settings
        self.stop_at = stop_at
        self.stop = stop
        self.reads = []
        self.asks = 0
        self.events = []

    def get_settings_state(self, keys):
        self.events.append("settings")
        self.reads.append(keys)
        return self.settings

    def get_stop_state(self):
        self.events.append("stop")
        self.asks += 1
        if self.asks != self.stop_at:
            return {"status": "continue", "reason": "synthetic", "note": ""}
        if isinstance(self.stop, Exception):
            raise self.stop
        if not isinstance(self.stop, str):
            return self.stop
        return {"status": self.stop, "reason": "synthetic", "note": "Stop state of this test"}


class Body(io.BytesIO):
    """A reply body that counts the bytes read from it."""

    consumed = 0

    def read(self, *args):
        data = super().read(*args)
        self.consumed += len(data)
        return data


def tool_reply(text, **result):
    return 200, {}, json.dumps({"jsonrpc": "2.0", "id": 2,
                                "result": {"content": [{"type": "text", "text": text}], **result}})


class KeenableSourceTests(unittest.TestCase):
    """web_search: the same search in the format Ouroboros's search sources share."""

    def setUp(self):
        self.addCleanup(client.reset_session_cache)
        self.bodies = []

    def search(self, peer, host=None, query="Synthetic test", fresh=True):
        """One search through the shipped transport: ``peer`` stands in for the HTTPS exchange alone.

        Its calls keep the headers as urllib opened them (``X-api-key``). ``self.bodies`` gets each reply body and
        ``host.events`` each step that prepares or sends a request. ``fresh=False`` keeps the session that earlier
        calls left cached.
        """
        host = host or SourceHost()

        def step(name, make):
            def run(*args, **kwargs):
                host.events.append(name)
                return make(*args, **kwargs)
            return run

        def https_open(_handler, request):
            status, headers, text = peer(request.full_url, request.data, dict(request.header_items()), request.timeout)
            fields = email.message.Message()
            for name, value in headers.items():
                fields[name] = value
            self.bodies.append(Body(text.encode("utf-8")))
            response = urllib.response.addinfourl(self.bodies[-1], fields, request.full_url, status)
            response.msg = "Synthetic"
            return response

        if fresh:
            client.reset_session_cache()
        with patch.object(urllib.request.HTTPSHandler, "https_open", step("sent", https_open)), \
                patch.object(urllib.request, "Request", step("prepared", urllib.request.Request)), \
                patch.object(urllib.request, "build_opener", step("prepared", urllib.request.build_opener)), \
                patch.object(urllib.request, "getproxies", dict):
            return plugin.web_search(host, query)

    def assertRefused(self, result, reason_code, status="error"):
        self.assertEqual({**result, "error": ""},
                         {"status": status, "results": [], "error": "", "reason_code": reason_code})
        self.assertTrue(result["error"])

    def test_returns_the_shared_object_with_and_without_a_key(self):
        query = "  погода в Казани завтра\n"
        for settings, key in ((KEYLESS, None), (SAVED, "synthetic-key")):
            with self.subTest(key=key):
                peer, host = MCPTransport(), SourceHost(settings)
                self.assertEqual(self.search(peer, host, query), {"status": "ok", "results": [
                    {"title": "Test source", "url": "https://example.org/", "snippet": "Synthetic search result."}]})
                self.assertEqual(peer.methods, LEGS)
                self.assertEqual(peer.calls[-1]["payload"]["params"]["arguments"]["query"], query)
                self.assertEqual({(call["url"], call["headers"].get("X-api-key")) for call in peer.calls},
                                 {(client.MCP_URL, key)})
                self.assertEqual(host.reads, [["KEENABLE_API_KEY"]])

    def test_the_manifest_binds_one_fixed_address_and_requires_no_key(self):
        manifest = (ROOT / "skills/keenable/SKILL.md").read_text(encoding="utf-8").split("---", 2)[1]
        # A top-level key: an app without search sources ignores it and installs the skill as before.
        block = re.search(r"^web_search_provider:\n((?:  .*\n)+)", manifest, re.MULTILINE)[1]
        # No ``setting`` and no ``required_settings``: the address cannot be configured, and the key is optional.
        self.assertEqual(block, "  title: Keenable\n  version: 1\n  tool: web_search_provider\n"
                                f"  endpoint:\n    url: {client.MCP_URL}\n")
        self.assertNotIn("\ncontributes:", manifest)
        self.assertIn('\nplugin_api: "2.0"\n', manifest)
        self.assertIn("\nenv_from_settings: [KEENABLE_API_KEY]\n", manifest)
        permissions = re.search(r"^permissions: \[(.*)\]$", manifest, re.MULTILINE)[1].split(", ")
        self.assertLessEqual({"net", "tool", "read_settings"}, set(permissions))

    def test_only_the_internal_query_declares_a_read(self):
        manifest = (ROOT / "skills/keenable/SKILL.md").read_text(encoding="utf-8").split("---", 2)[1]
        block = re.search(r"^tools:\n((?:  .*\n)+)", manifest, re.MULTILINE)
        self.assertIsNotNone(block)
        self.assertEqual(block[1], "  - {name: web_search_provider, effect: read}\n")

    def test_requests_name_the_release_that_sends_them(self):
        skill = (ROOT / "skills/keenable/SKILL.md").read_text(encoding="utf-8")
        version = re.search(r"^version: (\S+)$", skill.split("---", 2)[1], re.MULTILINE)[1]
        self.assertEqual(client.CLIENT_VERSION, version)
        self.assertIn(f"\n- **{version}:**", skill.split("\n## Changes\n", 1)[1])
        peer = MCPTransport()
        self.assertEqual(self.search(peer)["status"], "ok")
        self.assertEqual(peer.calls[0]["payload"]["params"]["clientInfo"],
                         {"name": client.CLIENT_NAME, "version": version})
        self.assertEqual({call["headers"]["User-agent"] for call in peer.calls}, {f"{client.CLIENT_NAME}/{version}"})

    def test_a_refused_settings_read_ends_the_search_before_any_request(self):
        """The host raises when the settings differ from the ones it approved; nothing here may absorb that."""
        peer, host = MCPTransport(), SourceHost()
        with patch.object(host, "get_settings_state", side_effect=ValueError("Synthetic change")), \
                self.assertRaises(ValueError):
            self.search(peer, host)
        self.assertEqual((host.asks, peer.calls), (0, []))

    def test_a_key_that_cannot_be_used_never_becomes_a_keyless_search(self):
        closed = {"values": {}, "missing": []}
        cases = [({"status": "unknown", **closed}, "settings_unknown"),
                 ({"status": "access_closed", **closed}, "access_closed"),
                 # In neither list: saved, but the owner has not granted it to the skill.
                 ({"status": "ok", **closed}, "missing_grants"),
                 ({**SAVED, "values": {"KEENABLE_API_KEY": "synthetic\nkey"}}, "auth_rejected")]
        # Listed as readable, yet not a key: neither the text "None" nor a search without one may follow.
        cases += [({**SAVED, "values": {"KEENABLE_API_KEY": value}}, "settings_unknown") for value in (None, "  ", 7)]
        for settings, reason_code in cases:
            with self.subTest(settings=settings):
                peer = MCPTransport()
                result = self.search(peer, SourceHost(settings))
                self.assertRefused(result, reason_code)
                self.assertNotIn("synthetic", result["error"])
                self.assertEqual(peer.calls, [])

    def test_a_status_that_settles_the_answer_ends_the_search_with_its_body_unread(self):
        """On every leg, the notification included: the client lets that one fail, and a redirect, a key refusal or a
        rate limit is more than protocol noise. A refusal without a key differs from a refused key, and neither is
        tried the other way."""
        cases = [(302, KEYLESS, "redirect_refused"), (307, SAVED, "redirect_refused"),
                 (401, SAVED, "auth_rejected"), (403, SAVED, "auth_rejected"),
                 (401, KEYLESS, "not_configured"), (403, KEYLESS, "not_configured"),
                 (429, KEYLESS, "rate_limited"), (429, SAVED, "rate_limited")]
        for stage in LEGS:
            for status, settings, reason_code in cases:
                with self.subTest(stage=stage, status=status, keyed=settings is SAVED):
                    peer, self.bodies = MCPTransport(), []
                    reply = (status, {"Location": "https://elsewhere.test/mcp"}, "synthetic-provider-detail")
                    if stage == "initialize":
                        peer.initialize_status = status
                    elif stage == "notifications/initialized":
                        peer.notify_response = reply
                    else:
                        peer.tool_responses = [reply]
                    result = self.search(peer, SourceHost(settings))
                    self.assertRefused(result, reason_code)
                    self.assertNotIn("synthetic-provider-detail", result["error"])
                    self.assertEqual(peer.methods, LEGS[:LEGS.index(stage) + 1])
                    self.assertEqual({(call["url"], call["headers"].get("X-api-key")) for call in peer.calls},
                                     {(client.MCP_URL, settings["values"].get("KEENABLE_API_KEY"))})
                    self.assertEqual((self.bodies[-1].consumed, self.bodies[-1].closed), (0, True))

    def test_the_notification_keeps_its_202_and_its_other_failures_stay_advisory(self):
        for reply in ((202, {}, ""), (202, {"Content-Length": "0"}, ""), (400, {}, "Synthetic refusal"),
                      (503, {}, "Synthetic outage")):
            with self.subTest(status=reply[0], headers=reply[1]):
                peer = MCPTransport()
                peer.notify_response = reply
                self.assertEqual(self.search(peer)["status"], "ok")
                self.assertEqual(peer.methods, LEGS)

    def test_stop_is_asked_before_every_request(self):
        """Last before each one: its Request and its opener are ready by then, and only the opening follows."""
        leg = ["prepared", "prepared", "stop", "sent"]
        for stop_at in range(1, 5):
            with self.subTest(stop_at=stop_at):
                peer, host = MCPTransport("issued-session"), SourceHost(SAVED, stop_at=stop_at)
                result = self.search(peer, host)
                self.assertEqual(host.events, ["settings", *leg * 3][:4 * stop_at])
                if stop_at < 4:
                    self.assertRefused(result, "stopped")
                else:
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual({(call["url"], call["headers"]["X-api-key"]) for call in peer.calls},
                                     {(client.MCP_URL, "synthetic-key")})
        host = SourceHost(stop_at=1, stop="unbound")
        self.assertRefused(self.search(MCPTransport(), host), "stopped")
        self.assertNotIn("sent", host.events)

    def test_a_stop_check_that_fails_sends_nothing_and_is_not_the_providers_failure(self):
        """Also before the query itself, where a failure of the request would leave the outcome unknown."""
        failures = (OSError("Synthetic host failure"), TimeoutError(), RuntimeError("Synthetic host failure"),
                    None, {}, {"reason": "synthetic", "note": ""}, {"status": None})
        for failure in failures:
            for stop_at in (1, 2, 3):
                with self.subTest(failure=repr(failure), stop_at=stop_at):
                    peer, host = MCPTransport(), SourceHost(stop_at=stop_at, stop=failure)
                    result = self.search(peer, host)
                    self.assertRefused(result, "stopped")
                    self.assertIn("was not sent", result["error"])
                    self.assertNotIn("Synthetic", result["error"])
                    self.assertEqual((host.events.count("sent"), peer.methods), (stop_at - 1, LEGS[:stop_at - 1]))

    def test_a_lost_session_ends_the_search_and_only_the_next_one_initializes(self):
        """The server may have accepted the query before it reported the loss, so the query is not sent again."""
        error = json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -32001, "message": "Session expired"}})
        for reply in ((404, {}, "Session expired"), (200, {}, error)):
            for cached in (False, True):
                with self.subTest(status=reply[0], cached=cached):
                    client.reset_session_cache()
                    peer, host = MCPTransport("issued-session"), SourceHost(SAVED)
                    if cached:
                        self.assertEqual(self.search(peer, host, fresh=False)["status"], "ok")
                        peer.calls.clear()
                    peer.tool_responses = [reply]
                    self.assertRefused(self.search(peer, host, fresh=False), "provider_outcome_unknown")
                    lost = ["tools/call"] if cached else LEGS
                    self.assertEqual(peer.methods, lost)
                    peer.session_id = "new-session"
                    self.assertEqual(self.search(peer, host, fresh=False)["status"], "ok")
                    self.assertEqual(peer.methods, lost + LEGS)
                    self.assertEqual(peer.calls[-1]["headers"]["Mcp-session-id"], "new-session")
                    self.assertEqual({(call["url"], call["headers"]["X-api-key"]) for call in peer.calls},
                                     {(client.MCP_URL, "synthetic-key")})

    def test_a_lost_session_leaves_the_one_an_overlapping_call_opened(self):
        peer = MCPTransport("issued-session")
        peer.tool_responses = [(404, {}, "Session expired")]

        def overlapped(*args):
            reply = peer(*args)
            if reply[0] == 404:  # before this reply is read, another call replaces the expired session
                client.reset_session_cache()
                peer.session_id = "newer-session"
                self.assertTrue(client.search({"query": "Overlapping test"}, transport=peer)["ok"])
                peer.calls.clear()
            return reply

        self.assertRefused(self.search(overlapped), "provider_outcome_unknown")
        self.assertEqual(self.search(peer, fresh=False)["status"], "ok")
        self.assertEqual([(call["payload"]["method"], call["headers"]["Mcp-session-id"]) for call in peer.calls],
                         [("tools/call", "newer-session")])

    def test_only_a_query_that_may_have_left_has_an_unknown_outcome(self):
        dropped = ssl.SSLEOFError(8, "Synthetic end of stream")
        dropped.reason = None  # as the ssl module raises it when OpenSSL names no reason
        lost = [TimeoutError(), urllib.error.URLError(TimeoutError("Synthetic timeout")),
                http.client.RemoteDisconnected("Synthetic disconnect"), http.client.IncompleteRead(b""), dropped]
        unsent = [urllib.error.URLError(reason) for reason in (
            socket.gaierror(8, "Synthetic name failure"), ConnectionRefusedError(61, "Synthetic refusal"),
            ssl.SSLCertVerificationError(1, "Synthetic certificate failure"))]
        for failures, reason_code in ((lost, "provider_outcome_unknown"), (unsent, "provider_unreachable")):
            for failure in failures:
                with self.subTest(leg="tools/call", failure=repr(failure)):
                    peer = MCPTransport()
                    peer.tool_responses = [failure]
                    result = self.search(peer)
                    self.assertRefused(result, reason_code)
                    self.assertNotIn("None", result["error"])
                    self.assertEqual(peer.methods, LEGS)
        for failure in lost:
            with self.subTest(leg="initialize", failure=repr(failure)):
                peer = Mock(side_effect=failure)
                self.assertRefused(self.search(peer), "provider_unreachable")
                peer.assert_called_once()

    def test_a_reply_shorter_than_it_declares_is_never_parsed(self):
        """urllib hands such a body over as if it were whole. After the query left, its outcome is unknown."""
        whole = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [
            {"type": "text", "text": "Title: Тест\nURL: https://example.org/\nSnippets: Text"}]}}, ensure_ascii=False)
        size = len(whole.encode("utf-8"))
        self.assertGreater(size, len(whole))  # the declared length counts bytes
        peer = MCPTransport()
        peer.tool_responses = [(200, {"Content-Length": str(size)}, whole)]
        self.assertEqual(self.search(peer)["status"], "ok")
        # Readable JSON, broken JSON and nothing at all: the declaration decides before any of them is parsed.
        for body in (whole, whole[:40], ""):
            with self.subTest(leg="tools/call", body=body[:12]):
                peer = MCPTransport()
                peer.tool_responses = [(200, {"Content-Length": str(size + 1)}, body)]
                self.assertRefused(self.search(peer), "provider_outcome_unknown")
                self.assertEqual(peer.methods, LEGS)
        peer = MCPTransport()

        def short_initialize(*args):
            status, headers, text = peer(*args)
            return status, {**headers, "Content-Length": str(len(text.encode("utf-8")) + 1)}, text

        self.assertRefused(self.search(short_initialize), "provider_unreachable")
        self.assertEqual(peer.methods, ["initialize"])
        # A failure status keeps its own meaning whatever length it declares.
        peer = MCPTransport()
        peer.tool_responses = [(503, {"Content-Length": "999"}, "Synthetic outage")]
        self.assertRefused(self.search(peer), "provider_response_failed")

    def test_a_reply_to_another_request_is_not_this_search(self):
        result = {"content": [{"type": "text", "text": "Title: Good\nURL: https://example.org/a\nSnippets: Text"}]}
        for envelope in ({"jsonrpc": "2.0", "id": 3}, {"jsonrpc": "2.0", "id": "2"}, {"jsonrpc": "2.0", "id": True},
                         {"jsonrpc": "2.0", "id": None}, {"jsonrpc": "2.0"}, {"jsonrpc": "1.0", "id": 2}, {"id": 2}):
            with self.subTest(envelope=envelope):
                reply = (200, {}, json.dumps({**envelope, "result": result}))
                peer = MCPTransport()
                peer.tool_responses = [reply]
                self.assertRefused(self.search(peer), "provider_response_failed")
                self.assertEqual(peer.methods, LEGS)
                # The two tools and the widget read such a reply as they did before.
                client.reset_session_cache()
                peer.tool_responses = [reply]
                self.assertTrue(client.search({"query": "Synthetic test"}, transport=peer)["ok"])

    def test_refusals_keep_their_cause(self):
        error = json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -32602, "message": "Synthetic refusal"}})
        for response, reason_code in (((302, {"location": "https://elsewhere.test/"}, ""), "redirect_refused"),
                                      ((429, {}, "Synthetic quota"), "rate_limited"),
                                      ((503, {}, "Synthetic outage"), "provider_response_failed"),
                                      ((200, {}, error), "provider_response_failed"),
                                      (tool_reply(""), "provider_response_failed"),
                                      (tool_reply("Synthetic failure", isError=True), "provider_response_failed")):
            with self.subTest(response=response):
                peer = MCPTransport()
                peer.tool_responses = [response]
                self.assertRefused(self.search(peer), reason_code)
                self.assertEqual(peer.methods.count("tools/call"), 1)

    def test_status_follows_the_links_that_can_be_used(self):
        good = "Title: Good\nURL: https://example.org/a\nSnippets: Text"
        row = {"title": "Good", "url": "https://example.org/a", "snippet": "Text"}
        unusable = ["Title: No address", "Title: FTP\nURL: ftp://example.org/a",
                    f"Title: Cut address\nURL: https://example.org/{'a' * client.FIELD_CHAR_LIMIT}"]

        def answer(*blocks):
            peer = MCPTransport()
            peer.tool_responses = [tool_reply("\n\n---\n\n".join(blocks))]
            return self.search(peer)

        for block in (*unusable, "no labels here"):
            with self.subTest(beside_a_good_record=block[:30]):
                self.assertEqual(answer(good, block), {"status": "partial", "results": [row]})
        self.assertEqual(answer(*([good] * (client.MAX_RESULTS + 1))),
                         {"status": "partial", "results": [row] * client.MAX_RESULTS})
        # Records without one usable link are a reply this source could not read.
        for block in unusable:
            with self.subTest(alone=block[:30]):
                self.assertRefused(answer(block), "provider_response_failed", status="unparsed")

    def test_built_in_search_keeps_mcp_content_block_boundaries(self):
        first = {"title": "First", "url": "https://example.org/first", "snippet": "First snippet"}
        second = {"title": "Second", "url": "https://example.org/second", "snippet": "Second snippet"}

        def text(row):
            return {"type": "text", "text": f"Title: {row['title']}\nURL: {row['url']}\nSnippets: {row['snippet']}"}

        malformed = (
            {"type": "text", "text": "Title: Broken\nSnippets: No URL"},
            {"type": "text", "text": "Provider notice"},
            {"type": "text", "text": ""},
            {"type": "text", "text": {"unexpected": "not text"}},
            {"type": "resource", "resource": {"uri": "https://example.org/note"}},
        )
        cases = [([text(first), text(second)], "ok", [first, second]),
                 ([text(first), {"type": "text", "text": "\n\n---\n\n".join(
                     (text(second)["text"], text(first)["text"]))}], "ok", [first, second, first])]
        cases += [([text(first), block], "partial", [first]) for block in malformed]
        for blocks, status, rows in cases:
            with self.subTest(blocks=blocks):
                peer = MCPTransport()
                peer.tool_responses = [tool_reply("", content=blocks)]
                self.assertEqual(self.search(peer), {"status": status, "results": rows})
                self.assertEqual(peer.methods, LEGS)

    def test_source_link_eligibility_precedes_result_count_limit(self):
        rejected = (
            "Title: No address",
            "Title: Not HTTP\nURL: ftp://example.org/a",
            f"Title: Over field limit\nURL: https://example.org/{'a' * client.FIELD_CHAR_LIMIT}",
        )
        rows = [{"title": title, "url": f"https://example.org/{title}", "snippet": ""}
                for title in ("First", "Second")]
        for block in rejected:
            with self.subTest(record=block.splitlines()[0]):
                parts = [block] * client.MAX_RESULTS + [f"Title: {row['title']}\nURL: {row['url']}" for row in rows]
                reply = tool_reply("", content=[{"type": "text", "text": part} for part in parts])
                peer = MCPTransport()
                peer.tool_responses = [reply]
                self.assertEqual(self.search(peer), {"status": "partial", "results": rows})
                self.assertEqual(peer.methods, LEGS)

    def test_source_skips_a_link_that_would_be_shortened_by_remaining_budget(self):
        first = {"title": "", "url": "https://example.org/first", "snippet": "x" * 250}
        last = {"title": "Last", "url": "https://example.org/last", "snippet": ""}
        oversized = "https://example.org/" + "a" * 250  # valid and under the per-field limit
        peer = MCPTransport()
        peer.tool_responses = [tool_reply("\n\n---\n\n".join((
            f"URL: {first['url']}\nSnippets: {first['snippet']}", f"URL: {oversized}",
            f"Title: {last['title']}\nURL: {last['url']}",
        )))]
        with patch.object(client, "RESULTS_TEXT_BUDGET", 500):
            self.assertEqual(self.search(peer), {"status": "partial", "results": [first, last]})
        self.assertEqual(peer.methods, LEGS)

    def test_standalone_tools_retain_their_text_projection(self):
        first = "Title: First\nURL: https://example.org/first\nSnippets: First snippet"
        second = "Title: Second\nURL: https://example.org/second\nSnippets: Second snippet"
        reply = tool_reply("", content=[{"type": "text", "text": part} for part in (first, second)])
        client.reset_session_cache()
        peer = MCPTransport()
        peer.tool_responses = [reply, reply]
        with patch.object(client, "_urllib_transport", peer), patch.object(plugin, "_api_key", return_value=""):
            result = json.loads(plugin._tool_search(query="Synthetic test", include_raw=True))
            page = json.loads(plugin._tool_fetch(url="https://example.org/first"))
        self.assertTrue(result["ok"])
        self.assertEqual((result["parse_status"], result["count"], result["raw"]),
                         ("records", 1, f"{first}\n{second}"))
        self.assertEqual(result["results"][0]["snippet"], f"First snippet\n{second}")
        self.assertTrue(page["ok"])
        self.assertIn(second, page["content"])
        self.assertEqual(peer.methods, [*LEGS, "tools/call"])

    def test_only_the_confirmed_no_match_form_is_empty(self):
        marker = {"type": "text", "text": "No results found."}
        good = {"type": "text", "text": "Title: Good\nURL: https://example.org/\nSnippets: Text"}

        def run(content, **metadata):
            peer = MCPTransport()
            reply = (200, {}, json.dumps({"jsonrpc": "2.0", "id": 2,
                                         "result": {"content": content, **metadata}}))
            peer.tool_responses = [reply]
            result = self.search(peer)
            self.assertEqual(peer.methods, LEGS)
            client.reset_session_cache()
            peer.tool_responses = [reply]
            legacy = client.search({"query": "Synthetic test"}, transport=peer)
            self.assertNotIn("explicit_empty", legacy)
            return result, legacy

        for text in ("No results found", " No results found.\n"):
            self.assertEqual(run([{**marker, "text": text}], isError=False)[0], {"status": "empty", "results": []})
        for text in ("Search temporarily unavailable", '{"matches":[]}', "No results found for this attempt."):
            result, legacy = run([{"type": "text", "text": text}])
            self.assertRefused(result, "provider_response_failed", status="unparsed")
            self.assertEqual((legacy["parse_status"], legacy["count"], legacy["raw"]),
                             ("no_records", 0, text))
        for content, metadata in (
            ([marker, {"type": "resource", "resource": {"uri": "https://example.org/"}}], {}),
            ([marker, {"type": "text", "text": ""}], {}),
            ([marker], {"structuredContent": {"results": [{}]}}),
            ([marker], {"isError": 0}),
        ):
            with self.subTest(content=content, metadata=metadata):
                self.assertRefused(run(content, **metadata)[0], "provider_response_failed", status="unparsed")
        self.assertRefused(run([marker], isError=True)[0], "provider_response_failed")
        self.assertEqual(run([good], structuredContent={"other": "still a readable record"})[0],
                         {"status": "ok", "results": [
                             {"title": "Good", "url": "https://example.org/", "snippet": "Text"}]})

    def test_source_reports_a_clipped_snippet_and_omits_remote_error_text(self):
        peer = MCPTransport()
        peer.tool_responses = [tool_reply("Title: Example\nURL: https://example.org/\nSnippets: "
                                          + "x" * (client.SNIPPET_CHAR_LIMIT + 1))]
        result = self.search(peer)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["results"][0]["url"], "https://example.org/")
        peer = MCPTransport()
        peer.tool_responses = [(503, {}, "synthetic-provider-detail")]
        refusal = self.search(peer, SourceHost(SAVED))
        self.assertRefused(refusal, "provider_response_failed")
        self.assertNotIn("synthetic-provider-detail", refusal["error"])

    def test_query_is_checked_before_the_host_is_asked(self):
        for query in ("", " \n", None, 7, "я" * 2001):
            with self.subTest(query=str(query)[:10]):
                peer, host = MCPTransport(), SourceHost()
                self.assertRefused(self.search(peer, host, query), "query_limit")
                self.assertEqual((host.reads, host.asks, peer.calls), ([], 0, []))
        self.assertEqual(self.search(MCPTransport(), query="я" * 2000)["status"], "ok")

    def test_redirect_is_reported_and_not_followed(self):
        for location in ("https://elsewhere.test/mcp", "http://[broken"):
            with self.subTest(location=location):
                peer = Mock(return_value=(302, {"Location": location}, ""))
                self.assertRefused(self.search(peer), "redirect_refused")
                self.assertEqual([call.args[0] for call in peer.call_args_list], [client.MCP_URL])


if __name__ == "__main__":
    unittest.main()
