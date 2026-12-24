from __future__ import annotations

import email.message
import http.client
import importlib.util
import io
import json
from pathlib import Path
import socket
import ssl
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.response
from unittest.mock import patch

try:
    import yaml
except ImportError:  # the Hub's checks install it; the other tests need only the standard library
    yaml = None


MODULE_PATH = Path(__file__).with_name("plugin.py")
SPEC = importlib.util.spec_from_file_location("gigasearch_plugin", MODULE_PATH)
plugin = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(plugin)

URL, KEY = plugin._SETTINGS
ADDRESS = "https://search.example.test/v1/search"
SAVED = {URL: ADDRESS, KEY: "synthetic-key"}
HIT = {"title": "Погода", "url": "https://example.test/kazan", "snippet": "Снег"}


class _Response:
    """A reply of the service: JSON, raw bytes, or the failure that interrupts its body."""

    def __init__(self, payload):
        self.payload = payload if isinstance(payload, (bytes, Exception)) else json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit: int):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class _Host:
    """The two PluginAPI reads web_search makes and the requests it sends, in the order they happen."""

    def __init__(self, status="ok", values=SAVED, missing=(), stop="continue"):
        self.settings = {"status": status, "values": dict(values), "missing": list(missing)}
        self.stop = {"status": stop, "reason": "synthetic", "note": "Stop state of this test"}
        self.events = []
        self.requests = []

    def get_settings_state(self, keys):
        self.events.append(("settings", keys))
        return self.settings

    def get_stop_state(self):
        self.events.append("stop")
        if isinstance(self.stop, Exception):
            raise self.stop
        return self.stop

    def search(self, reply, query="погода в Казани завтра"):
        """One web_search; ``reply`` is what the service answers or the failure of the connection."""

        def open_direct(request, timeout):
            self.events.append("request")
            self.requests.append(request)
            if isinstance(reply, Exception):
                raise reply
            return reply if isinstance(reply, (_Response, http.client.HTTPResponse)) else _Response(reply)

        def prepared(make):
            def record(*args, **kwargs):
                self.events.append("prepared")
                return make(*args, **kwargs)
            return record

        opener = SimpleNamespace(open=open_direct)
        with patch.object(plugin.urllib.request, "Request", prepared(plugin.urllib.request.Request)), \
                patch.object(plugin.urllib.request, "build_opener", prepared(lambda *_handlers: opener)):
            return plugin.web_search(self, query)


class GigaSearchTests(unittest.TestCase):
    def test_normalises_results_dates_and_model_summary(self):
        payload = {
            "answer": "Пересказ ответа",
            "data": {
                "items": [
                    {
                        "name": "Источник",
                        "link": "https://example.test/article",
                        "content": "Фрагмент",
                        "published_date": "2026-09-30",
                    }
                ]
            },
        }
        result = plugin._normalise_response("запрос", payload)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["summary_kind"], "model_generated")
        self.assertEqual(result["results"][0]["published_at"], "2026-09-30")
        self.assertEqual(result["sources"][0]["url"], "https://example.test/article")

    def test_empty_results_are_not_an_error(self):
        result = plugin._normalise_response("ничего", {"results": []})
        self.assertEqual(result, {"ok": True, "status": "empty", "query": "ничего", "results": [], "count": 0})

    def test_recognised_empty_shapes_remain_successful(self):
        for payload in ([], {"data": {"items": []}}):
            with self.subTest(payload=payload):
                result = plugin._normalise_response("query", payload)
                self.assertTrue(result["ok"])
                self.assertEqual(result["status"], "empty")

    def test_empty_alias_does_not_hide_other_supported_results(self):
        result = plugin._normalise_response("query", {
            "results": [], "data": {"items": [{"url": "https://example.test/hit"}]},
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"][0]["url"], "https://example.test/hit")

    def test_unknown_and_malformed_responses_are_errors_not_empty(self):
        for payload in ({}, {"detail": "invalid request"}, {"results": "invalid"},
                        {"data": {"error": "unavailable"}},
                        {"results": [{"title": "Missing URL"}]},
                        {"results": [{"url": "https://example.test"}, None]}):
            with self.subTest(payload=payload):
                result = plugin._normalise_response("query", payload)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["status"], "error")

    def test_service_error_is_not_reported_as_empty(self):
        result = plugin._normalise_response("запрос", {"status": "error", "message": "quota exceeded"})
        self.assertEqual(result["status"], "error")
        self.assertIs(result["ok"], False)
        self.assertIn("quota exceeded", result["error"])

    def test_citations_are_preserved_for_model_summary(self):
        result = plugin._normalise_response(
            "запрос",
            {
                "summary": "Пересказ",
                "citations": [{"title": "Источник", "url": "https://example.test/source"}],
            },
        )
        self.assertEqual(result["summary_kind"], "model_generated")
        self.assertEqual(result["sources"][0]["url"], "https://example.test/source")

    def test_explicit_citations_survive_separate_or_empty_results(self):
        for results in ([], [{"url": "https://example.test/hit"}]):
            with self.subTest(results=results):
                result = plugin._normalise_response("query", {
                    "summary": "Summary", "results": results,
                    "citations": [{"title": "Citation", "url": "https://example.test/cited"}],
                })
                self.assertTrue(result["ok"])
                self.assertEqual(result["count"], len(results))
                self.assertEqual(result["sources"], [
                    {"title": "Citation", "url": "https://example.test/cited"}])

    def test_preserves_both_reference_fields_and_nested_references(self):
        result = plugin._normalise_response("query", {
            "answer": "Summary", "results": [],
            "sources": [{"url": "https://example.test/source"}],
            "data": {"citations": [{"url": "https://example.test/citation"}]},
        })
        self.assertEqual([item["url"] for item in result["sources"]],
                         ["https://example.test/source", "https://example.test/citation"])

    def test_references_without_a_summary_are_not_reported_empty(self):
        result = plugin._normalise_response("query", {
            "results": [], "citations": [{"url": "https://example.test/source"}],
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sources"][0]["url"], "https://example.test/source")

    def test_explicit_empty_citations_are_not_replaced_with_search_hits(self):
        result = plugin._normalise_response("query", {
            "answer": "Summary", "results": [{"url": "https://example.test/hit"}],
            "citations": [],
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["sources"], [])

    def test_reference_only_response_keeps_record_details(self):
        result = plugin._normalise_response("query", {
            "sources": {"items": [{"url": "https://example.test/source", "snippet": "Evidence"}]},
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"][0]["snippet"], "Evidence")
        self.assertEqual(result["sources"][0]["url"], "https://example.test/source")

    def test_answer_without_results_remains_a_summary(self):
        result = plugin._normalise_response("query", {"answer": "Summary"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary_kind"], "model_generated")
        self.assertEqual(result["sources"], [])

    def test_invalid_explicit_references_are_reported(self):
        for references in ("invalid", [{"title": "Missing URL"}]):
            with self.subTest(references=references):
                result = plugin._normalise_response("query", {
                    "answer": "Summary", "results": [], "citations": references,
                })
                self.assertIs(result["ok"], False)

    @patch.object(plugin.urllib.request, "urlopen")
    def test_posts_configured_shape_and_bearer_key(self, urlopen):
        urlopen.return_value = _Response(
            {"results": [{"title": "T", "url": "https://example.test", "snippet": "S"}]}
        )
        result = plugin._search("test", 3, "https://search.example.test/v1/search", "secret")
        self.assertEqual(result["status"], "ok")
        request = urlopen.call_args.args[0]
        self.assertEqual(json.loads(request.data), {"query": "test", "limit": 3})
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")

    @patch.object(plugin.urllib.request, "urlopen")
    def test_http_failure_has_the_host_error_flag(self, urlopen):
        urlopen.side_effect = urllib.error.HTTPError(
            "https://example.test/search", 401, "Unauthorized", {}, None)
        result = plugin._search("query", 5, "https://example.test/search", "test-key")
        self.assertIs(result["ok"], False)
        self.assertEqual(result["status"], "error")
        self.assertIn("401", result["error"])

    def test_tool_failures_keep_their_envelope(self):
        cases = [
            (urllib.error.HTTPError(ADDRESS, 503, "Synthetic outage", {}, None),
             "GigaSearch HTTP 503: Synthetic outage"),
            (urllib.error.URLError("Synthetic offline"), "GigaSearch network error: Synthetic offline"),
            (TimeoutError(), "GigaSearch timed out after 30s"),
            (ConnectionResetError("Synthetic reset"),
             "GigaSearch request failed: ConnectionResetError: Synthetic reset"),
        ]
        for failure, message in cases:
            with self.subTest(message=message), \
                    patch.object(plugin.urllib.request, "urlopen", side_effect=failure):
                self.assertEqual(plugin._search("query", 5, ADDRESS, "synthetic-key"),
                                 {"ok": False, "status": "error", "error": message})

    def test_tool_reports_a_reply_shorter_than_declared(self):
        reply = _Response({"results": [HIT]})
        reply.length = 5  # what http.client leaves of the declared size after the last read
        with patch.object(plugin.urllib.request, "urlopen", return_value=reply):
            result = plugin._search("query", 5, ADDRESS, "synthetic-key")
        self.assertEqual((result["ok"], result["status"]), (False, "error"))
        self.assertIn("5 more expected", result["error"])

    def test_registers_existing_tool_and_internal_provider_without_claiming_priority(self):
        class API:
            def __init__(self):
                self.tools = {}

            def register_tool(self, name, **tool):
                self.tools[name] = tool

            def log(self, *_args):
                pass

            def get_settings(self, keys):
                self.requested_settings = keys
                return {"GIGASEARCH_API_URL": "https://example.test/search",
                        "GIGASEARCH_API_KEY": "test-key"}

            def get_runtime_info(self):
                return {"plugin_api_version": "2.9"}

        api = API()
        plugin.register(api)
        self.assertEqual(set(api.tools), {"gigasearch_search", "web_search_provider"})
        public = api.tools["gigasearch_search"]
        self.assertTrue(public["description"].startswith("Поиск в вебе через сервис GigaSearch."))
        for text in (public["description"], MODULE_PATH.with_name("SKILL.md").read_text(encoding="utf-8")):
            self.assertNotIn("Основной веб-поиск", text)
            self.assertNotIn("knowledge_write", text)
        with patch.object(plugin, "_search", return_value={"ok": True, "status": "empty"}) as search:
            result = json.loads(public["handler"](query="query", limit=3))
            self.assertTrue(result["ok"])
            search.assert_called_once_with("query", 3, "https://example.test/search", "test-key")
            self.assertEqual(api.requested_settings, list(plugin._SETTINGS))

        provider = api.tools["web_search_provider"]
        self.assertEqual(set(provider["schema"]["properties"]), {"query"})
        self.assertEqual(provider["schema"]["required"], ["query"])
        expected = {"status": "ok", "results": [HIT]}
        with patch.object(plugin, "web_search", return_value=expected) as adapter:
            self.assertEqual(json.loads(provider["handler"](query="  Снег\n")), expected)
            with self.assertRaises(TypeError):
                provider["handler"](query="Снег", limit=3)
            adapter.assert_called_once_with(api, "  Снег\n")

    def test_internal_provider_needs_negotiated_plugin_api_2_9(self):
        class Host:
            def __init__(self):
                self.tools = {}

            def register_tool(self, name, **tool):
                self.tools[name] = tool

            def log(self, *_args):
                pass

        def failing():
            raise RuntimeError("Synthetic runtime failure")

        standalone = {"gigasearch_search"}
        # None: the host API has no get_runtime_info at all.
        cases = [("no call", None, False), ("failing call", failing, False), ("no version", lambda: {}, False)]
        cases += [(version, lambda version=version: {"plugin_api_version": version}, version in ("2.9", "2.10"))
                  for version in ("", "2", "2.x", "2.0", "2.8", "3.0", "2.9", "2.10")]
        for label, runtime_info, offered in cases:
            with self.subTest(label):
                host = Host()
                if runtime_info is not None:
                    host.get_runtime_info = runtime_info
                plugin.register(host)
                self.assertEqual(set(host.tools), standalone | {"web_search_provider"} if offered else standalone)

    @unittest.skipIf(yaml is None, "PyYAML reads the manifest")
    def test_manifest_declares_the_source_outside_contributes(self):
        manifest = yaml.safe_load(MODULE_PATH.with_name("SKILL.md").read_text(encoding="utf-8").split("---", 2)[1])
        self.assertEqual(manifest["web_search_provider"], {
            "title": "GigaSearch", "version": 1, "tool": "web_search_provider",
            "endpoint": {"setting": URL}, "required_settings": [KEY],
        })
        self.assertEqual(manifest["tools"], [{"name": "web_search_provider", "effect": "read"}])
        self.assertNotIn("contributes", manifest)
        self.assertEqual(manifest["env_from_settings"], [URL, KEY])
        self.assertLessEqual({"net", "tool", "read_settings"}, set(manifest["permissions"]))
        self.assertEqual(manifest["plugin_api"], "2.0")  # an older app still loads the standalone tool
        request = plugin._request("query", 5, ADDRESS, "synthetic-key")
        self.assertEqual(request.get_header("User-agent"), f"Ouroboros-GigaSearch/{manifest['version']}")

    def test_standalone_tool_keeps_its_own_reading(self):
        """What only web_search reads more strictly stays as it was in gigasearch_search."""
        nested = plugin._normalise_response("query", {"data": {"answer": "Summary", "items": []}})
        self.assertEqual((nested["ok"], nested["status"]), (True, "empty"))
        mixed = plugin._normalise_response("query", {"results": "invalid", "items": [HIT]})
        self.assertEqual((mixed["status"], mixed["results"]), ("ok", [HIT]))
        self.assertEqual(plugin._normalise_response("query", {"answer": 42})["summary"], "42")

    def test_configuration_errors_are_explicit(self):
        with patch.object(plugin.urllib.request, "urlopen", return_value=_Response({"results": []})):
            self.assertEqual(plugin._search("q", 5, "http://example.test", "key")["status"], "empty")
        self.assertEqual(plugin._search("q", 5, "ftp://example.test", "key")["status"], "error")
        self.assertEqual(plugin._search("q", 5, "https://example.test", "")["status"], "error")
        self.assertNotIn("synthetic", plugin._search("q", 5, "https://example.test", "synthetic\nkey")["error"])


class SearchSourceTests(unittest.TestCase):
    """web_search: the same search in the format Ouroboros's search sources share."""

    def test_returns_the_shared_object_and_asks_stop_last(self):
        host = _Host()
        query = "  погода в Казани завтра\n"
        result = host.search({"results": [{**HIT, "published_at": "2026-12-22"}]}, query)
        self.assertEqual(result, {"status": "ok", "results": [HIT]})
        # The request and its opener are ready before Stop is asked; only the opening follows it.
        self.assertEqual(host.events, [("settings", [URL, KEY]), "prepared", "prepared", "stop", "request"])
        request = host.requests[0]
        self.assertEqual(request.full_url, ADDRESS)
        self.assertEqual(json.loads(request.data), {"query": query, "limit": 5})
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-key")

    def test_keeps_what_can_be_used(self):
        cited = {"title": "Источник", "url": "https://example.test/cited"}
        summary = {"summary": "Ожидается снег", "summary_kind": "model_generated"}
        cases = [
            ({"results": []}, {"status": "empty", "results": []}),
            ({"results": [HIT, {"title": "No address"}]}, {"status": "partial", "results": [HIT]}),
            ({"results": [HIT, {"url": "ftp://example.test/file"}]}, {"status": "partial", "results": [HIT]}),
            ({"answer": "Ожидается снег"}, {"status": "ok", "results": [], **summary}),
            # The service named no sources of its own, so none are derived from the hits.
            ({"answer": "Ожидается снег", "results": [HIT]}, {"status": "ok", "results": [HIT], **summary}),
            ({"answer": "Ожидается снег", "results": [HIT], "citations": [cited]},
             {"status": "ok", "results": [HIT], "sources": [cited], **summary}),
            ({"answer": "Ожидается снег", "results": [HIT], "citations": [cited, {"title": "No address"}]},
             {"status": "partial", "results": [HIT], "sources": [cited], **summary}),
            # The service's inner object is read like the outer one.
            ({"data": {"answer": "Ожидается снег", "items": []}}, {"status": "ok", "results": [], **summary}),
            ({"data": {"summary": "Ожидается снег", "items": [HIT], "citations": [cited]}},
             {"status": "ok", "results": [HIT], "sources": [cited], **summary}),
            ({"answer": "Ожидается снег", "data": {"summary": "Второй пересказ"}},
             {"status": "ok", "results": [], **summary}),
            # Usable parts of a reply that is damaged or failed inside.
            ({"data": {"error": "Synthetic shard", "items": [HIT]}}, {"status": "partial", "results": [HIT]}),
            ({"answer": "Ожидается снег", "results": "invalid"}, {"status": "partial", "results": [], **summary}),
            ({"answer": "Ожидается снег", "citations": "invalid"}, {"status": "partial", "results": [], **summary}),
            ({"results": "invalid", "items": [HIT]}, {"status": "partial", "results": [HIT]}),
            ({"results": [None], "items": [{"url": "https://example.org/"}]},
             {"status": "partial", "results": [{"title": "", "url": "https://example.org/", "snippet": ""}]}),
            ({"results": [HIT], "items": "invalid"}, {"status": "partial", "results": [HIT]}),
            ({"results": [HIT], "items": [{**HIT, "url": "https://example.test/alternate"}]},
             {"status": "partial", "results": [HIT, {**HIT, "url": "https://example.test/alternate"}]}),
            ({"results": [HIT], "items": [HIT]}, {"status": "ok", "results": [HIT]}),
            ({"results": [HIT], "status": True}, {"status": "partial", "results": [HIT]}),
            ({"answer": "Ожидается снег", "data": {"summary": 42}},
             {"status": "partial", "results": [], **summary}),
            ({"answer": {"text": "Ожидается снег"}, "results": [HIT]}, {"status": "partial", "results": [HIT]}),
            ({"answer": ["draft"], "summary": "Ожидается снег"}, {"status": "partial", "results": [], **summary}),
            ({"results": [{**HIT, "title": {"ru": "Погода"}}]},
             {"status": "partial", "results": [{**HIT, "title": ""}]}),
        ]
        cases += [(reply, {"status": "empty", "results": []}) for reply in (
            [], {"data": {"items": []}}, {"results": [], "data": {"total": 0}}, {"results": [], "answer": None},
            {"results": [], "answer": "", "error": None, "errors": []})]
        for reply, expected in cases:
            with self.subTest(reply=reply):
                self.assertEqual(_Host().search(reply), expected)

    def test_mixed_lists_keep_priority_row_order_and_duplicates_but_not_mirrors(self):
        second = {**HIT, "url": "https://example.test/second"}
        third = {**HIT, "url": "https://example.test/third"}
        first_list = [HIT, None, HIT]
        second_list = [second, HIT]
        reply = {"data": {"documents": [third]}, "documents": second_list,
                 "items": {"items": second_list}, "results": first_list}
        self.assertEqual(_Host().search(reply), {
            "status": "partial", "results": [HIT, HIT, second, HIT, third]})
        self.assertEqual(_Host().search({"citations": reply}), {
            "status": "partial", "results": [HIT, HIT, second, HIT, third],
            "sources": [{"title": item["title"], "url": item["url"]}
                        for item in (HIT, HIT, second, HIT, third)],
        })

    def test_invalid_links_do_not_use_up_the_limit_before_a_later_alias(self):
        reply = {"results": [{"url": "/relative"}] * plugin._MAX_LIMIT, "items": [HIT]}
        self.assertEqual(_Host().search(reply), {"status": "partial", "results": [HIT]})

    def test_a_reply_without_anything_usable_is_not_empty(self):
        unreadable = [
            {"results": [{"title": "No address"}]}, {"results": [{"url": "/relative"}]},
            {"results": [{"url": "https://example.test:port/"}]}, {"detail": "unknown shape"}, "text", b"{",
            b" " * (plugin._MAX_RESPONSE_BYTES + 1),
            {"results": "invalid", "items": []}, {"results": {"total": 0}, "items": []}, {"results": [], "data": "text"},
            {"answer": 42}, {"results": [], "answer": {"text": "Synthetic"}}, {"results": [None]},
            {"results": [{"url": [HIT["url"]]}]}, {"results": [], "citations": "invalid"},
            {"results": [], "status": {}}, {"results": [], "errors": 0},
        ]
        refused = [{"status": "error", "message": "Synthetic quota"}, {"error": "Synthetic quota"},
                   {"error": False, "errors": ["Synthetic quota"]},
                   {"data": {"error": "Synthetic quota", "items": []}},
                   {"results": {"status": "failed", "items": []}},
                   {"results": [], "data": {"status": "failed", "summary": "Synthetic quota"}}]
        for status, replies in (("unparsed", unreadable), ("error", refused)):
            for reply in replies:
                with self.subTest(status=status, reply=repr(reply)[:60]):
                    result = _Host().search(reply)
                    self.assertEqual({**result, "error": ""}, {
                        "status": status, "results": [], "error": "", "reason_code": "provider_response_failed"})
                    self.assertTrue(result["error"])

    def test_source_bounds_escaped_output_and_keeps_complete_links(self):
        payload = {"summary": '"' * 10_000, "results": [
            {**HIT, "url": f"https://example.test/{index}", "snippet": '\\' * 3000}
            for index in range(10)
        ]}
        result = _Host().search(payload)
        self.assertEqual(result["status"], "partial")
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False)), plugin._SOURCE_RESPONSE_CHARS)
        self.assertTrue(result["results"])
        self.assertTrue(all(row["url"] in {hit["url"] for hit in payload["results"]} for row in result["results"]))
        summary_only = _Host().search({"summary": "\x00" * 10_000})
        self.assertEqual(summary_only["status"], "partial")
        self.assertLessEqual(len(json.dumps(summary_only, ensure_ascii=False)), plugin._SOURCE_RESPONSE_CHARS)

    def test_source_errors_do_not_echo_remote_diagnostics(self):
        for reply in ({"error": "synthetic-provider-detail" * 1000},
                      {"data": {"error": "synthetic-provider-detail", "items": []}},
                      {"results": "synthetic-provider-detail"},
                      urllib.error.HTTPError(ADDRESS, 403, "synthetic-provider-detail", {}, None)):
            with self.subTest(kind=type(reply).__name__):
                self.assertNotIn("synthetic-provider-detail", _Host().search(reply)["error"])

    def test_settings_that_cannot_be_used_send_nothing(self):
        cases = [
            (_Host(status="unknown", values={}), "settings_unknown"),
            (_Host(status="access_closed", values={}), "access_closed"),
            (_Host(values={}, missing=[URL, KEY]), "not_configured"),
            (_Host(values={URL: ADDRESS}, missing=[KEY]), "not_configured"),
            # In neither list: saved, but the owner has not granted it to the skill.
            (_Host(values={URL: ADDRESS}), "missing_grants"),
            (_Host(values={KEY: "synthetic-key"}), "missing_grants"),
            (_Host(values={**SAVED, URL: "ftp://example.test"}), "not_configured"),
            (_Host(values={**SAVED, URL: "https://example.test/v1 search"}), "not_configured"),
            (_Host(values={**SAVED, URL: "https://user:synthetic@example.test"}), "not_configured"),
            (_Host(values={**SAVED, URL: [ADDRESS]}), "not_configured"),
            (_Host(values={**SAVED, KEY: 123456}), "not_configured"),
            (_Host(values={**SAVED, KEY: {"value": "synthetic-value"}}), "not_configured"),
            (_Host(values={**SAVED, KEY: "synthetic\nkey"}), "auth_rejected"),
        ]
        for host, reason_code in cases:
            with self.subTest(settings=host.settings):
                result = host.search({"results": [HIT]})
                self.assertEqual((result["status"], result["results"], result["reason_code"]),
                                 ("error", [], reason_code))
                self.assertNotIn("synthetic", result["error"])
                self.assertNotIn("123456", result["error"])
                self.assertEqual(host.events, [("settings", [URL, KEY])])

    def test_a_refused_settings_read_ends_the_search_before_any_request(self):
        """The host raises when the settings differ from the ones it approved; nothing here may absorb that."""
        host = _Host()
        with patch.object(host, "get_settings_state", side_effect=ValueError("Synthetic change")), \
                self.assertRaises(ValueError):
            host.search({"results": [HIT]})
        self.assertEqual(host.events, [])

    def test_only_continue_lets_the_request_leave(self):
        for stop in ("stop", "unbound"):
            with self.subTest(stop=stop):
                host = _Host(stop=stop)
                result = host.search({"results": [HIT]})
                self.assertEqual((result["status"], result["reason_code"]), ("error", "stopped"))
                self.assertIn("Stop state of this test", result["error"])
                self.assertEqual(host.requests, [])

    def test_a_missing_or_failed_stop_answer_never_becomes_a_provider_attempt(self):
        for stop, message in (
            ({"status": "stop", "reason": "paused"}, "paused"),
            ({"status": "stop"}, "stop"),
            (None, "could not check Stop"),
            ({"status": None}, "could not check Stop"),
            ({}, "could not check Stop"),
            (OSError("Opaque host failure"), "could not check Stop"),
        ):
            with self.subTest(stop=repr(stop)):
                host = _Host()
                host.stop = stop
                result = host.search({"results": [HIT]})
                self.assertEqual((result["status"], result["results"], result["reason_code"]), ("error", [], "stopped"))
                self.assertIn(message, result["error"])
                self.assertNotIn("Opaque host failure", result["error"])
                self.assertEqual(host.events, [("settings", [URL, KEY]), "prepared", "prepared", "stop"])
                self.assertEqual(host.requests, [])

    def test_failures_say_whether_the_query_may_have_arrived(self):
        cases = [(urllib.error.HTTPError(ADDRESS, code, "Synthetic refusal", {}, None), reason_code)
                 for code, reason_code in ((401, "auth_rejected"), (403, "auth_rejected"), (429, "rate_limited"),
                                           (307, "redirect_refused"), (500, "provider_response_failed"))]
        cases += [(urllib.error.URLError(reason), "provider_unreachable")
                  for reason in (socket.gaierror(8, "Synthetic name failure"),
                                 ConnectionRefusedError(61, "Synthetic refusal"),
                                 ssl.SSLCertVerificationError(1, "Synthetic certificate failure"))]
        cases += [(failure, "provider_outcome_unknown")
                  for failure in (urllib.error.URLError(TimeoutError("Synthetic timeout")), TimeoutError(),
                                  http.client.RemoteDisconnected("Synthetic disconnect"),
                                  _Response(http.client.IncompleteRead(b"")))]
        for reply, reason_code in cases:
            with self.subTest(reply=repr(reply), reason_code=reason_code):
                host = _Host()
                result = host.search(reply)
                self.assertEqual((result["status"], result["results"], result["reason_code"]),
                                 ("error", [], reason_code))
                self.assertEqual("may have reached" in result["error"], reason_code == "provider_outcome_unknown")
                self.assertEqual(len(host.requests), 1)

    def test_a_reply_cut_short_is_unknown_and_other_framings_still_read(self):
        body = json.dumps({"results": [HIT]}).encode()
        chunks = b"%x\r\n%b\r\n" % (len(body), body)
        sized, chunked = b"Content-Length: %d\r\n", b"Transfer-Encoding: chunked\r\n"
        unknown = ("error", "provider_outcome_unknown")
        cases = [
            ("declared size", sized % len(body), body, ("ok", None)),
            ("no declared size", b"", body, ("ok", None)),
            ("chunked", chunked, chunks + b"0\r\n\r\n", ("ok", None)),
            ("declared size, cut", sized % len(body), body[:-5], unknown),
            ("declared size, readable JSON", sized % (len(body) + 5), body, unknown),
            ("declared size, nothing came", sized % len(body), b"", unknown),
            ("chunked, no end", chunked, chunks, unknown),
        ]
        for label, header, sent, expected in cases:
            with self.subTest(label):
                wire = io.BytesIO(b"HTTP/1.1 200 OK\r\nConnection: close\r\n" + header + b"\r\n" + sent)
                reply = http.client.HTTPResponse(SimpleNamespace(makefile=lambda _mode, wire=wire: wire), method="POST")
                reply.begin()
                host = _Host()
                result = host.search(reply)
                self.assertEqual((result["status"], result.get("reason_code")), expected)
                self.assertEqual(result["results"], [HIT] if expected[0] == "ok" else [])
                self.assertEqual(len(host.requests), 1)

    def test_query_is_checked_before_the_host_is_asked(self):
        for query in ("", " \n", None, 7, "я" * 2001):
            with self.subTest(query=str(query)[:10]):
                host = _Host()
                self.assertEqual(host.search({"results": []}, query)["reason_code"], "query_limit")
                self.assertEqual(host.events, [])
        host = _Host()
        self.assertEqual(host.search({"results": []}, "я" * 2000)["status"], "empty")
        self.assertEqual(json.loads(host.requests[0].data)["query"], "я" * 2000)

    def test_redirect_is_reported_and_not_followed(self):
        for location in ("https://elsewhere.test/search", "http://[broken"):
            asked = []

            def https_open(_handler, request):
                asked.append(request.full_url)
                headers = email.message.Message()
                headers["Location"] = location
                response = urllib.response.addinfourl(io.BytesIO(), headers, request.full_url, 302)
                response.msg = "Found"
                return response

            with self.subTest(location=location), \
                    patch.object(plugin.urllib.request.HTTPSHandler, "https_open", https_open), \
                    patch.object(plugin.urllib.request, "getproxies", dict):
                self.assertEqual(plugin.web_search(_Host(), "query")["reason_code"], "redirect_refused")
                self.assertEqual(asked, [ADDRESS])


if __name__ == "__main__":
    unittest.main()
