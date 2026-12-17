"""VkusVill's four installed tools against an in-process HTTP response."""

from io import BytesIO
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from skills.vkusvill import client, plugin


CALLS = (
    ("vkusvill_check", {}, "vkusvill_products_search", {"q": "молоко", "page": 1},
     "Sample search result"),
    ("vkusvill_search", {"query": "сыр", "page": 2, "sort": "price_desc"},
     "vkusvill_products_search", {"q": "сыр", "page": 2, "sort": "price_desc"}, "Search result"),
    ("vkusvill_product", {"product_id": "12345"}, "vkusvill_product_details", {"id": 12345},
     "Product details"),
    ("vkusvill_cart", {"items": [{"xml_id": "12345", "quantity": 40}, {"xml_id": "54321"}]},
     "vkusvill_cart_link_create", {"products": [{"id": 12345, "q": 40.0}, {"id": 54321, "q": 1.0}]},
     "https://vkusvill.ru/cart/synthetic"),
)


class VkusVillTests(unittest.TestCase):
    def setUp(self):
        for module, attr in ((plugin, "_api"), (plugin, "_client"), (client, "_next_id")):
            self.addCleanup(setattr, module, attr, getattr(module, attr))
        transport = patch.object(client.urllib.request, "urlopen")
        self.urlopen = transport.start()
        self.addCleanup(transport.stop)
        api = Mock()
        plugin.register(api)
        self.tools = {call.kwargs["name"]: call.kwargs for call in api.register_tool.call_args_list}

    def respond(self, envelope, *, sse=False):
        def open_request(request, *, timeout):
            request_id = json.loads(request.data)["id"]
            body = json.dumps({"jsonrpc": "2.0", "id": request_id, **envelope})
            raw = f"event: message\ndata: {body}\n\n" if sse else body
            response = BytesIO(raw.encode("utf-8"))
            response.headers = {"Content-Type": "text/event-stream" if sse else "application/json"}
            return response

        self.urlopen.reset_mock(side_effect=True)
        self.urlopen.side_effect = open_request

    def assert_tool_error(self, answer, expected):
        self.assertIsInstance(answer, str)
        decoded = json.loads(answer)
        self.assertIs(decoded["ok"], False)
        self.assertIsInstance(decoded["error"], str)
        self.assertIn(expected, decoded["error"])

    def test_registered_tools_send_public_mcp_requests(self):
        self.assertCountEqual(self.tools, [name for name, *_ in CALLS])
        line = self.tools["vkusvill_cart"]["schema"]["properties"]["items"]["items"]
        self.assertEqual(line["required"], ["xml_id"])
        self.assertEqual(line["properties"]["xml_id"]["type"], "string")
        quantity = line["properties"]["quantity"]
        self.assertEqual((quantity["type"], quantity["minimum"], quantity["maximum"]), ("number", 0.01, 40))
        for name, args, upstream, arguments, text in CALLS:
            with self.subTest(tool=name):
                self.respond({"result": {"isError": False, "content": [{"type": "text", "text": text}]}},
                             sse=name == "vkusvill_cart")
                answer = self.tools[name]["handler"](**args)
                expected = text
                if name == "vkusvill_check":
                    expected = f"✅ Подключение к MCP API ВкусВилл работает.\n{text}"
                self.assertEqual(answer, expected)
                self.urlopen.assert_called_once()
                request = self.urlopen.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.full_url, "https://mcp.vkusvill.ru/mcp")
                headers = {key.lower(): value for key, value in request.header_items()}
                self.assertEqual(headers["mcp-protocol-version"], "2025-11-25")
                self.assertEqual(headers["content-type"], "application/json")
                self.assertEqual(headers["accept"], "application/json, text/event-stream")
                self.assertNotIn("authorization", headers)
                self.assertNotIn("mcp-session-id", headers)
                payload = json.loads(request.data)
                self.assertIs(type(payload["id"]), int)
                self.assertEqual(payload, {
                    "jsonrpc": "2.0", "id": payload["id"], "method": "tools/call",
                    "params": {"name": upstream, "arguments": arguments},
                })

    def test_errors_reach_all_registered_tools(self):
        message = "Synthetic server refusal"
        provider_error = {"ok": False, "error": {"message": message}}
        envelopes = (
            ({"result": {"isError": True, "content": [{"type": "text", "text": message}]}}, True, message),
            ({"error": {"code": -32602, "message": message}}, False, message),
            ({"result": {"isError": False, "structuredContent": provider_error}}, False, message),
            ({"result": {"isError": False, "content": [{"type": "text", "text": json.dumps(provider_error)}]}},
             True, message),
            ({}, False, "MCP не вернул результат"),
        )
        for name, args, *_ in CALLS:
            for envelope, sse, expected in envelopes:
                with self.subTest(tool=name, reply=envelope):
                    self.respond(envelope, sse=sse)
                    answer = self.tools[name]["handler"](**args)
                    self.assert_tool_error(answer, expected)
                    self.urlopen.assert_called_once()

    def test_transport_errors_reach_all_registered_tools(self):
        for name, args, *_ in CALLS:
            errors = (
                (HTTPError(client.MCP_URL, 400, "Bad Request", None, BytesIO(b"Header mismatch")),
                 "HTTP 400: Header mismatch"),
                (TimeoutError("Timed out"), "Timed out"),
            )
            for error, expected in errors:
                with self.subTest(tool=name, error=expected):
                    self.urlopen.reset_mock()
                    self.urlopen.side_effect = error
                    answer = self.tools[name]["handler"](**args)
                    self.assert_tool_error(answer, expected)
                    self.urlopen.assert_called_once()

    def test_whole_quantities_from_older_callers(self):
        self.respond({"result": {"content": [{"type": "text", "text": "synthetic cart link"}]}})
        answer = self.tools["vkusvill_cart"]["handler"](items=[
            {"xml_id": "12345", "quantity": "2"}, {"xml_id": "54321", "quantity": 3.0},
        ])
        self.assertEqual(answer, "synthetic cart link")
        payload = json.loads(self.urlopen.call_args.args[0].data)
        self.assertEqual(payload["params"]["arguments"]["products"], [{"id": 12345, "q": 2}, {"id": 54321, "q": 3}])

    def test_weighted_cart_preserves_exact_kg_quantities_on_the_wire(self):
        text = json.dumps({"ok": True, "data": {"url": "https://vkusvill.ru/cart/synthetic"}})
        self.respond({"result": {"content": [{"type": "text", "text": text}]}})
        answer = self.tools["vkusvill_cart"]["handler"](items=[
            {"xml_id": "12345", "quantity": 0.35},
            {"xml_id": "54321", "quantity": 0.012345},
            {"xml_id": "999999999", "quantity": 0.01},
        ])
        self.assertEqual(answer, text)
        self.urlopen.assert_called_once()
        payload = json.loads(self.urlopen.call_args.args[0].data)
        self.assertEqual(payload["params"]["arguments"]["products"], [
            {"id": 12345, "q": 0.35}, {"id": 54321, "q": 0.012345}, {"id": 999999999, "q": 0.01},
        ])

    def test_invalid_cart_fails_before_any_request(self):
        valid = {"xml_id": "12345", "quantity": 2}
        handler = self.tools["vkusvill_cart"]["handler"]
        for quantity in (0, -1, 0.001, 40.0001, 41, "1.5", None, True, False, float("nan"),
                         float("inf"), float("-inf"), {}, "many"):
            with self.subTest(quantity=quantity):
                self.assert_tool_error(handler(items=[valid, {"xml_id": "54321", "quantity": quantity}]), "quantity")
        for items in (None, [], [valid] * 101, {"xml_id": "12345"}):
            with self.subTest(items_type=type(items).__name__):
                self.assert_tool_error(handler(items=items), "items")
        self.assert_tool_error(handler(), "items")
        self.assert_tool_error(handler(items=[valid, {"id": "54321"}]), "xml_id")
        for product_id in (True, 0, 1.5, "1000000000", "bad"):
            with self.subTest(product_id=product_id):
                self.assert_tool_error(handler(items=[valid, {"xml_id": product_id}]), "xml_id")
        self.urlopen.assert_not_called()

    def test_invalid_search_and_product_fail_before_any_request(self):
        search = self.tools["vkusvill_search"]["handler"]
        for args, field in (({}, "query"), ({"query": 2}, "query"), ({"query": " "}, "query"),
                            ({"query": "a" * 256}, "query"), ({"query": "сыр", "page": 0}, "page"),
                            ({"query": "сыр", "page": 1.5}, "page"), ({"query": "сыр", "page": True}, "page"),
                            ({"query": "сыр", "page": 100000}, "page"), ({"query": "сыр", "sort": "other"}, "sort")):
            with self.subTest(field=field, args=args):
                self.assert_tool_error(search(**args), field)
        product = self.tools["vkusvill_product"]["handler"]
        self.assert_tool_error(product(), "product_id")
        for product_id in (None, True, 0, "-1", "1000000000", "bad"):
            with self.subTest(product_id=product_id):
                self.assert_tool_error(product(product_id=product_id), "product_id")
        self.urlopen.assert_not_called()
