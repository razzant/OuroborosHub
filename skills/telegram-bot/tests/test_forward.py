"""Reposts (0.15.0) through the real tool, custody, runtime worker and Bot API client.

Telegram and the Host are fakes; every chat, person, word and file is synthetic, and nothing leaves the process.
"""
from __future__ import annotations

import asyncio
import copy
import io
import itertools
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from telegram_bot import api as bot_api, events, forwarding, senders
from telegram_bot.api import TelegramApiError, TelegramClient, TelegramRequestNotSent
from telegram_bot.custody import CALL_STARTED, CustodyStore
from telegram_bot.events import parse_telegram_update
from telegram_bot.runtime import TelegramTransportRuntime
from telegram_bot.tools import make_forward_tool, make_operation_tool, make_receipt_tool

from test_formatted_delivery import send_tool
from test_reactions import CAPABLE, Host, drain_reports, valid_receipt

BOT = "9"
BOT_USER = {"id": 9, "is_bot": True, "username": "presence_bot", "first_name": "Presence"}
GROUP = {"id": -200, "type": "supergroup", "title": "Plain"}
FORUM = {"id": -100, "type": "supergroup", "title": "Forum", "is_forum": True}
CHANNEL = {"id": -300, "type": "channel", "title": "Reading Club"}
ANN = {"id": 55, "first_name": "Ann", "last_name": "Lee", "username": "ann"}
DM = "55"
# Above the 20 MiB a bot may download: such a file never reaches the bot, but Telegram can still repeat it.
BIG = 30 * 1024 * 1024
DESCRIPTIONS = {400: "Bad Request: message to forward not found", 403: "Forbidden: bot is not a member",
                429: "Too Many Requests: retry after 1", 502: "Bad Gateway"}


class Crash(BaseException):
    """The process ends here: nothing in the runtime catches it."""


class Wire:
    """Telegram's side of the Bot API client: records each call's exact fields and answers as scripted (an int is
    Telegram's error with that code, an exception is raised after the request arrived, anything else is ``result``)."""

    def __init__(self):
        self.calls = []
        self.script = {}
        self._ids = itertools.count(900)

    def answer(self, method, *outcomes):
        self.script.setdefault(method, []).extend(outcomes)

    def sent(self, method):
        return [fields for name, fields in self.calls if name == method]

    async def post_json(self, url, payload, timeout_sec):
        return self._answer(url.rsplit("/", 1)[-1], payload)

    async def post_json_strict(self, url, payload, timeout_sec):
        return self._answer(url.rsplit("/", 1)[-1], payload)

    async def post_multipart(self, url, fields, file_field, file_path, timeout_sec, **_observers):
        return self._answer(url.rsplit("/", 1)[-1], {**fields, "_file": file_field})

    def _answer(self, method, fields):
        self.calls.append((method, copy.deepcopy(fields)))
        queued = self.script.get(method)
        if queued:
            outcome = queued.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if isinstance(outcome, int):
                return {"ok": False, "error_code": outcome, "description": DESCRIPTIONS[outcome],
                        **({"parameters": {"retry_after": 0}} if outcome == 429 else {})}
            return {"ok": True, "result": outcome}
        return {"ok": True, "result": self._result(method, fields)}

    def _message(self, chat_id, **content):
        chat = {"id": int(chat_id), "type": "private" if int(chat_id) > 0 else "supergroup"}
        return {"message_id": next(self._ids), "date": 1_800_000_000, "chat": chat, "from": BOT_USER, **content}

    def _result(self, method, fields):
        if method == "getMe":
            return BOT_USER
        if method == "sendMessage":
            return self._message(fields["chat_id"], text=fields.get("text", ""))
        if method == "editMessageCaption":
            from telegram_bot.formatting import _telegram_html_to_plain

            chat_id = int(fields["chat_id"])
            caption = fields["caption"]
            if fields.get("parse_mode") == "HTML":
                caption = _telegram_html_to_plain(caption)
            return {"message_id": fields["message_id"], "date": 1_800_000_000, "edit_date": 1_800_000_050,
                    "chat": {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"}, "from": BOT_USER,
                    **({"caption": caption} if caption else {}),
                    "video": {"file_id": "own-video", "file_unique_id": "u-own", "file_size": BIG, "duration": 9,
                              "mime_type": "video/mp4"}}
        if method == "sendVideo":
            return self._message(fields["chat_id"], **({"caption": fields["caption"]} if fields.get("caption") else {}),
                                 video={"file_id": "own-video", "file_unique_id": "u-own", "file_size": BIG,
                                        "duration": 9, "mime_type": "video/mp4", "width": 640, "height": 360})
        if method == "editMessageText":
            chat = {"id": int(fields["chat_id"]), "type": "private"}
            return {"message_id": fields["message_id"], "date": 1_800_000_000, "edit_date": 1_800_000_050,
                    "chat": chat, "from": BOT_USER, "text": fields["text"]}
        if method == "forwardMessage":
            return self._message(fields["chat_id"], text="as Telegram repeats it",
                                 forward_origin={"type": "hidden_user", "sender_user_name": "Ann Lee", "date": 1})
        if method in {"forwardMessages", "copyMessages"}:
            return [{"message_id": next(self._ids)} for _ in fields["message_ids"]]
        if method == "copyMessage":
            return {"message_id": next(self._ids)}
        raise AssertionError(f"unscripted Bot API method {method}")


def worker(path, wire):
    value = TelegramTransportRuntime(state_dir=path, token_provider=lambda: "fake-token", logger=None,
                                     submitter=Host(CAPABLE))
    value._client = TelegramClient("fake-token", transport=wire)
    value._client_token, value._bot_id = "fake-token", BOT
    return value


def restart(path, wire):
    later = worker(path, wire)
    later.store.release_own_leases()  # as run() does first
    return later


def drain(value):
    for _ in range(30):
        with sqlite3.connect(value.store.path) as db:
            db.execute("UPDATE outbox SET available_at=0 WHERE state='pending'")
        if not asyncio.run(value.process_one_outbox()):
            return
    raise AssertionError("the outbox never became quiet")


def reports(value):
    asyncio.run(drain_reports(value))
    return value.submitter.reports


def said(update_id, message_id, *, chat=GROUP, text="the words", topic=None, edited=False):
    body = {"message_id": message_id, "date": 1_700_000_000, "chat": chat, "from": ANN, "text": text}
    if topic:
        body.update(message_thread_id=topic, is_topic_message=True)
    if edited:
        body["edit_date"] = 1_700_000_100
    return {"update_id": update_id, "edited_message" if edited else "message": body}


def video(update_id, message_id, *, caption="", album="", protected=False, size=BIG):
    body = {"message_id": message_id, "date": 1_700_000_000, "chat": GROUP, "from": ANN,
            "video": {"file_id": f"v{message_id}", "file_unique_id": f"uv{message_id}", "file_size": size,
                      "duration": 9, "mime_type": "video/mp4", "width": 640, "height": 360}}
    if caption:
        body["caption"] = caption
    if album:
        body["media_group_id"] = album
    if protected:
        body["has_protected_content"] = True
    return {"update_id": update_id, "message": body}


def heard(store, *updates):
    for update in updates:
        event = parse_telegram_update(update, bot_account_id=BOT, places=True)
        assert event is not None
        store.commit_update(update["update_id"], event)


def article(url="https://example.invalid/source", *, label="Menu"):
    return {"blocks": [
        {"type": "paragraph", "text": ["📚 ", {"type": "url", "text": label, "url": url}]},
        {"type": "photo", "photo": [{"file_id": "embedded", "file_unique_id": "u-cover", "file_size": 42}]},
    ]}


def receive_article(value, update_id, message_id, rich, *, edited=False):
    update = said(update_id, message_id, edited=edited)
    message = update["edited_message" if edited else "message"]
    message.pop("text")
    message["rich_message"] = rich
    value._commit_raw_update(update, account=BOT, username="presence_bot", download_limit=20 * 1024**2,
                             group_only=False)


def allow_individual_senders(path):
    (path / "settings.json").write_text(json.dumps({"sender_filter_mode": "allowlist",
                                                    "allowed_sender_ids": ["55"]}), encoding="utf-8")


def receive_filtered_channel_edit(value, post, **change):
    update = {"update_id": 20, "edited_channel_post": {**post, "edit_date": post["date"] + 2, **change}}
    value._commit_raw_update(update, account=BOT, username="presence_bot", download_limit=20 * 1024**2,
                             group_only=False)
    assert value.store.telegram_offset() == 21
    assert value.store.inbox_event(f"telegram:{BOT}:20") is None


def process_at_http_worker(value, monkeypatch, method, *, during_wait, result):
    """Park the real urllib POST worker at entry until the fixture's update is committed on the loop."""
    requests = []
    real_post = bot_api.UrllibTelegramTransport._post_json

    def open_request(request, *, timeout):
        endpoint = request.full_url.rsplit("/", 1)[-1]
        requests.append((endpoint, json.loads(request.data)))
        assert endpoint == method
        body = json.dumps({"ok": True, "result": result}).encode()
        response = io.BytesIO(body)
        response.headers = {"Content-Length": str(len(body))}
        return response

    async def process():
        loop = asyncio.get_running_loop()
        waiting, resume = asyncio.Event(), threading.Event()

        def post(url, *args, **kwargs):
            if url.endswith(f"/{method}"):
                loop.call_soon_threadsafe(waiting.set)
                assert resume.wait(10), "the fixture never released the HTTP worker"
            return real_post(url, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(bot_api.UrllibTelegramTransport, "_post_json", staticmethod(post))
            patch.setattr(bot_api, "_open_post", open_request)
            patch.setattr(value, "_client", TelegramClient("fake-token", api_server="https://telegram.invalid"))
            task = asyncio.create_task(value.process_one_outbox())
            try:
                await asyncio.wait_for(waiting.wait(), timeout=5)
                during_wait()
            finally:
                resume.set()
                assert await task

    asyncio.run(process())
    return requests


def forward_tool(path, account=BOT, owner=""):
    return make_forward_tool(SimpleNamespace(get_state_dir=lambda: str(path)),
                             standalone_account=lambda: account, owner_account=lambda: owner)


def queue(tool, **call):
    """Queue through the tool's answers: the bot and places first, then the recorded description, then the row."""
    answer = tool(**call)
    assert answer.get("status") == "needs_arguments", answer
    for _ in range(2):
        if answer.get("status") != "needs_arguments":
            break
        # Nothing of what the messages say comes with a correction of the bot or the places (only after it).
        assert ("source" in answer["retry_arguments"]) == (answer["code"] == "canonical_content_required"), answer
        call = answer["retry_arguments"]
        answer = tool(**call)
    assert answer["ok"] and answer["state"] == "queued", answer
    return call


def own_id(store, delivery_id):
    """The message a delivered send put into the chat: a file's receipt keeps it whole, a text's keeps each part."""
    receipt = store.delivery_receipt(delivery_id)["provider_receipt"]
    return (receipt.get("message") or receipt["messages"][0])["message_id"]


def outbox_rows(path):
    with sqlite3.connect(path / "custody.sqlite3") as db:
        return db.execute("SELECT delivery_id FROM outbox").fetchall()


# -- One message, end to end ----------------------------------------------------------------------------------------

def test_a_received_message_is_forwarded_once_after_its_recorded_description_is_shown(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7))
    tool = forward_tool(tmp_path)

    first = tool(chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="r1")
    assert first["status"] == "needs_arguments" and first["code"] == "canonical_account_required"
    retry = first["retry_arguments"]
    assert {key: retry[key] for key in ("account_id", "chat_id", "from_chat_id", "message_ids", "mode")} == {
        "account_id": BOT, "chat_id": DM, "from_chat_id": "-200", "message_ids": [7], "mode": "forward"}
    # Nothing the message says until a call names this bot (the Host checks the read by the call's own arguments).
    assert not {"topic_id", "from_topic_id", "caption", "source"} & set(retry)
    second = tool(**retry)
    assert second["code"] == "canonical_content_required" and outbox_rows(tmp_path) == []
    retry = second["retry_arguments"]
    (shown,) = retry["source"]["messages"]
    assert shown["sender"] == {"name": "Ann Lee", "username": "ann"}  # who posted it; the numeric id stays in custody
    assert (shown["text"], shown["known_as"], shown["protected"]) == ("the words", "received", False)
    assert shown["message_id"] == 7 and len(shown["revision"]) == 64
    assert outbox_rows(tmp_path) == []  # nothing queued yet

    first = tool(**retry)
    assert first["state"] == "queued" and first["note"] == (
        "Telegram has not confirmed it yet; it goes out by itself when it can: "
        f"telegram_receipt(operation='forward', request_id='r1', account_id='{BOT}') reads what Telegram did.")
    drain(value)
    assert wire.sent("forwardMessage") == [{"chat_id": DM, "from_chat_id": "-200", "message_id": 7}]

    receipt = value.store.delivery_receipt("telegram-forward:r1")
    assert receipt["state"] == "delivered" and receipt["account_id"] == BOT
    provider = receipt["provider_receipt"]
    assert provider["kind"] == "forward" and provider["mode"] == "forward" and provider["chat_id"] == DM
    assert provider["repeated_from"] == {"chat_id": "-200", "message_ids": [7], "revision": retry["source"]["revision"]}
    (new,) = provider["messages"]
    assert new["forward_origin"]["type"] == "hidden_user" and "chat" not in new and "text" not in new

    (report,) = reports(value)
    valid_receipt(report)
    assert (report["part_id"], report["state"], report["text"], report["format"]) == ("0", "delivered", "", "")
    assert report["conversation_id"] == DM and report["message"]["kind"] == "forward"
    # What appeared there, as Telegram's answer shows it: never the source's words, sender or address as recorded.
    message = report["message"]
    assert message["message_id"] == new["message_id"] and message["repeated"] == {"text": "as Telegram repeats it"}
    assert {key: message["forward_origin"][key] for key in ("type", "name")} == {"type": "hidden_user",
                                                                                "name": "Ann Lee"}
    assert "the words" not in json.dumps(report) and "chosen" not in message and "-200" not in json.dumps(message)

    # The same repost again is answered from its row, never asked of Telegram twice.
    again = tool(**retry)
    assert again == {"ok": True, "state": "delivered", "request_id": "r1", "account_id": BOT, "chat_id": DM,
                     "mode": "forward", "message_ids": [7], "confirmed_message_ids": [new["message_id"]],
                     "note": "Nothing new was queued; this is about the message saved before under this request_id."}
    drain(value)
    assert len(wire.sent("forwardMessage")) == 1
    assert make_receipt_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)))(
        request_id="r1", operation="forward")["state"] == "delivered"


def test_a_video_too_large_for_the_bot_to_download_is_forwarded_without_fetching_it(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, video(20, 31, caption="a long clip"))
    retry = queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[31],
                  request_id="big")
    (shown,) = retry["source"]["messages"]
    assert shown["media"] == [{"kind": "video", "mime_type": "video/mp4", "size_bytes": BIG, "duration_sec": 9}]
    drain(value)
    assert [name for name, _ in wire.calls] == ["forwardMessage"]  # no getFile, no download, no upload
    assert value.store.delivery_receipt("telegram-forward:big")["state"] == "delivered"


def test_a_full_article_answer_is_parsed_once_for_report_receipt_and_own_snapshot(tmp_path, monkeypatch):
    wire = Wire()
    value = worker(tmp_path, wire)
    receive_article(value, 20, 7, article())
    retry = queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7],
                  request_id="article")
    (source,) = retry["source"]["messages"]
    link = {"type": "text_link", "offset": 3, "length": 4, "url": "https://example.invalid/source"}
    assert source["is_rich_message"] is True and source["text"] == "📚 Menu" and source["entities"] == [link]
    assert source["sender"] == {"name": "Ann Lee", "username": "ann"}

    # Telegram can show a different revision than the one already in custody.
    url = "https://example.invalid/delivered"
    content = article(url, label="Dish")
    content["blocks"].append({"type": "map", "location": {"latitude": 12.5, "longitude": 34.5}, "zoom": 9})
    origin = {"type": "hidden_user", "sender_user_name": "Original Reader", "date": 1_699_000_000}
    message = wire._message(DM, rich_message=content, forward_origin=origin)
    wire.answer("forwardMessage", message)
    parsed = []
    extract = events.extract_rich_message

    def count_parse(value):
        parsed.append(value)
        return extract(value)

    with monkeypatch.context() as patch:
        patch.setattr(events, "extract_rich_message", count_parse)
        drain(value)
        (report,) = reports(value)
        receipt = value.store.delivery_receipt("telegram-forward:article")["provider_receipt"]
    assert parsed == [content]
    assert [name for name, _ in wire.calls] == ["forwardMessage"]
    valid_receipt(report)
    assert (report["text"], report["format"]) == ("", "")
    observed = report["message"]
    repeated = observed["repeated"]
    assert repeated["text"] == "📚 Dish" and repeated["entities"] == [{**link, "url": url}]
    assert [item["kind"] for item in repeated["other_content"]] == ["rich_message", "map"]
    assert "photo after L1" in repeated["other_content"][0]["description"]
    assert observed["forward_origin"]["name"] == "Original Reader"
    assert observed["media"] == [{"kind": "photo", "mime_type": "image/jpeg", "size_bytes": 42}]

    assert receipt["messages"] == [{key: observed[key] for key in (
        "message_id", "date", "is_rich_message", "forward_origin", "media")}]
    message_id = message["message_id"]
    snapshot = value.store.forward_sources(BOT, DM, [message_id])[message_id]["snapshot"]
    assert snapshot["known_as"] == forwarding.FORWARDED and snapshot["is_rich_message"] is True
    assert snapshot["forward_origin"] == origin and snapshot["media"][0]["file_unique_id"] == "u-cover"
    assert {key: snapshot[key] for key in repeated} == repeated
    with sqlite3.connect(value.store.path) as db:
        words, own = db.execute("SELECT text, is_self FROM telegram_messages WHERE message_id=?",
                                (message_id,)).fetchone()
    assert (words, own) == ("", 1)


def test_article_copy_keeps_embedded_photo_but_cannot_change_a_caption(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    content = article()
    receive_article(value, 20, 7, content)
    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": DM, "from_chat_id": "-200", "message_ids": [7], "mode": "copy"}
    for caption in ("", "new caption"):
        assert tool(**call, caption=caption, request_id="blocked")["code"] == "no_caption"
    assert outbox_rows(tmp_path) == []
    wire.answer("copyMessage", {"message_id": 951})
    queue(tool, **call, request_id="copy-article")
    drain(value)
    assert wire.sent("copyMessage") == [{"chat_id": DM, "from_chat_id": "-200", "message_id": 7}]
    assert value.store.delivery_receipt("telegram-forward:copy-article")["provider_receipt"]["messages"] == [
        {"message_id": 951}]
    (report,) = reports(value)
    assert report["text"] == "" and report["message"] == {
        "kind": "forward", "mode": "copy", "message_id": 951, "caption": {"action": "keep"}}
    assert value.store.forward_sources(BOT, DM, [951])[951]["snapshot"] is None

    # Even when the provider's whole answer is kept under an ordinary send, this is still an article, not a photo post.
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"\xff\xd8\xff\xe0" + b"synthetic" * 8)
    own = wire._message(DM, rich_message=content)
    wire.answer("sendPhoto", own)
    assert send_tool(tmp_path)(chat_id=DM, kind="photo", file_path=str(cover), request_id="own-article")["ok"]
    drain(value)
    original = "telegram-send:own-article"
    target = value.store.caption_edit_target(BOT, DM, own["message_id"], original_delivery_id=original)
    assert target["own"] and target["snapshot"]["is_rich_message"] is True
    assert not forwarding.confirms_media_send(target["snapshot"]) and target["send_media"] is None
    edit = make_operation_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)), lambda: BOT)
    result = edit(method="editMessageCaption", chat_id=DM, message_id=own["message_id"], request_id="edit-article",
                  account_id=BOT, original_delivery_id=original, text="new caption")
    assert result["code"] == "caption_not_supported"
    assert ("telegram-operation:edit-article",) not in outbox_rows(tmp_path) and not wire.sent("editMessageCaption")


def test_remove_caption_does_not_apply_to_an_article_even_alongside_an_ordinary_photo():
    records = {mid: {"topic_id": "", "snapshot": {"album": "a", "media": [{"kind": "photo"}], "protected": False}}
               for mid in (1, 2)}
    records[2]["snapshot"]["is_rich_message"] = True
    with pytest.raises(forwarding.ForwardRefused, match="no caption"):
        forwarding.assess(BOT, DM, "", [1, 2], records, mode="copy", caption="")


def test_the_bots_own_video_and_its_forward_can_be_reposted(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    clip = tmp_path / "work" / "clip.mp4"
    clip.parent.mkdir()
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"synthetic" * 64)
    assert send_tool(tmp_path)(chat_id=DM, kind="video", file_path=str(clip), request_id="own")["ok"]
    drain(value)
    own = own_id(value.store, "telegram-send:own")

    tool = forward_tool(tmp_path)
    retry = queue(tool, account_id=BOT, chat_id=DM, from_chat_id=DM, message_ids=[own], request_id="again")
    (shown,) = retry["source"]["messages"]
    assert shown["known_as"] == "sent_by_this_bot" and shown["sender"]["self"] is True
    assert shown["media"][0]["size_bytes"] == BIG
    drain(value)
    assert wire.sent("forwardMessage") == [{"chat_id": DM, "from_chat_id": DM, "message_id": own}]
    (forwarded,) = value.store.delivery_receipt("telegram-forward:again")["provider_receipt"]["messages"]

    # The forwarded message is the bot's own without words, and can itself be reposted.
    retry = queue(tool, account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[forwarded["message_id"]],
                  request_id="onward")
    assert retry["source"]["messages"][0]["known_as"] == "forwarded_by_this_bot"
    with sqlite3.connect(tmp_path / "custody.sqlite3") as db:
        (words,) = db.execute("SELECT text FROM telegram_messages WHERE message_id=?",
                              (forwarded["message_id"],)).fetchone()
    assert words == ""  # never presented as the bot's own speech
    assert not wire.sent("getFile")


def test_a_repost_into_a_forum_topic_checks_that_topic_and_names_it_to_telegram(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id="-100", topic_id=7, from_chat_id="-200", message_ids=[7],
          request_id="t")
    drain(value)
    assert value.submitter.place_checks == [(BOT, "-100", "7")]
    assert wire.sent("forwardMessage") == [{"chat_id": "-100", "from_chat_id": "-200", "message_id": 7,
                                            "message_thread_id": 7}]
    receipt = value.store.delivery_receipt("telegram-forward:t")
    assert receipt["state"] == "delivered" and receipt["provider_receipt"]["topic_id"] == "7"
    (report,) = reports(value)
    valid_receipt(report)
    assert (report["conversation_id"], report["thread_id"]) == ("-100", "7")


def test_a_forward_shows_who_posted_it_here_and_whose_words_they_first_were(tmp_path):
    value = worker(tmp_path, Wire())
    update = said(20, 7, text="their words")
    update["message"]["forward_origin"] = {"type": "channel", "chat": {"id": -1009, "type": "channel",
                                                                       "title": "Source", "username": "src"},
                                           "message_id": 3, "date": 1_699_000_000, "author_signature": "Bo"}
    heard(value.store, update)
    answer = forward_tool(tmp_path)(account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="o")
    (shown,) = answer["retry_arguments"]["source"]["messages"]
    assert shown["sender"] == {"name": "Ann Lee", "username": "ann"}
    origin = shown["forward_origin"]
    assert {key: origin[key] for key in ("type", "name", "username", "signature")} == {
        "type": "channel", "name": "Source", "username": "src", "signature": "Bo"}
    assert "sent_at" in origin and "-1009" not in json.dumps(shown)  # the origin's numeric ids stay in custody


def test_contact_in_repost_source_and_full_forward_answer_preserves_exact_vcard(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    contact = {"phone_number": "+12025550101", "first_name": "Fictional", "last_name": "Reader",
               "vcard": "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Fictional Reader\r\nNOTE:" + "x" * 4100
               + "\r\nEMAIL:reader@example.invalid\r\nEND:VCARD\r\n"}
    update = said(20, 7, text="")
    update["message"]["contact"] = contact
    event = parse_telegram_update(update, bot_account_id=BOT, places=True)
    assert event.to_dict()["message"]["non_text"] == [
        {"kind": "contact", "description": "Fictional Reader +12025550101"}]
    assert "vcard" not in json.dumps(event.to_dict())
    heard(value.store, update)
    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": DM, "from_chat_id": "-200", "message_ids": [7], "request_id": "contact"}
    first = tool(**call)["retry_arguments"]
    assert first["source"]["messages"][0]["contact"] == contact

    changed = {**contact, "vcard": contact["vcard"].replace("reader@", "library@")}
    heard(value.store, {"update_id": 21, "message": {**update["message"], "contact": changed}})
    current = tool(**first)["retry_arguments"]
    assert current["source"]["messages"][0]["contact"] == changed
    assert current["source"]["revision"] != first["source"]["revision"]
    assert tool(**current)["state"] == "queued"
    # Only Telegram's full reply proves what appeared. Deliberately return a third exact card.
    returned = {**contact, "vcard": contact["vcard"].replace("reader@", "desk@")}
    wire.answer("forwardMessage", wire._message(DM, contact=returned))
    drain(value)
    assert wire.sent("forwardMessage") == [{"chat_id": DM, "from_chat_id": "-200", "message_id": 7}]
    (report,) = reports(value)
    assert report["message"]["repeated"]["contact"] == returned
    assert report["text"] == ""


def test_a_file_name_the_parser_may_have_made_up_is_not_shown_as_the_senders(tmp_path):
    value = worker(tmp_path, Wire())

    def posted(update_id, message_id, **media):
        return {"update_id": update_id, "message": {"message_id": message_id, "date": 1_700_000_000, "chat": GROUP,
                                                    "from": ANN, **media}}

    heard(value.store,
          posted(20, 41, document={"file_id": "d41", "file_unique_id": "ud41", "file_name": "notes.pdf",
                                   "mime_type": "application/pdf", "file_size": 10}),
          posted(21, 42, video={"file_id": "v42", "file_unique_id": "uv42", "file_name": "clip", "duration": 3,
                                "mime_type": "video/mp4", "file_size": 10, "width": 1, "height": 1}),
          posted(22, 43, document={"file_id": "d43", "file_unique_id": "ud43", "file_size": 10}))
    records = value.store.forward_sources(BOT, "-200", [41, 42, 43])
    names = {mid: [item.get("file_name") for item in records[mid]["snapshot"]["media"]] for mid in records}
    # "clip" became "clip.mp4" and the nameless one "document" locally: neither is what Telegram holds.
    assert names == {41: ["notes.pdf"], 42: [None], 43: [None]}


# -- What the tool refuses ------------------------------------------------------------------------------------------

def test_unknown_unrecorded_and_mixed_topic_sources_are_refused_and_nothing_is_queued(tmp_path):
    value = worker(tmp_path, Wire())
    heard(value.store, said(20, 7), said(21, 3, chat=FORUM, topic=5), said(22, 4, chat=FORUM, topic=6))
    tool = forward_tool(tmp_path)
    base = {"account_id": BOT, "chat_id": DM, "request_id": "x"}

    never = tool(**base, from_chat_id="-200", message_ids=[8])
    assert never["code"] == "source_unknown" and never["message_ids"] == [8] and "Nothing was queued" in never["error"]
    # A message recorded before 0.15.0 (or again by an earlier version) has no description.
    with sqlite3.connect(tmp_path / "custody.sqlite3") as db:
        db.execute("UPDATE telegram_messages SET source_json='' WHERE message_id=7")
    assert tool(**base, from_chat_id="-200", message_ids=[7])["code"] == "source_unknown"

    assert tool(**base, from_chat_id="-100", message_ids=[3, 4])["code"] == "source_topic_mismatch"
    # One topic: the call is answered with the topic the bot recorded, whatever it named.
    for named in (None, 6):
        answer = tool(**base, from_chat_id="-100", message_ids=[3], **({} if named is None else {"from_topic_id": named}))
        assert answer["code"] == "canonical_conversation_required"
        assert answer["retry_arguments"]["from_topic_id"] == 5
        assert "source" not in answer["retry_arguments"]  # read from topic 5, which this call did not name
    assert outbox_rows(tmp_path) == []


def test_a_protected_message_is_never_repeated_and_a_set_containing_one_is_refused_whole(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, video(20, 11, album="g1"), video(21, 12, album="g1", protected=True))
    tool = forward_tool(tmp_path)
    for mode in ("forward", "copy"):
        answer = tool(account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[11, 12], mode=mode,
                      request_id=f"p-{mode}")
        assert answer["code"] == "source_protected" and answer["message_ids"] == [12]
        assert tool(account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[12], mode=mode,
                    request_id="p")["code"] == "source_protected"
    retry = queue(tool, account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[11], request_id="one")
    # The album's other members are named, never added.
    assert retry["source"]["album_members_known"] == [{"message_ids": [11, 12], "chosen": [11]}]
    drain(value)
    assert [name for name, _ in wire.calls] == ["forwardMessage"]
    assert wire.sent("forwardMessage") == [{"chat_id": DM, "from_chat_id": "-200", "message_id": 11}]


def test_caption_rules_are_checked_before_anything_is_queued(tmp_path):
    value = worker(tmp_path, Wire())
    heard(value.store, video(20, 11, caption="old words"), video(21, 12, album="g2", caption="first"),
          video(22, 13, album="g2"), said(23, 14))
    tool = forward_tool(tmp_path)
    base = {"account_id": BOT, "chat_id": DM, "from_chat_id": "-200", "request_id": "x"}
    assert tool(**base, message_ids=[11], caption="")["code"] == "caption_needs_copy"
    assert tool(**base, message_ids=[11], caption="new")["code"] == "caption_needs_copy"
    assert tool(**base, message_ids=[14], mode="copy", caption="new")["code"] == "no_caption"
    assert tool(**base, message_ids=[12, 13], mode="copy", caption="new")["code"] == "caption_per_message"
    assert tool(**base, message_ids=[11], mode="copy", caption="x" * 1025)["code"] == "caption_too_long"
    for blank in ("  ", "\u200b", "\ufe0f"):
        assert tool(**base, message_ids=[11], mode="copy", caption=blank)["code"] == "caption_blank"
    assert tool(**base, message_ids=list(range(1, 12)))["code"] == "too_many_messages"
    assert "Nothing was queued" in tool(**base, message_ids=[11, 11])["error"]
    assert "mode" in tool(**base, message_ids=[11], mode="link")["error"]
    assert outbox_rows(tmp_path) == []


def test_separate_posts_are_never_merged_into_one_repost(tmp_path):
    value = worker(tmp_path, Wire())
    heard(value.store, said(20, 7), said(21, 8), video(22, 31, album="g4"), video(23, 41, album="g5"))
    tool = forward_tool(tmp_path)
    for ids in ([7, 8], [7, 31], [31, 41]):
        answer = tool(account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=ids, request_id="m")
        assert answer["code"] == "not_one_album" and "Nothing was queued" in answer["error"]
    assert outbox_rows(tmp_path) == []


def test_owner_bot_unconfirmed_bot_and_direct_chat_conditions_are_refused(tmp_path):
    value = worker(tmp_path, Wire())
    heard(value.store, said(20, 7))
    call = {"chat_id": DM, "from_chat_id": "-200", "message_ids": [7], "request_id": "x"}
    assert forward_tool(tmp_path, account="")(**call)["code"] == "bot_unconfirmed"
    owner = forward_tool(tmp_path, owner="77")
    assert owner(**call, account_id="77")["code"] == "owner_bot_cannot_repost"
    held = forward_tool(tmp_path)(SimpleNamespace(owner_dm_condition={"provider": "telegram"}), account_id=BOT, **call)
    assert held["code"] == "owner_dm_not_for_reposts"
    assert outbox_rows(tmp_path) == []


def test_the_owner_bots_worker_never_reposts_a_row_it_finds(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="a")
    value.source_mode = "owner_bot"
    assert value.is_owner_bot
    drain(value)
    assert not wire.sent("forwardMessage")
    receipt = value.store.delivery_receipt("telegram-forward:a")
    assert receipt["state"] == "failed" and "owner's bot" in receipt["error"]


# -- Request identity -----------------------------------------------------------------------------------------------

def test_one_request_id_is_one_repost_across_restarts_and_another_request_under_it_is_refused(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7), said(21, 8))
    retry = queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7],
                  request_id="same")
    drain(value)
    later = forward_tool(tmp_path)  # a new process's tool on the same custody file
    for call in (retry, {**retry, "source": None}):  # the row decides, not the call
        assert later(**call)["note"].startswith("Nothing new was queued")
    for change in ({"message_ids": [8]}, {"chat_id": "-200"}, {"mode": "copy"}, {"topic_id": 4}):
        answer = later(**{**retry, **change})
        assert answer["code"] == "request_id_conflict" and "Nothing was queued" in answer["error"]
    drain(restart(tmp_path, wire))
    assert len(wire.sent("forwardMessage")) == 1


# -- Telegram's answers ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("code,calls,state", [(400, 1, "failed"), (403, 1, "failed"), (429, 2, "delivered")])
def test_a_refusal_ends_the_repost_once_and_a_flood_wait_retries_it(tmp_path, code, calls, state):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="r")
    wire.answer("forwardMessage", code)
    drain(value)
    drain(restart(tmp_path, wire))
    assert len(wire.sent("forwardMessage")) == calls
    receipt = value.store.delivery_receipt("telegram-forward:r")
    assert receipt["state"] == state
    if state == "failed":
        assert f"({code})" in receipt["error"] and not wire.sent("copyMessage")  # never tried as a copy
        (report,) = reports(value)
        valid_receipt(report)
        assert (report["part_id"], report["state"], report["text"]) == ("status", "failed", "")


@pytest.mark.parametrize("code", [400, 403])
def test_a_refusal_is_stored_with_the_call_so_a_crash_before_the_row_ends_never_asks_again(tmp_path, code):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="r")
    wire.answer("forwardMessage", code)

    def crash(*_args, **_kwargs):
        raise Crash()

    value._end_unsent = crash  # the process ends after Telegram's refusal, before the row is marked failed
    with pytest.raises(Crash):
        asyncio.run(value.process_one_outbox())
    drain(restart(tmp_path, wire))
    assert len(wire.sent("forwardMessage")) == 1
    receipt = value.store.delivery_receipt("telegram-forward:r")
    assert receipt["state"] == "failed" and f"({code})" in receipt["error"]


@pytest.mark.parametrize("ids,stored,end", [
    ([7], {"message_id": 5}, "delivered"),
    ([7], [{"message_id": 5}], "uncertain"),  # an array where one Message or MessageId answers
    ([7], {"id": 5}, "uncertain"),
    ([7, 8], [{"message_id": 5}, {"message_id": 6}], "delivered"),
    ([7, 8], {"message_id": 5}, "uncertain"),  # one object where an array answers
    ([7, 8], [{"message_id": 5}, {"message_id": 5}], "uncertain"),  # one message twice
    ([7, 8], [{"message_id": 5}, {"message_id": 6}, {"message_id": 9}], "uncertain"),  # more than chosen
    ([7, 8], [{"message_id": 5}, {"id": 6}], "uncertain"),
    ([7, 8], [{"message_id": 5}], "partial"),
    ([7, 8], [], "none"),
])
def test_an_answer_is_read_as_the_called_method_answers(ids, stored, end):
    assert forwarding.answer_end({"message_ids": ids}, stored)[0] == end


def test_an_answer_naming_one_message_twice_ends_the_repost_uncertain_and_it_is_not_resent(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, video(20, 21, album="g3"), video(21, 22, album="g3"))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[21, 22],
          request_id="dup")
    wire.answer("forwardMessages", [{"message_id": 950}, {"message_id": 950}])
    drain(value)
    drain(restart(tmp_path, wire))
    assert len(wire.sent("forwardMessages")) == 1
    receipt = value.store.delivery_receipt("telegram-forward:dup")
    assert receipt["state"] == "uncertain" and receipt["confirmed_messages"] == [{"message_id": 950}]
    (report,) = reports(value)
    assert (report["part_id"], report["state"], report["message"]["confirmed_parts"]) == ("status", "uncertain", 1)


def test_a_shorter_answer_stored_before_a_crash_ends_the_repost_failed_without_asking_again(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, video(20, 21, album="g3"), video(21, 22, album="g3"))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[21, 22],
          request_id="short")
    wire.answer("forwardMessages", [{"message_id": 950}])

    def crash(*_args, **_kwargs):
        raise Crash()

    value._end_unsent = crash
    with pytest.raises(Crash):
        asyncio.run(value.process_one_outbox())
    drain(restart(tmp_path, wire))
    assert len(wire.sent("forwardMessages")) == 1
    receipt = value.store.delivery_receipt("telegram-forward:short")
    assert receipt["state"] == "failed" and "1 of the 2" in receipt["error"]
    assert receipt["confirmed_messages"] == [{"message_id": 950}]


def test_after_a_rollback_and_back_the_receipt_reads_the_reposts_own_record(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7), said(21, 8))
    tool = forward_tool(tmp_path)
    queue(tool, account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="answered")
    queue(tool, account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[8], request_id="open")
    queue(tool, account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="untouched")
    queue(tool, account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="refused")
    heard(value.store, video(22, 10, album="sample"), video(23, 11, album="sample"))
    queue(tool, account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[10, 11], request_id="partial")
    answer = {"message_id": 950, "date": 1_800_000_000, "chat": {"id": 55, "type": "private"}, "from": BOT_USER}
    # 0.15.0 stored an answer or an open call, then 0.14.1 (which never reposts) ended each row failed.
    with sqlite3.connect(tmp_path / "custody.sqlite3") as db:
        for request_id, extra in (("answered", {"_sent_media": answer}),
                                  ("open", {CALL_STARTED: {"part": 0, "method": "forwardMessage"}}),
                                  ("untouched", {}),
                                  ("refused", {forwarding.REFUSED_KEY: {"method": "forwardMessage", "error_code": 403,
                                                                        "description": DESCRIPTIONS[403]}}),
                                  ("partial", {"_sent_media": [{"message_id": 951}]})):
            delivery_id = f"telegram-forward:{request_id}"
            (stored,) = db.execute("SELECT payload_json FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone()
            db.execute("UPDATE outbox SET state='failed', attempts=5, failed_at=1, lease_until=0, last_error=?, "
                       "payload_json=? WHERE delivery_id=?",
                       ("unsupported Telegram outbox kind: forward", json.dumps({**json.loads(stored), **extra}),
                        delivery_id))
    later = restart(tmp_path, wire)
    drain(later)
    assert not wire.calls  # nothing is sent again
    read = make_receipt_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)))
    answered = read(request_id="answered", operation="forward")
    assert answered["state"] == "delivered" and "own record" in answered["note"]
    assert not answered["error"]
    assert answered["provider_receipt"]["messages"] == [{"message_id": 950, "date": 1_800_000_000}]
    assert read(request_id="open", operation="forward")["state"] == "uncertain"
    untouched = read(request_id="untouched", operation="forward")
    assert untouched["state"] == "failed" and "note" not in untouched
    refused = read(request_id="refused", operation="forward")
    assert refused["state"] == "failed" and f"(403): {DESCRIPTIONS[403]}" in refused["error"]
    partial = read(request_id="partial", operation="forward")
    assert partial["state"] == "failed" and "forwarded 1 of the 2 messages" in partial["error"]
    assert partial["confirmed_messages"] == [{"message_id": 951}]
    with sqlite3.connect(tmp_path / "custody.sqlite3") as db:
        assert {r[0] for r in db.execute("SELECT last_error FROM outbox")} == {
            "unsupported Telegram outbox kind: forward"}


@pytest.mark.parametrize("outcome", [TelegramApiError("request", "TimeoutError"), Crash()])
def test_an_unknown_outcome_ends_the_repost_uncertain_and_it_is_never_asked_again(tmp_path, outcome):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="u")
    wire.answer("forwardMessage", outcome)
    if isinstance(outcome, Crash):
        with pytest.raises(Crash):
            asyncio.run(value.process_one_outbox())
    else:
        drain(value)
    for _ in range(2):
        drain(restart(tmp_path, wire))
    assert len(wire.sent("forwardMessage")) == 1
    receipt = value.store.delivery_receipt("telegram-forward:u")
    assert receipt["state"] == "uncertain" and receipt["provider_receipt"] == {}


def test_chosen_album_parts_go_in_one_call_and_a_shorter_answer_is_kept_unmatched_and_not_resent(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, *(video(20 + index, 21 + index, album="g3") for index in range(3)))
    tool = forward_tool(tmp_path)
    first = tool(account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[23, 21], request_id="parts")
    retry = first["retry_arguments"]
    assert first["code"] == "canonical_conversation_required" and retry["message_ids"] == [21, 23]
    retry = tool(**retry)["retry_arguments"]
    assert retry["source"]["album_members_known"] == [{"message_ids": [21, 22, 23], "chosen": [21, 23]}]
    assert tool(**retry)["state"] == "queued"
    wire.answer("forwardMessages", [{"message_id": 950}])
    drain(value)
    drain(restart(tmp_path, wire))
    assert wire.sent("forwardMessages") == [{"chat_id": DM, "from_chat_id": "-200", "message_ids": [21, 23]}]
    receipt = value.store.delivery_receipt("telegram-forward:parts")
    assert receipt["state"] == "failed" and receipt["confirmed_messages"] == [{"message_id": 950}]
    assert "1 of the 2" in receipt["error"] and "not matched" in receipt["error"]
    sent = reports(value)
    for report in sent:
        valid_receipt(report)
    assert [(report["part_id"], report["state"]) for report in sent] == [("0", "delivered"), ("status", "failed")]
    # Counted, not matched: which chosen part 950 repeats is unknown, and nothing of the chosen parts is shown.
    assert sent[0]["message"] == {"kind": "forward", "mode": "forward", "message_id": 950, "chosen_parts": 2,
                                  "confirmed_parts": 1}
    assert sent[1]["message"]["confirmed_parts"] == 1 and "chosen_parts" not in sent[1]["message"]

    queue(tool, account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[22], request_id="none")
    wire.answer("forwardMessage", 400)
    drain(value)
    assert value.store.delivery_receipt("telegram-forward:none")["state"] == "failed"


@pytest.mark.parametrize("state", ["queued", "delivered", "uncertain"])
def test_repeat_of_an_old_invisible_copy_keeps_its_outcome(tmp_path, monkeypatch, state):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, video(20, 11, caption="old words"))
    with monkeypatch.context() as old:
        old.setattr("telegram_bot.tools.has_visible_text", lambda *_: True)
        old.setattr("telegram_bot.runtime.has_visible_text", lambda *_: True)
        args = queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", mode="copy",
                     message_ids=[11], request_id="r", caption="\ufe0f")
        if state != "queued":
            if state == "uncertain":
                wire.answer("copyMessage", TimeoutError("answer lost"))
            drain(value)
    tool = forward_tool(tmp_path)
    assert tool(**args)["state"] == state
    assert tool(**{**args, "caption": "\u200b"})["code"] == "request_id_conflict"
    assert tool(**{**args, "request_id": "new"})["code"] == "caption_blank"
    drain(value)
    assert len(outbox_rows(tmp_path)) == 1 and len(wire.sent("copyMessage")) == int(state != "queued")
    if state == "queued":
        receipt = value.store.delivery_receipt("telegram-forward:r")
        assert receipt["state"] == "failed" and "caption is blank" in receipt["error"]


def test_copy_keeps_removes_or_replaces_captions_only_as_asked(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, video(20, 11, caption="old words"), video(21, 12, album="g2", caption="first"),
          video(22, 13, album="g2"))
    tool = forward_tool(tmp_path)
    base = {"account_id": BOT, "chat_id": DM, "from_chat_id": "-200", "mode": "copy"}
    for request_id, ids, caption in (("keep", [11], None), ("remove", [11], ""), ("replace", [11], "New words"),
                                     ("batch-remove", [12, 13], ""), ("batch-keep", [12, 13], None)):
        queue(tool, **base, message_ids=ids, request_id=request_id, **({} if caption is None else {"caption": caption}))
    drain(value)
    assert wire.sent("copyMessage") == [
        {"chat_id": DM, "from_chat_id": "-200", "message_id": 11},
        {"chat_id": DM, "from_chat_id": "-200", "message_id": 11, "caption": ""},
        {"chat_id": DM, "from_chat_id": "-200", "message_id": 11, "caption": "New words"}]
    assert wire.sent("copyMessages") == [
        {"chat_id": DM, "from_chat_id": "-200", "message_ids": [12, 13], "remove_caption": True},
        {"chat_id": DM, "from_chat_id": "-200", "message_ids": [12, 13]}]
    assert not wire.sent("forwardMessage") and not wire.sent("forwardMessages")
    assert value.store.delivery_receipt("telegram-forward:replace")["provider_receipt"]["caption"] == {
        "action": "replace", "text": "New words"}
    first_parts = {report["delivery_id"]: report for report in reports(value) if report["part_id"] == "0"}
    for report in first_parts.values():
        valid_receipt(report)
    assert first_parts["telegram-forward:replace"]["text"] == "New words"  # the bot's own words, and only those
    assert first_parts["telegram-forward:keep"]["text"] == "" and first_parts["telegram-forward:remove"]["text"] == ""
    assert first_parts["telegram-forward:keep"]["message"]["mode"] == "copy"
    # A copy's answer names only its id: the caption action is said, never the caption Telegram held before.
    assert first_parts["telegram-forward:remove"]["message"] == {"kind": "forward", "mode": "copy", "message_id": 901,
                                                                 "caption": {"action": "remove"}}
    assert first_parts["telegram-forward:replace"]["message"]["caption"] == {"action": "replace"}
    assert "old words" not in json.dumps(first_parts) and '"first"' not in json.dumps(first_parts)


@pytest.mark.parametrize("telegram_said,state", [(403, "failed"), (TimeoutError("lost"), "uncertain")],
                         ids=["failed", "uncertain"])
@pytest.mark.parametrize("caption,words", [("New words", "New words"), ("", ""), (None, "")],
                         ids=["replaced", "removed", "kept"])
def test_a_copy_that_did_not_arrive_reports_its_new_caption_and_no_words_of_others(tmp_path, caption, words,
                                                                                  telegram_said, state):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, video(20, 11, caption="old words"))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", mode="copy", message_ids=[11],
          request_id="r", **({} if caption is None else {"caption": caption}))
    wire.answer("copyMessage", telegram_said)
    drain(value)
    (report,) = reports(value)
    valid_receipt(report)
    assert (report["state"], report["text"], report["format"]) == (state, words, "plain" if words else "")
    assert "old words" not in json.dumps(report)


# -- The source changing --------------------------------------------------------------------------------------------

def test_a_newer_description_after_queueing_ends_the_repost_unsent(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7, text="first words"))
    tool = forward_tool(tmp_path)
    queue(tool, account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="old")
    heard(value.store, said(21, 7, text="second words", edited=True))
    drain(value)
    assert not wire.sent("forwardMessage")
    receipt = value.store.delivery_receipt("telegram-forward:old")
    assert receipt["state"] == "failed" and "source_changed" in receipt["error"]
    fresh = tool(account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="new")
    assert fresh["retry_arguments"]["source"]["messages"][0]["text"] == "second words"


@pytest.mark.parametrize("change", ["same", "user", "position", "username"])
def test_article_mentions_bind_the_repost_without_exposing_hidden_ids(tmp_path, change):
    def names(user=777101, second=False, username="first_bot"):
        named = {"type": "text_mention", "text": "Alex", "user": {"id": user}}
        pair = ["Alex", named] if second else [named, "Alex"]
        return {"blocks": [{"type": "paragraph", "text": [
            "🍝", *pair, {"type": "mention", "text": "Bot", "username": username}]}]}

    wire = Wire()
    value = worker(tmp_path, wire)
    receive_article(value, 20, 7, names(), edited=True)
    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": DM, "from_chat_id": "-200", "message_ids": [7]}
    (before,) = queue(tool, **call, request_id="old")["source"]["messages"]
    assert before["text"] == "🍝AlexAlexBot" and "mention_targets" not in before
    assert "777101" not in json.dumps({k: v for k, v in before.items() if k != "revision"})
    content = names(777102 if change == "user" else 777101, change == "position",
                    "other_bot" if change == "username" else "first_bot")
    receive_article(value, 21, 7, content, edited=True)
    drain(value)
    receipt = value.store.delivery_receipt("telegram-forward:old")
    if change == "same":
        assert len(wire.sent("forwardMessage")) == 1 and receipt["state"] == "delivered"
    else:
        assert not wire.sent("forwardMessage") and "source_changed" in receipt["error"]
        (after,) = tool(**call, request_id="new")["retry_arguments"]["source"]["messages"]
        assert after["revision"] != before["revision"]
        assert after == {**before, "revision": after["revision"]}


def test_an_article_href_edit_at_the_same_time_invalidates_a_queued_repost(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    receive_article(value, 20, 7, article(), edited=True)
    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": DM, "from_chat_id": "-200", "message_ids": [7]}
    (before,) = queue(tool, **call, request_id="before")["source"]["messages"]
    url = "https://example.invalid/same-label"
    receive_article(value, 21, 7, article(url), edited=True)
    drain(value)
    assert not wire.sent("forwardMessage")
    receipt = value.store.delivery_receipt("telegram-forward:before")
    assert receipt["state"] == "failed" and "source_changed" in receipt["error"]
    (after,) = tool(**call, request_id="after")["retry_arguments"]["source"]["messages"]
    assert after["revision"] != before["revision"]
    assert after == {**before, "revision": after["revision"], "entities": [{**before["entities"][0], "url": url}]}


def test_a_checkbox_edit_outside_the_article_layout_invalidates_a_queued_repost(tmp_path):
    def article_with_checklist(checked=False):
        items = [{"has_checkbox": True, "is_checked": checked and number == 40,
                  "blocks": [{"type": "paragraph", "text": f"Task {number}"}]} for number in range(1, 81)]
        return {"blocks": [{"type": "details", "summary": "Checklist", "blocks": [{"type": "list", "items": items}]}]}

    wire = Wire()
    value = worker(tmp_path, wire)
    receive_article(value, 20, 7, article_with_checklist(), edited=True)
    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": DM, "from_chat_id": "-200", "message_ids": [7]}
    (before,) = queue(tool, **call, request_id="before")["source"]["messages"]
    receive_article(value, 21, 7, article_with_checklist(True), edited=True)
    drain(value)
    assert not wire.sent("forwardMessage")
    receipt = value.store.delivery_receipt("telegram-forward:before")
    assert receipt["state"] == "failed" and "source_changed" in receipt["error"]
    (after,) = tool(**call, request_id="after")["retry_arguments"]["source"]["messages"]
    assert after["text"] == before["text"] and after["edited_at"] == before["edited_at"]
    assert after["revision"] != before["revision"]


@pytest.mark.parametrize("own_post", [True, False], ids=["own", "received"])
def test_filtered_channel_edit_invalidates_the_repost_source_without_changing_authorship(tmp_path, own_post):
    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL}
    original = "Original publication"
    if own_post:
        wire.answer("sendMessage", {**post, "text": original})
        assert send_tool(tmp_path)(chat_id=channel_id, text=original, request_id="own")["ok"]
        drain(value)
    else:
        heard(value.store, {"update_id": 19, "channel_post": {**post, "text": original}})
    author = value.store.message_author(BOT, channel_id, 7)
    assert author is not None and author[1] is own_post
    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": DM, "from_chat_id": channel_id, "message_ids": [7]}
    queued = queue(tool, **call, request_id="before-edit")
    (shown,) = queued["source"]["messages"]
    assert shown["text"] == original and bool(shown["sender"].get("self")) is own_post

    (tmp_path / "settings.json").write_text(json.dumps({"sender_filter_mode": "allowlist",
                                                        "allowed_sender_ids": ["55"]}), encoding="utf-8")
    edited = {**post, "edit_date": 1_700_000_100, "text": "Words from another admin",
              "author_signature": "Another admin"}
    value._commit_raw_update({"update_id": 20, "edited_channel_post": edited}, account=BOT,
                             username="presence_bot", download_limit=20 * 1024**2, group_only=False)
    assert value.store.telegram_offset() == 21
    assert value.store.inbox_event(f"telegram:{BOT}:20") is None
    assert value.store.message_author(BOT, channel_id, 7) == author
    with sqlite3.connect(value.store.path) as db:
        # Our own receipt's words survive. Neither description is safe to repost now.
        row = db.execute("SELECT text, source_json FROM telegram_messages "
                         "WHERE account_id=? AND chat_id=? AND message_id=?", (BOT, channel_id, 7)).fetchone()
        assert row[0] == (original if own_post else "")
        assert edited["text"] not in row[1] and original not in row[1]
    assert value.store.forward_sources(BOT, channel_id, [7])[7]["snapshot"] is None
    assert tool(**call, request_id="after-edit")["code"] == "source_unknown"
    drain(value)
    receipt = value.store.delivery_receipt("telegram-forward:before-edit")
    assert receipt["state"] == "failed" and "source_unknown" in receipt["error"]
    assert not wire.sent("forwardMessage")


@pytest.mark.parametrize("when", ["unchanged", "worker-wait", "reading-origin"])
def test_repost_checks_revision_after_http_worker_wait(tmp_path, monkeypatch, when):
    value = worker(tmp_path, Wire())
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL,
            "text": "Original publication"}
    heard(value.store, {"update_id": 19, "channel_post": post})
    allow_individual_senders(tmp_path)
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id=channel_id, message_ids=[7],
          mode="copy", request_id="independent")
    delivery_id = "telegram-forward:independent"
    assert not value.store.outbox_payload(delivery_id).get(senders.ANSWERS)
    if when == "reading-origin":
        # Same copy, but queued as a reply to the listed person in the retained turn.
        source = said(18, 8)
        source["message"]["from"] = {**ANN, "is_bot": False}
        value._commit_raw_update(source, account=BOT, username="presence_bot", download_limit=20 * 1024**2,
                                 group_only=False)
        with sqlite3.connect(value.store.path) as db:
            db.execute("UPDATE outbox SET payload_json=json_set(payload_json,?,?) WHERE delivery_id=?",
                       ("$." + senders.ANSWERS, f"telegram:{BOT}:18", delivery_id))

    def receive():
        if when == "worker-wait":
            receive_filtered_channel_edit(value, post, text="New edition")
            assert value.store.forward_sources(BOT, channel_id, [7])[7]["snapshot"] is None
        elif when == "reading-origin":
            retained = value._retained_event

            def read_origin(event_id):
                event = retained(event_id)
                assert event and event_id == f"telegram:{BOT}:18"
                receive_filtered_channel_edit(value, post, text="New edition")
                return event

            monkeypatch.setattr(value, "_retained_event", read_origin)

    requests = process_at_http_worker(value, monkeypatch, "copyMessage", during_wait=receive, result={"message_id": 8})
    receipt = value.store.delivery_receipt(delivery_id)
    if when != "unchanged":
        assert value.store.telegram_offset() == 21
        assert requests == []
        assert receipt["state"] == "failed" and not receipt["provider_receipt"]
        assert CALL_STARTED not in value.store.outbox_payload(delivery_id)
    else:
        assert requests == [("copyMessage", {"chat_id": DM, "from_chat_id": channel_id, "message_id": 7})]
        assert receipt["state"] == "delivered"


@pytest.mark.parametrize("where", ["place", "source"])
def test_repost_waits_when_local_config_changes_during_async_dispatch_checks(tmp_path, monkeypatch, where):
    wire = Wire()
    value = worker(tmp_path, wire)
    heard(value.store, said(20, 7))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7],
          mode="copy", request_id="config")
    token = "fake-token"
    monkeypatch.setattr(value, "token_provider", lambda: token)
    target, name = ((value.submitter, "place_hold") if where == "place" else (value, "_recheck_repost"))
    original = getattr(target, name)

    async def change_during_check(*args, **kwargs):
        nonlocal token
        await asyncio.sleep(0)
        token = ""
        return await original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(target, name, change_during_check)
        assert asyncio.run(value.process_one_outbox())
    key = "telegram-forward:config"
    assert not wire.calls and CALL_STARTED not in value.store.outbox_payload(key)
    receipt = value.store.delivery_receipt(key)
    assert receipt["state"] == "held" and receipt["attempts"] == 0
    token = "fake-token"
    drain(value)
    assert wire.sent("copyMessage") == [{"chat_id": DM, "from_chat_id": "-200", "message_id": 7}]
    assert value.store.delivery_receipt(key)["state"] == "delivered"


def test_a_delayed_filtered_channel_edit_does_not_clear_a_newer_source(tmp_path):
    value = worker(tmp_path, Wire())
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL}
    heard(value.store, {"update_id": 20, "edited_channel_post": {
        **post, "edit_date": post["date"] + 2, "text": "Current publication"}})
    (tmp_path / "settings.json").write_text(json.dumps({"sender_filter_mode": "allowlist",
                                                        "allowed_sender_ids": ["55"]}), encoding="utf-8")
    value._commit_raw_update({"update_id": 21, "edited_channel_post": {
        **post, "edit_date": post["date"] + 1, "text": "Old edit arrives late"}},
        account=BOT, username="presence_bot", download_limit=20 * 1024**2, group_only=False)
    assert value.store.telegram_offset() == 22
    assert value.store.inbox_event(f"telegram:{BOT}:21") is None
    current = forward_tool(tmp_path)(account_id=BOT, chat_id=DM, from_chat_id=channel_id,
                                     message_ids=[7], request_id="current")
    assert current["retry_arguments"]["source"]["messages"][0]["text"] == "Current publication"


@pytest.mark.parametrize("seen_original", [False, True], ids=["edit-first", "retained-original"])
def test_delayed_send_receipt_preserves_delivery_without_restoring_invalidated_words(tmp_path, monkeypatch,
                                                                                     seen_original):
    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL,
            "text": "Original publication"}
    if seen_original:
        heard(value.store, {"update_id": 19, "channel_post": post})
        assert value.store.forward_sources(BOT, channel_id, [7])[7]["snapshot"]["text"] == post["text"]
    wire.answer("sendMessage", post)
    answer = wire._answer

    def arrive_late(method, fields):
        result = answer(method, fields)
        if method == "sendMessage":
            (tmp_path / "settings.json").write_text(json.dumps({"sender_filter_mode": "allowlist",
                                                                "allowed_sender_ids": ["55"]}), encoding="utf-8")
            value._commit_raw_update({"update_id": 20, "edited_channel_post": {
                **post, "edit_date": post["date"] + 1, "text": "Filtered newer edition"}},
                account=BOT, username="presence_bot", download_limit=20 * 1024**2, group_only=False)
            assert value.store.telegram_offset() == 21
            assert value.store.inbox_event(f"telegram:{BOT}:20") is None
            record = value.store.forward_sources(BOT, channel_id, [7])[7]
            assert record is None or record["snapshot"] is None
        return result

    monkeypatch.setattr(wire, "_answer", arrive_late)
    assert send_tool(tmp_path)(chat_id=channel_id, text=post["text"], request_id="delayed")["state"] == "queued"
    drain(value)
    assert len(wire.sent("sendMessage")) == 1
    assert own_id(value.store, "telegram-send:delayed") == 7
    assert value.store.delivery_receipt("telegram-send:delayed")["state"] == "delivered"
    assert value.store.message_author(BOT, channel_id, 7)[1] is True
    assert forward_tool(tmp_path)(account_id=BOT, chat_id=DM, from_chat_id=channel_id,
                                  message_ids=[7], request_id="repeat")["code"] == "source_unknown"


def test_the_bots_own_edit_holds_a_repost_until_its_confirmed_result_is_recorded(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    assert send_tool(tmp_path)(chat_id=DM, text="draft words", markdown=False, request_id="own")["ok"]
    drain(value)
    own = own_id(value.store, "telegram-send:own")
    edit = make_operation_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)), lambda: BOT)
    assert edit(method="editMessageText", chat_id=DM, message_id=own, text="final words", request_id="e")["ok"]

    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": "-200", "from_chat_id": DM, "message_ids": [own], "request_id": "f"}
    assert tool(**call)["code"] == "source_changing"
    drain(value)
    retry = tool(**call)["retry_arguments"]
    (shown,) = retry["source"]["messages"]
    assert (shown["text"], shown["known_as"]) == ("final words", "edited_by_this_bot")
    assert tool(**retry)["state"] == "queued"
    drain(value)
    assert wire.sent("forwardMessage") == [{"chat_id": "-200", "from_chat_id": DM, "message_id": own}]


def test_an_edit_that_ended_without_a_recorded_result_leaves_the_content_unknown(tmp_path):
    value = worker(tmp_path, Wire())
    assert send_tool(tmp_path)(chat_id=DM, text="draft words", markdown=False, request_id="own")["ok"]
    drain(value)
    own = own_id(value.store, "telegram-send:own")
    edit = make_operation_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)), lambda: BOT)
    assert edit(method="editMessageText", chat_id=DM, message_id=own, text="final words", request_id="e")["ok"]
    with sqlite3.connect(tmp_path / "custody.sqlite3") as db:  # as an earlier version confirms an edit
        db.execute("UPDATE outbox SET state='delivered', delivered_at=? WHERE delivery_id='telegram-operation:e'",
                   (2_000_000_000.0,))
    answer = forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[own],
                                    request_id="f")
    assert answer["code"] == "source_content_unknown"


@pytest.mark.parametrize("again,code", [(400, "source_content_unknown"), (None, "canonical_content_required")])
def test_the_separate_bots_edit_is_journaled_so_a_lost_answer_leaves_the_content_unknown(tmp_path, again, code):
    wire = Wire()
    value = worker(tmp_path, wire)
    assert send_tool(tmp_path)(chat_id=DM, text="draft words", markdown=False, request_id="own")["ok"]
    drain(value)
    own = own_id(value.store, "telegram-send:own")
    edit = make_operation_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)), lambda: BOT)
    assert edit(method="editMessageText", chat_id=DM, message_id=own, text="final words", request_id="e")["ok"]
    wire.answer("editMessageText", Crash())  # Telegram may have applied it; the process ends before the answer
    with pytest.raises(Crash):
        asyncio.run(value.process_one_outbox())
    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": "-200", "from_chat_id": DM, "message_ids": [own], "request_id": "f"}
    assert tool(**call)["code"] == "source_changing"
    if again:
        wire.answer("editMessageText", *[again] * 4)  # sent again, the same edit is refused: it changes nothing
    drain(restart(tmp_path, wire))
    answer = tool(**call)
    assert answer["code"] == code
    if code == "canonical_content_required":  # Telegram's whole edited Message records the description again
        assert answer["retry_arguments"]["source"]["messages"][0]["text"] == "final words"


def test_a_delayed_update_of_an_earlier_edit_does_not_replace_a_newer_description(tmp_path):
    value = worker(tmp_path, Wire())
    older = said(22, 7, text="first edit", edited=True)
    older["edited_message"]["edit_date"] = 1_700_000_050
    heard(value.store, said(20, 7, text="first words"), said(21, 7, text="second words", edited=True), older)
    assert value.store.forward_sources(BOT, "-200", [7])[7]["snapshot"]["text"] == "second words"


@pytest.mark.parametrize("own_post", [False, True])
def test_channel_edits_are_checked_without_guessing_authorship_or_using_arrival_time(tmp_path, own_post):
    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL}
    if own_post:
        wire.answer("sendMessage", {**post, "text": "Published by the bot"})
        assert send_tool(tmp_path)(chat_id=channel_id, text="Published by the bot", request_id="own")["ok"]
        drain(value)
    heard(value.store, {"update_id": 20, "edited_channel_post":
                         {**post, "edit_date": 1_700_000_100, "text": "Reading list"}})
    edit = make_operation_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)), lambda: BOT)
    tool = forward_tool(tmp_path)
    call = {"account_id": BOT, "chat_id": DM, "from_chat_id": channel_id, "message_ids": [7], "request_id": "repost"}
    initial = tool(**call)["retry_arguments"]["source"]["messages"][0]
    assert initial["sender"]["is_chat"] and bool(initial["sender"].get("self")) == own_post

    assert edit(method="editMessageText", chat_id=channel_id, message_id=7,
                text="Updated list", request_id="edit")["ok"]
    assert tool(**call)["code"] == "source_changing"
    wire.answer("editMessageText", TelegramApiError("editMessageText", "test response incomplete"))
    drain(value)
    assert value.store.delivery_receipt("telegram-operation:edit")["state"] == "uncertain"
    heard(value.store, {"update_id": 21, "edited_channel_post":
                         {**post, "edit_date": 1_700_000_101, "text": "A late observation"}})
    assert tool(**call)["code"] == "source_content_unknown"

    assert edit(method="editMessageText", chat_id=channel_id, message_id=7,
                text="Final list", request_id="confirmed-edit")["ok"]
    wire.answer("editMessageText", {**post, "edit_date": 1_700_000_102, "text": "Final list"})
    drain(value)
    fresh = tool(**call)["retry_arguments"]
    (shown,) = fresh["source"]["messages"]
    assert shown["text"] == "Final list" and shown["sender"] == initial["sender"]
    assert tool(**fresh)["state"] == "queued"
    drain(value)
    assert wire.sent("forwardMessage") == [{"chat_id": DM, "from_chat_id": channel_id, "message_id": 7}]


def test_a_live_location_moving_records_its_new_description_and_wakes_no_one(tmp_path):
    value = worker(tmp_path, Wire())
    body = {"message_id": 70, "date": 1_700_000_000, "chat": GROUP, "from": ANN,
            "location": {"latitude": 1.5, "longitude": 2.5, "live_period": 600}}
    heard(value.store, {"update_id": 30, "message": body})
    before = value.store.forward_sources(BOT, "-200", [70])[70]["snapshot"]
    moved = {**body, "edit_date": 1_700_000_060, "location": {"latitude": 1.75, "longitude": 2.5, "live_period": 600}}
    value._commit_raw_update({"update_id": 31, "edited_message": moved}, account=BOT, username="presence_bot",
                             download_limit=20 * 1024 * 1024, group_only=False)
    after = value.store.forward_sources(BOT, "-200", [70])[70]["snapshot"]
    assert after != before and "1.75" in json.dumps(after) and after["edited_at"]
    with sqlite3.connect(tmp_path / "custody.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == 1  # the move queued nothing
        assert db.execute("SELECT value FROM metadata WHERE key='telegram_offset'").fetchone()[0] == "32"


@pytest.mark.parametrize("chat,topic,edit_at", [(CHANNEL, None, 1_700_000_100), (CHANNEL, None, 1_700_000_000),
                                               (FORUM, 21, 1_700_000_100)])
def test_full_edit_before_the_original_records_content_author_and_topic(tmp_path, chat, topic, edit_at):
    wire = Wire()
    value = worker(tmp_path, wire)
    chat_id = str(chat["id"])
    original = {"message_id": 7, "date": 1_700_000_000, "chat": chat, "text": "Draft programme",
                **({"sender_chat": chat} if chat == CHANNEL else {"from": ANN}),
                **({"is_topic_message": True, "message_thread_id": topic} if topic else {})}
    # The channel's sender remains the channel even though an administrator bot performed the edit.
    edited = {**original, "text": "Final programme", "edit_date": edit_at}
    edit = make_operation_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)), lambda: BOT)
    assert edit(method="editMessageText", chat_id=chat_id, message_id=7, text=edited["text"],
                request_id="edit-first")["ok"]
    assert value.store.forward_sources(BOT, chat_id, [7])[7] is None
    wire.answer("editMessageText", edited)
    drain(value)
    assert value.store.outbox_payload("telegram-operation:edit-first")[forwarding.EDIT_REFRESHED] is True
    current = value.store.forward_sources(BOT, chat_id, [7])[7]
    assert (current["topic_id"], current["edits"]) == (str(topic or ""), "settled")
    assert current["snapshot"]["sender"]["id"] == str(chat["id"] if chat == CHANNEL else ANN["id"])
    assert "self" not in current["snapshot"]["sender"] and current["snapshot"]["edited_at"]
    heard(value.store, {"update_id": 20, "channel_post" if chat == CHANNEL else "message": original})
    call = queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id=chat_id, from_topic_id=topic,
                 message_ids=[7], request_id="repost")
    assert call["source"]["messages"][0]["text"] == "Final programme"
    drain(value)
    assert wire.sent("forwardMessage") == [{"chat_id": DM, "from_chat_id": chat_id, "message_id": 7}]


@pytest.mark.parametrize("indication", ["attempt_account", "legacy_report", "no_account"])
def test_a_lost_private_edit_only_scopes_to_its_bot_when_known(tmp_path, indication):
    wire = Wire()
    value = worker(tmp_path, wire)
    chat = {"id": int(DM), "type": "private"}
    incoming = said(20, 7, chat=chat, text="Original message")
    heard(value.store, incoming)
    payload = {"kind": "operation", "method": "editMessageText", "chat_id": DM,
               "parameters": {"chat_id": DM, "message_id": 7, "text": "Replacement"},
               "_reporting": {"version": 1 if indication != "attempt_account" else 0}}
    edit_id = "telegram-operation:private-edit"
    assert value.store.enqueue_outbox(edit_id, payload)
    wire.answer("editMessageText", TelegramApiError("editMessageText", "test response incomplete"))
    drain(value)
    assert value.store.delivery_receipt(edit_id)["state"] == "uncertain"
    assert value.store.delivery_receipt(edit_id)["account_id"] == BOT
    if indication != "attempt_account":
        # Upgrade an unpinned terminal row without the new attempt stamp, with or without an earlier report.
        with sqlite3.connect(value.store.path) as db:
            paths = [f"$.{forwarding.EDIT_ACCOUNT}"]
            if indication == "no_account":
                paths.append("$._reporting.account_id")
                db.execute("UPDATE outbox SET reports_json='[]' WHERE delivery_id=?", (edit_id,))
            db.execute(f"UPDATE outbox SET payload_json=json_remove(payload_json,{','.join('?' * len(paths))}) "
                       "WHERE delivery_id=?", (*paths, edit_id))
    incoming = said(21, 7, chat=chat, text="New bot's message")
    event = parse_telegram_update(incoming, bot_account_id="19", places=True)
    assert event is not None
    value.store.commit_update(21, event)
    assert value.store.forward_sources(BOT, DM, [7])[7]["edits"] == "unknown"
    call = {"account_id": "19", "chat_id": "-200", "from_chat_id": DM, "message_ids": [7], "request_id": "new"}
    answer = forward_tool(tmp_path, account="19")(**call)
    assert answer["code"] == ("source_content_unknown" if indication == "no_account" else "canonical_content_required")
    if indication != "no_account":
        assert answer["retry_arguments"]["source"]["messages"][0]["text"] == "New bot's message"


def test_a_private_edit_with_an_open_attempt_is_not_retargeted_after_bot_rotation(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    payload = {"kind": "operation", "method": "editMessageText", "chat_id": DM,
               "parameters": {"chat_id": DM, "message_id": 7, "text": "Replacement"},
               "_reporting": {"version": 0}}
    edit_id = "telegram-operation:interrupted"
    assert value.store.enqueue_outbox(edit_id, payload)
    wire.answer("editMessageText", Crash())
    with pytest.raises(Crash):
        asyncio.run(value.process_one_outbox())
    assert value.store.outbox_payload(edit_id)[forwarding.EDIT_ACCOUNT] == BOT
    old_wire = wire
    wire = Wire()
    rotated = restart(tmp_path, wire)
    rotated._bot_id = "19"
    drain(rotated)
    assert len(old_wire.sent("editMessageText")) == 1 and not wire.sent("editMessageText")
    receipt = rotated.store.delivery_receipt(edit_id)
    assert (receipt["state"], receipt["account_id"]) == ("uncertain", BOT)


@pytest.mark.parametrize("prior", ["legacy_unknown", "legacy_old_bot", "legacy_same_bot", "current_unsent"])
@pytest.mark.parametrize("client_unavailable", [False, True])
def test_private_edit_outbox_recovery_keeps_the_previous_bot_or_uncertainty(tmp_path, prior, client_unavailable):
    wire = Wire()
    value = worker(tmp_path, wire)
    reporting = {"version": 0} if prior == "legacy_unknown" else {"version": 1}
    if prior in {"legacy_old_bot", "legacy_same_bot"}:
        reporting["account_id"] = "19" if prior == "legacy_old_bot" else BOT
    payload = {"kind": "operation", "method": "editMessageText", "chat_id": DM,
               "parameters": {"chat_id": DM, "message_id": 7, "text": "Replacement"},
               "_reporting": reporting}
    edit_id = "telegram-operation:upgrade-edit"
    assert value.store.enqueue_outbox(edit_id, payload)
    if prior == "current_unsent":
        # This version claimed the row but did not get as far as the pre-call checkpoint.
        assert value.store.claim_outbox() is not None
    else:
        # 0.14.1 claimed the row and checkpointed reporting before the call, but saved no answer or started marker.
        with sqlite3.connect(value.store.path) as db:
            db.execute("UPDATE outbox SET state='leased', attempts=1 WHERE delivery_id=?", (edit_id,))
    value = restart(tmp_path, wire)
    if client_unavailable:
        value.token_provider = lambda: ""
        assert asyncio.run(value.process_one_outbox())
        assert not wire.sent("editMessageText")
        value = restart(tmp_path, wire)
    drain(value)
    receipt = value.store.delivery_receipt(edit_id)
    if prior in {"legacy_same_bot", "current_unsent"}:
        assert wire.sent("editMessageText") == [payload["parameters"]]
        assert (receipt["state"], receipt["account_id"]) == ("delivered", BOT)
    else:
        assert not wire.sent("editMessageText")
        assert receipt["state"] == "uncertain"
        assert receipt.get("account_id") == ("19" if prior == "legacy_old_bot" else None)


@pytest.mark.parametrize("attempts,stamp,pin,reporting,expected", [
    (1, 0, "", 1, "delivered"),      # One old attempt is proved unsent.
    (2, 0, "", 1, "uncertain"),      # The last error cannot answer for the older attempt.
    (2, 0, BOT, 1, "delivered"),     # Both attempts were for the same pinned bot.
    (2, 0, "19", 1, "uncertain"),   # A possibly applied edit cannot move to the current bot.
    (2, 1, "", 1, "delivered"),      # One modern unsent claim plus one proved-unsent old claim.
    (2, 0, "", -1, "delivered"),     # Neither attempt could send before resolving reporting.
])
def test_private_edit_recovery_counts_unmarked_attempts(tmp_path, attempts, stamp, pin, reporting, expected):
    wire = Wire()
    value = worker(tmp_path, wire)
    edit_id = "telegram-operation:legacy-retries"
    payload = {"kind": "operation", "method": "editMessageText", "chat_id": DM,
               "parameters": {"chat_id": DM, "message_id": 7, "text": "Replacement"},
               "_reporting": {"version": reporting, **({"account_id": pin or BOT} if reporting == 1 else {})}}
    if pin:
        payload["account_id"] = pin
    if stamp:
        payload["_attempts_marked"] = stamp
    assert value.store.enqueue_outbox(edit_id, payload)
    with sqlite3.connect(value.store.path) as db:
        db.execute("UPDATE outbox SET attempts=?, last_error=? WHERE delivery_id=?",
                   (attempts, "RuntimeError: telegram token is unavailable", edit_id))
    if expected == "uncertain" and not pin:
        chat = {"id": int(DM), "type": "private"}
        heard(value.store, said(20, 7, chat=chat))
        other = parse_telegram_update(said(21, 7, chat=chat), bot_account_id="19", places=True)
        assert other is not None
        value.store.commit_update(21, other)
        assert value.store.forward_sources("19", DM, [7])[7]["edits"] == "changing"

    value = restart(tmp_path, wire)
    if expected == "uncertain" and not pin:
        value.token_provider = lambda: ""
    assert asyncio.run(value.process_one_outbox())
    receipt = value.store.delivery_receipt(edit_id)
    assert receipt["state"] == expected
    if expected == "delivered":
        assert wire.sent("editMessageText") == [payload["parameters"]]
        assert receipt["account_id"] == BOT
    else:
        assert not wire.sent("editMessageText")
        assert receipt.get("account_id") == (pin or None)
        if not pin:
            assert not receipt["history_reports"]
            for account in (BOT, "19"):
                assert value.store.forward_sources(account, DM, [7])[7]["edits"] == "unknown"


def test_a_stored_private_edit_answer_settles_without_rebinding_reporting(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    edit_id = "telegram-operation:answered-legacy"
    reporting = {"version": 1, "account_id": "19"}
    parameters = {"chat_id": DM, "message_id": 7, "text": "Replacement"}
    result = {"message_id": 7}
    assert value.store.enqueue_outbox(edit_id, {"kind": "operation", "method": "editMessageText", "chat_id": DM,
                                               "parameters": parameters, "_reporting": reporting,
                                               "_operation_result": result})
    with sqlite3.connect(value.store.path) as db:
        db.execute("UPDATE outbox SET state='leased', attempts=2 WHERE delivery_id=?", (edit_id,))
    value = restart(tmp_path, wire)
    value.token_provider = lambda: ""
    assert asyncio.run(value.process_one_outbox())
    receipt = value.store.delivery_receipt(edit_id)
    assert receipt["state"] == "delivered" and receipt["provider_receipt"]["result"] == result
    assert "account_id" not in receipt and receipt["delivery_reporting"] == reporting
    assert not wire.calls


def test_an_edit_queued_after_a_repost_in_its_destination_waits_for_it(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    assert send_tool(tmp_path)(chat_id=DM, text="draft words", markdown=False, request_id="own")["ok"]
    drain(value)
    own = own_id(value.store, "telegram-send:own")
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id=DM, message_ids=[own], request_id="first")
    edit = make_operation_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)), lambda: BOT)
    assert edit(method="editMessageText", chat_id=DM, message_id=own, text="final words", request_id="later")["ok"]
    drain(value)
    assert [name for name, _ in wire.calls if name != "sendMessage"] == ["forwardMessage", "editMessageText"]
    assert value.store.delivery_receipt("telegram-forward:first")["state"] == "delivered"
    assert value.store.delivery_receipt("telegram-operation:later")["state"] == "delivered"


def test_the_owner_bots_store_keeps_no_descriptions(tmp_path):
    store = CustodyStore(tmp_path / "owner" / "custody.sqlite3", owner_bot=True)
    heard(store, said(20, 7))
    payload = {"kind": "message", "chat_id": DM, "text": "hi"}
    assert store.enqueue_outbox("telegram-send:x", payload)
    store.checkpoint_outbox("telegram-send:x", payload, sent=(BOT, DM, 900, "", 0, BOT, "", 1, "hi", "",
                                                               forwarding.snapshot_json({"v": 1}), 1.0))
    records = store.forward_sources(BOT, "-200", [7])
    assert records[7]["snapshot"] is None and store.forward_sources(BOT, DM, [900])[900]["snapshot"] is None
    store.close()


# -- Earlier custody files and transports ---------------------------------------------------------------------------

def test_a_custody_file_from_0_14_gains_the_description_columns_and_keeps_its_rows(tmp_path):
    path = tmp_path / "custody.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE telegram_messages(
            account_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id INTEGER NOT NULL,
            topic_id TEXT NOT NULL DEFAULT '', chat_forum INTEGER, author_id TEXT NOT NULL DEFAULT '',
            author_name TEXT NOT NULL DEFAULT '', is_self INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL DEFAULT '',
            media_group_id TEXT NOT NULL DEFAULT '', PRIMARY KEY(account_id, chat_id, message_id))""")
        db.execute("INSERT INTO telegram_messages VALUES ('9', '-200', 7, '', 0, '55', 'Ann Lee', 0, 'old words', '')")
    store = CustodyStore.shared(path)
    assert store.reaction_target(BOT, "-200", 7)["retained"]
    assert store.forward_sources(BOT, "-200", [7])[7]["snapshot"] is None
    answer = forward_tool(tmp_path)(account_id=BOT, chat_id=DM, from_chat_id="-200", message_ids=[7], request_id="x")
    assert answer["code"] == "source_unknown"
    heard(store, said(20, 7, text="old words", edited=True))  # seen again by this version
    assert store.forward_sources(BOT, "-200", [7])[7]["snapshot"]["text"] == "old words"


def test_a_transport_that_cannot_read_an_answer_strictly_sends_nothing(tmp_path):
    class Loose:
        calls = []

        async def post_json(self, url, payload, timeout_sec):
            self.calls.append(url)
            return {"ok": True, "result": {"message_id": 1}}

    with pytest.raises(TelegramRequestNotSent):
        asyncio.run(TelegramClient("t", transport=Loose()).repost("forwardMessage", {"chat_id": "1"}))
    with pytest.raises(ValueError):
        asyncio.run(TelegramClient("t", transport=Wire()).repost("sendMessage", {"chat_id": "1"}))
    assert Loose.calls == []


def test_the_manifest_declares_the_repost_as_a_message_that_reads_its_source(tmp_path):
    import yaml
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text(encoding="utf-8")
    front = yaml.safe_load(text.split("---")[1])
    assert front["plugin_api"] == "2.5"
    row = next(row for row in front["tools"] if row["name"] == "telegram_forward")
    assert (row["effect"], row["target"], row["conversation"], row["thread"]) == (
        "message", ["account_id", "chat_id"], "chat_id", "topic_id")
    assert row["touches"] == [{"conversation": "from_chat_id", "account": "account_id", "thread": "from_topic_id",
                               "effect": "read"}]
    assert "owner_dm" not in row and "text" not in row  # no plain-text shortcut; the Host sees the whole call
    receipt_row = next(row for row in front["tools"] if row["name"] == "telegram_receipt")
    assert receipt_row["effect"] == "read"
    assert json.loads(json.dumps(forwarding.MODES)) == ["forward", "copy"]
