"""Exercise the optional MCP session contract and the prepared search source through the shipped client."""
from __future__ import annotations

import copy
import email.message
import http.client
import io
import json
from pathlib import Path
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


class SourceHost:
    """The two PluginAPI reads web_search makes; ``stop_at`` counts the asks from one. ``events`` keeps their order."""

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
        return {"status": self.stop if self.asks == self.stop_at else "continue",
                "reason": "synthetic", "note": "Stop state of this test"}


def tool_reply(text, **result):
    return 200, {}, json.dumps({"jsonrpc": "2.0", "id": 2,
                                "result": {"content": [{"type": "text", "text": text}], **result}})


class KeenableSourceTests(unittest.TestCase):
    """web_search: the same search in the format Ouroboros's search sources share."""

    def setUp(self):
        self.addCleanup(client.reset_session_cache)

    def search(self, peer, host=None, query="Synthetic test", fresh=True):
        """One search answered by ``peer``; ``fresh=False`` keeps the session that earlier calls left cached."""
        if fresh:
            client.reset_session_cache()

        def transport(url, body, headers, timeout, before_open):
            before_open()
            return peer(url, body, headers, timeout)

        with patch.object(plugin, "direct_transport", transport):
            return plugin.web_search(host or SourceHost(), query)

    def search_shipped(self, peer, host):
        """One search through the shipped transport: ``peer`` stands in for the HTTPS exchange alone, and
        ``host.events`` also gets each step that prepares or sends a request."""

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
            response = urllib.response.addinfourl(io.BytesIO(text.encode("utf-8")), fields, request.full_url, status)
            response.msg = "Synthetic"
            return response

        client.reset_session_cache()
        with patch.object(urllib.request.HTTPSHandler, "https_open", step("sent", https_open)), \
                patch.object(urllib.request, "Request", step("prepared", urllib.request.Request)), \
                patch.object(urllib.request, "build_opener", step("prepared", urllib.request.build_opener)), \
                patch.object(urllib.request, "getproxies", dict):
            return plugin.web_search(host, "Synthetic test")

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
                self.assertEqual(peer.calls[-1]["payload"]["params"]["arguments"]["query"], query)
                self.assertEqual({call["headers"].get("X-API-Key") for call in peer.calls}, {key})
                self.assertEqual(host.reads, [["KEENABLE_API_KEY"]])

    def test_queries_go_to_the_address_the_manifest_asks_the_owner_to_confirm(self):
        manifest = (ROOT / "skills/keenable/SKILL.md").read_text(encoding="utf-8").split("---", 2)[1]
        # A top-level key: an app without search sources ignores it and installs the skill as before.
        self.assertIn("\nweb_search_provider:\n  title: Keenable\n  version: 1\n  tool: web_search_provider\n"
                      f"  endpoint:\n    url: {client.MCP_URL}\n", manifest)
        self.assertNotIn("\ncontributes:", manifest)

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
        for settings, reason_code in cases:
            with self.subTest(settings=settings):
                peer = MCPTransport()
                result = self.search(peer, SourceHost(settings))
                self.assertRefused(result, reason_code)
                self.assertNotIn("synthetic", result["error"])
                self.assertEqual(peer.calls, [])

    def test_a_rejected_key_is_not_retried_without_it(self):
        for stage in ("initialize", "notifications/initialized", "tools/call"):
            with self.subTest(stage=stage):
                peer = MCPTransport()
                if stage == "initialize":
                    peer.initialize_status = 401
                elif stage == "notifications/initialized":
                    peer.notify_response = (403, {}, "Synthetic refusal")
                else:
                    peer.tool_responses = [(401, {}, "Synthetic refusal")]
                self.assertRefused(self.search(peer, SourceHost(SAVED)), "auth_rejected")
                self.assertEqual((peer.methods[-1], peer.methods.count(stage)), (stage, 1))
                self.assertEqual({call["headers"].get("X-API-Key") for call in peer.calls}, {"synthetic-key"})

    def test_stop_is_asked_before_every_request(self):
        """Last before each one: its Request and its opener are ready by then, and only the opening follows."""
        leg = ["prepared", "prepared", "stop", "sent"]
        for stop_at in range(1, 5):
            with self.subTest(stop_at=stop_at):
                peer, host = MCPTransport("issued-session"), SourceHost(SAVED, stop_at=stop_at)
                result = self.search_shipped(peer, host)
                self.assertEqual(host.events, ["settings", *leg * 3][:4 * stop_at])
                if stop_at < 4:
                    self.assertRefused(result, "stopped")
                else:
                    self.assertEqual(result["status"], "ok")
                    # urllib's spelling of the header: these are the requests as they were opened.
                    self.assertEqual({(call["url"], call["headers"]["X-api-key"]) for call in peer.calls},
                                     {(client.MCP_URL, "synthetic-key")})
        host = SourceHost(stop_at=1, stop="unbound")
        self.assertRefused(self.search_shipped(MCPTransport(), host), "stopped")
        self.assertNotIn("sent", host.events)

    def test_a_lost_session_ends_the_search_and_only_the_next_one_initializes(self):
        """The server may have accepted the query before it reported the loss, so the query is not sent again."""
        every_leg = ["initialize", "notifications/initialized", "tools/call"]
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
                    lost = ["tools/call"] if cached else every_leg
                    self.assertEqual(peer.methods, lost)
                    peer.session_id = "new-session"
                    self.assertEqual(self.search(peer, host, fresh=False)["status"], "ok")
                    self.assertEqual(peer.methods, lost + every_leg)
                    self.assertEqual(peer.calls[-1]["headers"]["Mcp-Session-Id"], "new-session")
                    self.assertEqual({(call["url"], call["headers"]["X-API-Key"]) for call in peer.calls},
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
        self.assertEqual([(call["payload"]["method"], call["headers"]["Mcp-Session-Id"]) for call in peer.calls],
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
                    self.assertEqual(peer.methods, ["initialize", "notifications/initialized", "tools/call"])
        for failure in lost:
            with self.subTest(leg="initialize", failure=repr(failure)):
                peer = Mock(side_effect=failure)
                self.assertRefused(self.search(peer), "provider_unreachable")
                peer.assert_called_once()

    def test_refusals_keep_their_cause(self):
        error = json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -32602, "message": "Synthetic refusal"}})
        for response, reason_code in (((302, {"location": "https://elsewhere.test/"}, ""), "redirect_refused"),
                                      ((429, {}, "Synthetic quota"), "rate_limited"),
                                      ((503, {}, "Synthetic outage"), "provider_response_failed"),
                                      ((200, {}, error), "provider_response_failed"),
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
        for block in unusable:
            with self.subTest(alone=block[:30]):
                self.assertRefused(answer(block), "provider_response_failed", status="unparsed")
        # The legacy envelope can preserve raw text, but the source does not treat it as an empty marker.
        nothing = answer("No results found.")
        self.assertRefused(nothing, "provider_response_failed", status="unparsed")
        self.assertNotIn("No results found.", nothing["error"])

    def test_source_reports_a_clipped_snippet_and_omits_remote_error_text(self):
        peer = MCPTransport()
        peer.tool_responses = [tool_reply("Title: Example\nURL: https://example.org/\nSnippets: "
                                          + "x" * (client.SNIPPET_CHAR_LIMIT + 1))]
        result = self.search(peer)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["results"][0]["url"], "https://example.org/")
        peer = MCPTransport()
        peer.tool_responses = [(401, {}, "synthetic-provider-detail")]
        refusal = self.search(peer, SourceHost(SAVED))
        self.assertRefused(refusal, "auth_rejected")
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
                self.assertRefused(self.search_shipped(peer, SourceHost()), "redirect_refused")
                self.assertEqual([call.args[0] for call in peer.call_args_list], [client.MCP_URL])


if __name__ == "__main__":
    unittest.main()
