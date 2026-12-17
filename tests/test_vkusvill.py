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

    def test_registered_tools_send_public_mcp_requests(self):
        self.assertCountEqual(self.tools, [name for name, *_ in CALLS])
        line = self.tools["vkusvill_cart"]["schema"]["properties"]["items"]["items"]
        self.assertEqual(line["required"], ["xml_id"])
        self.assertEqual(line["properties"]["xml_id"]["type"], "string")
        self.assertEqual(line["properties"]["quantity"]["type"], "integer")
        for name, args, upstream, arguments, text in CALLS:
            with self.subTest(tool=name):
                self.respond({"result": {"isError": False, "content": [{"type": "text", "text": text}]}},
                             sse=name == "vkusvill_cart")
                answer = self.tools[name]["handler"](args)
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
        envelopes = (
            ({"result": {"isError": True, "content": [{"type": "text", "text": message}]}}, True, message),
            ({"error": {"code": -32602, "message": message}}, False, message),
            ({}, False, "MCP не вернул результат"),
        )
        for name, args, *_ in CALLS:
            for envelope, sse, expected in envelopes:
                with self.subTest(tool=name, reply=envelope):
                    self.respond(envelope, sse=sse)
                    answer = self.tools[name]["handler"](args)
                    self.assertTrue(answer.startswith("❌"), answer)
                    self.assertIn(expected, answer)
                    self.assertNotIn("работает", answer)
                    self.urlopen.assert_called_once()

    def test_http_rejection_fails_check(self):
        self.urlopen.side_effect = HTTPError(client.MCP_URL, 400, "Bad Request", None, BytesIO(b"Header mismatch"))
        answer = self.tools["vkusvill_check"]["handler"]({})
        self.assertTrue(answer.startswith("❌"), answer)
        self.assertIn("HTTP 400: Header mismatch", answer)
        self.urlopen.assert_called_once()

    def test_whole_quantities_from_older_callers(self):
        self.respond({"result": {"content": [{"type": "text", "text": "synthetic cart link"}]}})
        answer = self.tools["vkusvill_cart"]["handler"]({"items": [
            {"xml_id": "12345", "quantity": "2"}, {"xml_id": "54321", "quantity": 3.0},
        ]})
        self.assertEqual(answer, "synthetic cart link")
        payload = json.loads(self.urlopen.call_args.args[0].data)
        self.assertEqual(payload["params"]["arguments"]["products"], [{"id": 12345, "q": 2}, {"id": 54321, "q": 3}])

    def test_invalid_cart_fails_before_any_request(self):
        valid = {"xml_id": "12345", "quantity": 2}
        handler = self.tools["vkusvill_cart"]["handler"]
        for quantity in (0, -1, 41, 1.5, "1.5", None, True):
            with self.subTest(quantity=quantity):
                answer = handler({"items": [valid, {"xml_id": "54321", "quantity": quantity}]})
                self.assertTrue(answer.startswith("❌"), answer)
                self.assertIn("quantity", answer)
        for items in ([], [valid] * 101, [valid, {"id": "54321"}], [valid, {"xml_id": "bad"}]):
            with self.subTest(count=len(items), last=items[-1:]):
                answer = handler({"items": items})
                self.assertTrue(answer.startswith("❌"), answer)
        self.urlopen.assert_not_called()
