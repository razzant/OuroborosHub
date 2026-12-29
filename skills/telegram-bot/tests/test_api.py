import asyncio
import io
import json
import pathlib

import pytest

from telegram_bot.api import TelegramApiError, TelegramClient


class FakeTransport:
    def __init__(self):
        self.json_calls = []
        self.multipart_calls = []
        self.download_calls = []

    async def post_json(self, url, payload, timeout_sec):
        self.json_calls.append((url, payload, timeout_sec))
        if url.endswith("/getFile"):
            return {"ok": True, "result": {"file_path": "docs/x.txt", "file_size": 4}}
        return {"ok": True, "result": {"message_id": len(self.json_calls)}}

    async def post_multipart(self, url, fields, file_field, file_path, timeout_sec):
        self.multipart_calls.append(
            (url, fields, file_field, pathlib.Path(file_path), timeout_sec)
        )
        return {"ok": True, "result": {"message_id": 50}}

    async def get_bytes(self, url, timeout_sec, max_bytes):
        self.download_calls.append((url, timeout_sec, max_bytes))
        return b"data"


def _client_with_answer(monkeypatch, endpoint, body):
    def open_response(request, *, timeout):
        assert request.full_url == f"https://example.invalid/bottoken/{endpoint}"
        return io.BytesIO(body)

    monkeypatch.setattr("telegram_bot.api._open_post", open_response)
    return TelegramClient("token", api_server="https://example.invalid")


def test_get_updates_accepts_a_rich_message_batch_over_two_mib(monkeypatch):
    article = {"blocks": [{"type": "paragraph", "text": "Set the table for dinner. " * 1200}]}
    updates = [{"update_id": i, "message": {
        "message_id": i, "date": 1_700_000_000,
        "chat": {"id": -42, "type": "supergroup", "title": "Recipes"},
        "from": {"id": 3, "is_bot": False, "first_name": "Cook"},
        "rich_message": article,
    }} for i in range(1, 81)]
    body = json.dumps({"ok": True, "result": updates}).encode("utf-8")
    assert 2 * 1024 * 1024 < len(body) <= 4 * 1024 * 1024
    client = _client_with_answer(monkeypatch, "getUpdates", body)
    assert asyncio.run(client.get_updates(offset=1)) == updates


@pytest.mark.parametrize("endpoint,limit", [("getMe", 2 * 1024 * 1024), ("getUpdates", 4 * 1024 * 1024)])
def test_client_rejects_a_json_answer_one_byte_over_its_limit(monkeypatch, endpoint, limit):
    result = {"id": 9, "is_bot": True, "first_name": "Bot", "username": "test_bot"} if endpoint == "getMe" else []
    body = json.dumps({"ok": True, "result": result}).encode("utf-8").ljust(limit + 1, b" ")
    client = _client_with_answer(monkeypatch, endpoint, body)
    with pytest.raises(TelegramApiError, match=rf"response exceeds {limit} bytes$"):
        asyncio.run(client.get_me() if endpoint == "getMe" else client.get_updates(offset=1))


def test_get_file_download_and_text_topic_reply(tmp_path):
    asyncio.run(_get_file_download_and_text_topic_reply(tmp_path))


async def _get_file_download_and_text_topic_reply(tmp_path):
    transport = FakeTransport()
    client = TelegramClient("token", transport=transport)
    target = await client.download_file("file-1", tmp_path / "staged.txt")
    assert target.read_bytes() == b"data"
    assert transport.json_calls[0][1] == {"file_id": "file-1"}
    assert "/file/bottoken/docs/x.txt" in transport.download_calls[0][0]

    receipts = await client.send_message(
        "-10",
        "hello",
        topic_id=7,
        reply_to_message_id=6,
    )
    assert receipts
    payload = transport.json_calls[-1][1]
    assert payload["message_thread_id"] == 7
    assert payload["reply_parameters"] == {"message_id": 6}


def test_send_photo_and_document_use_distinct_multipart_fields(tmp_path):
    asyncio.run(_send_photo_and_document_use_distinct_multipart_fields(tmp_path))


async def _send_photo_and_document_use_distinct_multipart_fields(tmp_path):
    transport = FakeTransport()
    client = TelegramClient("token", transport=transport)
    photo = tmp_path / "image.png"
    photo.write_bytes(b"png")
    document = tmp_path / "report.pdf"
    document.write_bytes(b"pdf")

    await client.send_photo("1", photo, caption="image", topic_id=3)
    await client.send_document("1", document, caption="report", reply_to_message_id=2)

    assert [call[2] for call in transport.multipart_calls] == ["photo", "document"]
    assert transport.multipart_calls[0][1]["message_thread_id"] == "3"
    assert "reply_parameters" in transport.multipart_calls[1][1]


def test_edit_and_reaction_operations_use_bot_api_method_shapes():
    asyncio.run(_edit_and_reaction_operations_use_bot_api_method_shapes())


async def _edit_and_reaction_operations_use_bot_api_method_shapes():
    transport = FakeTransport()
    client = TelegramClient("token", transport=transport)
    edited = await client.operation("editMessageText", {
        "chat_id": "-42", "message_id": 7, "text": "corrected",
        "parse_mode": "HTML", "message_thread_id": 3,
    })
    reacted = await client.operation("setMessageReaction", {
        "chat_id": "-42", "message_id": 7,
        "reaction": [{"type": "emoji", "emoji": "👍"}], "is_big": False,
    })
    assert edited["message_id"] == 1 and reacted["ok"] is True
    assert transport.json_calls[-2][1] == {
        "chat_id": "-42", "message_id": 7, "text": "corrected",
        "parse_mode": "HTML",
    }
    assert transport.json_calls[-1][1]["reaction"] == [{"type": "emoji", "emoji": "👍"}]


class _TooBigTransport(FakeTransport):
    def __init__(self, response):
        super().__init__()
        self.response = response

    async def post_json(self, url, payload, timeout_sec):
        self.json_calls.append((url, payload, timeout_sec))
        return self.response


def test_a_file_telegram_will_not_serve_is_a_typed_refusal(tmp_path):
    from telegram_bot.api import TelegramFileTooLarge

    async def attempt(response):
        client = TelegramClient("token", transport=_TooBigTransport(response))
        try:
            await client.download_file("file-1", tmp_path / "x.zip")
        except TelegramApiError as exc:
            return exc
        return None

    refused = asyncio.run(attempt({"ok": False, "error_code": 400, "description": "Bad Request: file is too big"}))
    declared = asyncio.run(attempt({"ok": True, "result": {"file_path": "d/x.zip", "file_size": 487_480_164}}))
    other = asyncio.run(attempt({"ok": False, "error_code": 400, "description": "Bad Request: wrong file_id"}))
    assert isinstance(refused, TelegramFileTooLarge) and isinstance(declared, TelegramFileTooLarge)
    assert isinstance(other, TelegramApiError) and not isinstance(other, TelegramFileTooLarge)


def test_a_body_longer_than_the_limit_is_the_same_typed_refusal(monkeypatch):
    from telegram_bot import api
    from telegram_bot.api import TelegramFileTooLarge

    class Body:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size):
            return b"x" * size  # the server keeps sending past the limit

    monkeypatch.setattr(api.urllib.request, "urlopen", lambda request, timeout: Body())
    transport_class = next(value for value in vars(api).values()
                           if isinstance(value, type) and "_get_bytes" in vars(value))
    try:
        transport_class._get_bytes("https://example.invalid/file", 1.0, 10)
    except TelegramFileTooLarge:
        pass
    else:
        raise AssertionError("an over-limit body must be the typed too-large refusal")
    monkeypatch.setattr(api.urllib.request, "urlopen", lambda request, timeout: (_ for _ in ()).throw(OSError("reset")))
    try:
        transport_class._get_bytes("https://example.invalid/file", 1.0, 10)
    except TelegramFileTooLarge:
        raise AssertionError("a transport failure is not a size refusal")
    except api.TelegramApiError:
        pass
