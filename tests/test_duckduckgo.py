"""Input validation and the search results shared by the DuckDuckGo tool and HTTP route."""
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import httpx
from starlette.applications import Starlette
from starlette.routing import Route


PATH = Path(__file__).resolve().parents[1] / "skills/duckduckgo/plugin.py"
spec = importlib.util.spec_from_file_location("duckduckgo_under_test", PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


class API:
    def __init__(self):
        self.routes = {}

    def register_route(self, name, handler, **kwargs):
        self.routes[name] = (handler, kwargs["methods"])

    def register_tool(self, name, handler, **_kwargs):
        self.tool = handler

    def register_ui_tab(self, *_args, **_kwargs):
        pass

    def log(self, *_args):
        pass


class DuckDuckGoRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = API()
        plugin.register(self.api)
        handler, methods = self.api.routes["search"]
        app = Starlette(routes=[Route("/search", handler, methods=methods)])
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)
        self.searched = []

        def search(query, max_results):
            self.searched.append((query, max_results))
            return {"results": [{"title": "Fixture", "url": "https://example.invalid/", "snippet": "fixture"}]}

        mock = patch.object(plugin, "_search", side_effect=search)
        mock.start()
        self.addCleanup(mock.stop)

    async def test_non_object_json_is_400_before_search(self):
        for value in (None, [], ["query"], "text", 3, True):
            with self.subTest(value=value):
                response = await self.client.post("/search", content=json.dumps(value),
                                                  headers={"Content-Type": "application/json"})
                self.assertEqual(response.status_code, 400)
                self.assertIs(response.json()["ok"], False)
                self.assertIn("JSON object", response.json()["error"])
        self.assertEqual(self.searched, [])

    async def test_invalid_json_keeps_existing_400(self):
        response = await self.client.post("/search", content="{broken")
        self.assertEqual(response.status_code, 400)
        self.assertIs(response.json()["ok"], False)
        self.assertEqual(response.json()["error"], "invalid JSON body")
        self.assertEqual(self.searched, [])

    async def test_non_integer_max_results_is_400_before_search(self):
        for literal in ("1e400", "-1e400", "Infinity", "-Infinity", "NaN", "true", "false", "3.9", "[]", "{}", '"oops"'):
            with self.subTest(literal=literal):
                response = await self.client.post("/search", content='{"query": "x", "max_results": %s}' % literal,
                                                  headers={"Content-Type": "application/json"})
                self.assertEqual(response.status_code, 400)
                self.assertIs(response.json()["ok"], False)
                self.assertEqual(response.json()["error"], "max_results must be an integer")
        self.assertEqual(self.searched, [])

    async def test_missing_blank_non_string_or_long_query_is_400_before_search(self):
        for body, error in [({}, "required"), ({"query": "   "}, "required"), ({"query": None}, "string"),
                            ({"query": 42}, "string"), ({"query": ["x"]}, "string"), ({"query": "x" * 401}, "too long")]:
            with self.subTest(body=body):
                response = await self.client.post("/search", json=body)
                self.assertEqual(response.status_code, 400)
                self.assertIs(response.json()["ok"], False)
                self.assertIn(error, response.json()["error"])
        self.assertEqual(self.searched, [])

    async def test_object_body_reaches_search(self):
        response = await self.client.post("/search", json={"query": " ouroboros ", "max_results": "3"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["title"], "Fixture")
        response = await self.client.post("/search", json={"query": "x" * 400})
        self.assertEqual(response.status_code, 200)
        for fields in ({"max_results": 4}, {"max_results": 7.0}, {"max_results": " 12 "}, {"max_results": ""},
                       {"max_results": None}):
            with self.subTest(fields=fields):
                response = await self.client.post("/search", json={"query": "q", **fields})
                self.assertEqual(response.status_code, 200)
        self.assertEqual(self.searched, [("ouroboros", 3), ("x" * 400, 5), ("q", 4), ("q", 7), ("q", 12), ("q", 5),
                                         ("q", 5)])


class DuckDuckGoToolTests(unittest.TestCase):
    def test_bad_query_and_missing_dependency_report_failure(self):
        with patch.dict(sys.modules, {"ddgs": None}):
            for query, cause in [(" ", "empty"), (17, "string"), ("x" * 401, "too long"), ("x", "not installed")]:
                with self.subTest(query=query):
                    payload = json.loads(plugin._tool_search(query=query))
                    self.assertIs(payload["ok"], False)
                    self.assertIn(cause, payload["error"])

    def test_tool_path_reads_a_non_finite_max_results_as_the_default(self):
        seen = []

        class FakeDDGS:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def text(self, query, max_results):
                seen.append((query, max_results))
                return [{"title": "Fixture", "href": "https://example.invalid/", "body": "fixture"}]

        with patch.dict(sys.modules, {"ddgs": types.SimpleNamespace(DDGS=FakeDDGS)}):
            for value, expected in ((float("inf"), 5), (float("-inf"), 5), (3, 3), (99, 20)):
                with self.subTest(value=value):
                    payload = json.loads(plugin._tool_search(query="x", max_results=value))
                    self.assertEqual(payload["count"], 1)
                    self.assertEqual(seen[-1], ("x", expected))

    def test_results_are_read_while_the_session_is_open(self):
        """An older ddgs returned a generator that dies with its session; the list must be built inside the block."""

        class FakeDDGS:
            closed = False

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                type(self).closed = True
                return False

            def text(self, query, max_results):
                def rows():
                    for n in range(2):
                        if FakeDDGS.closed:
                            raise RuntimeError("session closed before the results were read")
                        yield {"title": "T%d" % n, "href": "https://example.invalid/%d" % n, "body": "b%d" % n}

                return rows()

        with patch.dict(sys.modules, {"ddgs": types.SimpleNamespace(DDGS=FakeDDGS)}):
            payload = json.loads(plugin._tool_search(query="x"))
        self.assertNotIn("error", payload)
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["results"][1]["url"], "https://example.invalid/1")


class DuckDuckGoResultTests(unittest.IsolatedAsyncioTestCase):
    async def search(self, rows, status):
        api = API()
        plugin.register(api)
        handler, methods = api.routes["search"]
        app = Starlette(routes=[Route("/search", handler, methods=methods)])
        ddgs = MagicMock()
        search = ddgs.return_value.__enter__.return_value.text
        if isinstance(rows, Exception):
            search.side_effect = rows
        else:
            search.return_value = rows
        with patch.dict(sys.modules, {"ddgs": types.SimpleNamespace(DDGS=ddgs)}):
            tool = json.loads(api.tool(query="x"))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
                response = await client.post("/search", json={"query": "x"})
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json(), tool)
        self.assertEqual(search.call_count, 2)
        return tool

    async def test_a_short_complete_response_keeps_the_original_shape(self):
        payload = await self.search([{"href": "https://example.org:8443/"}], 200)
        self.assertEqual(payload, {"query": "x", "count": 1,
                                   "results": [{"url": "https://example.org:8443/", "title": "", "snippet": ""}]})

    async def test_mixed_results_keep_full_web_links_and_report_omissions(self):
        rows = [
            {"title": "One", "href": "https://example.org/a?x=1&y=2#part", "body": "first"},
            {"title": "Relative", "href": "/go/v1/opaque"},
            {"href": "//example.org/no-scheme"},
            {"href": "https:///no-host"},
            {"title": "Two", "href": " HTTP://example.net/путь ", "body": "second"},
        ]
        payload = await self.search(rows, 200)
        self.assertEqual(payload["query"], "x")
        self.assertEqual(payload["results"], [
            {"title": "One", "url": "https://example.org/a?x=1&y=2#part", "snippet": "first"},
            {"title": "Two", "url": "http://example.net/путь", "snippet": "second"},
        ])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["omitted_count"], 3)
        self.assertIs(payload["complete"], False)
        self.assertIn("omitted", payload["warning"])
        self.assertNotIn("error", payload)

    async def test_decoded_unicode_links_keep_their_original_paths_and_queries(self):
        # ddgs unquotes URLs before returning them, including joiners and non-ASCII spaces.
        links = ["https://fa.wikipedia.org/wiki/ویکی\u200cپدیا", "https://example.jp/?q=東京\u3000天気"]
        payload = await self.search([{"href": link} for link in links], 200)
        self.assertEqual([item["url"] for item in payload["results"]], links)
        self.assertNotIn("omitted_count", payload)

    async def test_no_links_is_an_explicit_error(self):
        for rows in (None, [], [{"href": "/go/v1/opaque"}],
                     [None, {}, {"href": None}, {"href": "ftp://example.org/file"}, {"href": "https://["},
                      {"href": "https://bad host/"}, {"href": "https://bad\u3000host/"}, {"href": "http://example.org:abc/"}]):
            with self.subTest(rows=rows):
                payload = await self.search(rows, 502)
                message = "No results had an absolute HTTP or HTTPS URL." if rows else "No search results."
                self.assertIs(payload["ok"], False)
                self.assertEqual(payload, {"query": "x", "results": [], "count": 0, "ok": False, "error": message})

    async def test_provider_failure_keeps_its_cause(self):
        payload = await self.search(RuntimeError("rate limit"), 502)
        self.assertIs(payload["ok"], False)
        self.assertIn("RuntimeError: rate limit", payload["error"])
        self.assertNotIn("results", payload)


if __name__ == "__main__":
    unittest.main()
