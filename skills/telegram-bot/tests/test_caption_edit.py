"""Caption edits (0.15.1) through the real tool, custody, runtime worker and Bot API client.

Telegram and the Host are fakes (test_forward's wire); every chat, person, word and file is synthetic, and nothing leaves
the process.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_forward import (
    BOT, BOT_USER, CHANNEL, DM, FORUM, Wire, allow_individual_senders, drain, forward_tool, heard, own_id,
    process_at_http_worker, queue, receive_filtered_channel_edit, reports, said, video, worker,
)
from test_formatted_delivery import send_tool
from test_reactions import valid_receipt
from telegram_bot import forwarding, senders
from telegram_bot.api import TelegramApiError
from telegram_bot.custody import CALL_STARTED
from telegram_bot.tools import make_operation_tool, make_receipt_tool


def edit_tool(path, account=BOT, owner=""):
    return make_operation_tool(SimpleNamespace(get_state_dir=lambda: str(path)), lambda: account,
                               owner_account=lambda: owner)


def own_video(path, value, *, chat=DM, request="own", caption="", topic=None):
    clip = Path(path) / "work" / f"{request}.mp4"
    clip.parent.mkdir(exist_ok=True)
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"synthetic" * 64)
    extra = {"topic_id": str(topic)} if topic else {}
    assert send_tool(path)(chat_id=chat, kind="video", file_path=str(clip), request_id=request,
                           **({"caption": caption} if caption else {}), **extra)["ok"]
    drain(value)
    return own_id(value.store, f"telegram-send:{request}")


def call(message, **more):
    return {"method": "editMessageCaption", "account_id": BOT, "chat_id": DM, "message_id": message,
            "request_id": "cap", **more}


def rows(path):
    with sqlite3.connect(Path(path) / "custody.sqlite3") as db:
        return db.execute("SELECT delivery_id FROM outbox WHERE delivery_id LIKE 'telegram-operation:%'").fetchall()


# -- The edit itself ------------------------------------------------------------------------------------------------

def test_the_bots_own_video_gets_a_new_caption_in_place_and_the_repost_record_follows(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="first caption")
    edit = edit_tool(tmp_path)

    answer = edit(**call(message, text="**Final** caption & <tag>"))
    assert answer == {"ok": True, "state": "queued", "request_id": "cap", "method": "editMessageCaption",
                      "chat_id": DM, "message_id": message, "account_id": BOT, "previous_media": ["video"],
                      "previous_caption": "first caption"}
    # While it is queued a repost of that message is held, and nothing reached Telegram yet.
    assert forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[message],
                                  request_id="f")["code"] == "source_changing"
    assert not wire.sent("editMessageCaption")
    drain(value)

    # The rendered caption is what Telegram was asked, once, for exactly this message; nothing else was sent.
    assert wire.sent("editMessageCaption") == [
        {"chat_id": DM, "message_id": message, "caption": "<b>Final</b> caption &amp; &lt;tag&gt;", "parse_mode": "HTML"}]
    assert [name for name, _ in wire.calls if name.startswith("send")] == ["sendVideo"]
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "delivered" and receipt["account_id"] == BOT
    assert receipt["provider_receipt"]["result"]["message_id"] == message
    (report,) = reports(value)[-1:]
    valid_receipt(report)
    assert (report["text"], report["conversation_id"]) == ("", DM)
    assert report["message"]["method"] == "editMessageCaption"
    assert report["message"]["target_message_id"] == message
    assert (report["message"]["replacement_caption"], report["message"]["caption_cleared"]) == (
        "Final caption & <tag>", False)
    assert (report["message"]["previous_caption"], report["message"]["previous_media"]) == ("first caption", ["video"])
    # The recorded description is the edited one, so a repost shows the new caption, from the bot's own edit.
    again = forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[message],
                                   request_id="f2")
    (shown,) = again["retry_arguments"]["source"]["messages"]
    assert shown["known_as"] == "edited_by_this_bot" and shown["media"][0]["kind"] == "video"
    assert shown["text"] == "Final caption & <tag>"
    assert "confirmed_media_send" not in shown
    assert make_receipt_tool(SimpleNamespace(get_state_dir=lambda: str(tmp_path)))(
        request_id="cap", operation="operation")["state"] == "delivered"


def test_a_caption_is_removed_only_on_request_and_never_by_blank_text(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="old")
    edit = edit_tool(tmp_path)
    for more, code in (({"text": ""}, "caption_blank"), ({"text": "  \n"}, "caption_blank"), ({}, "caption_blank"),
                       ({"text": "x", "clear_caption": True}, "caption_clear_with_text")):
        assert edit(**call(message, **more))["code"] == code
    for blank in ("\x00", "[](https://example.com)", "```\n```", "```text\n   \n```", "**   **",
                  "\u200b", "\ufe0f", "[](https://example.org/__init__.py)"):
        assert edit(**call(message, text=blank))["code"] == "caption_blank"
    assert edit(**call(message, text="\x00", markdown=False))["code"] == "caption_blank"
    assert edit(**call(message, method="editMessageText", text="x", clear_caption=True))[
        "code"] == "clear_caption_requires_caption_edit"
    assert rows(tmp_path) == []
    assert edit(**call(message, clear_caption=True))["state"] == "queued"
    drain(value)
    assert wire.sent("editMessageCaption") == [{"chat_id": DM, "message_id": message, "caption": ""}]
    (report,) = reports(value)[-1:]
    assert (report["message"]["replacement_caption"], report["message"]["caption_cleared"]) == ("", True)
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "delivered"


def test_an_older_pending_edit_cannot_remove_a_caption_with_an_invisible_label(tmp_path, monkeypatch):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="old")
    with monkeypatch.context() as old:
        old.setattr("telegram_bot.tools.has_visible_text", lambda *_: True)
        assert edit_tool(tmp_path)(**call(message, text="[](https://example.org/__init__.py)"))["ok"]
    drain(value)
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "failed" and "caption is blank" in receipt["error"]
    assert not wire.sent("editMessageCaption")


@pytest.mark.parametrize("state", ["queued", "delivered", "uncertain"])
def test_repeat_of_an_old_invisible_caption_edit_keeps_its_receipt(tmp_path, monkeypatch, state):
    wire = Wire()
    value = worker(tmp_path, wire)
    args = call(own_video(tmp_path, value, caption="before"), text="\ufe0f")
    edit = edit_tool(tmp_path)
    with monkeypatch.context() as old:
        old.setattr("telegram_bot.tools.has_visible_text", lambda *_: True)
        old.setattr("telegram_bot.runtime.has_visible_text", lambda *_: True)
        assert edit(**args)["state"] == "queued"
        if state != "queued":
            if state == "uncertain":
                wire.answer("editMessageCaption", TimeoutError("answer lost"))
            drain(value)
    assert edit(**args)["state"] == "already_queued"
    assert edit(**{**args, "text": "\u200b"})["code"] == "request_id_conflict"
    assert edit(**{**args, "account_id": ""})["code"] == "canonical_account_required"
    assert edit(**{**args, "request_id": "new"})["code"] == "caption_blank"
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == ("pending" if state == "queued" else state)
    assert len(rows(tmp_path)) == 1 and len(wire.sent("editMessageCaption")) == int(state != "queued")


def test_literal_text_and_the_utf16_limit_follow_the_send_tools_rules(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    edit = edit_tool(tmp_path)
    assert edit(**call(message, text="a * b _ c", markdown=False))["state"] == "queued"
    drain(value)
    assert wire.sent("editMessageCaption")[0]["caption"] == "a * b _ c"
    assert "parse_mode" not in wire.sent("editMessageCaption")[0]
    # 513 astral characters are 1026 UTF-16 units: refused, never cut, nothing queued.
    long = edit(**call(message, request_id="long", text="😀" * 513))
    assert long["code"] == "caption_too_long" and "1024" in long["error"]
    assert edit(**call(message, request_id="fits", text="😀" * 512))["state"] == "queued"
    assert edit(**call(message, request_id="pm", text="x", parse_mode="HTML"))["code"] == "parse_mode_not_for_captions"
    assert [row[0] for row in rows(tmp_path)] == ["telegram-operation:cap", "telegram-operation:fits"]


# -- Who and what may be edited -------------------------------------------------------------------------------------

def test_only_media_this_bot_recorded_sending_is_edited(tmp_path):
    value = worker(tmp_path, Wire())
    assert send_tool(tmp_path)(chat_id=DM, text="plain words", markdown=False, request_id="t")["ok"]
    drain(value)
    own_text = own_id(value.store, "telegram-send:t")
    heard(value.store, video(20, 31, caption="theirs"), said(21, 32))
    # A repost's message is recorded as the bot's own, with Telegram's forward origin.
    from telegram_bot.runtime import _own_message
    repost = {"message_id": 77, "date": 1_800_000_000, "chat": {"id": -200, "type": "supergroup"},
              "forward_origin": {"type": "hidden_user", "sender_user_name": "Ann Lee", "date": 1},
              "video": {"file_id": "x", "file_unique_id": "ux", "file_size": 5}, "from": {"id": 9, "is_bot": True}}
    value.store.checkpoint_outbox("telegram-send:t", value.store.outbox_payload("telegram-send:t"),
                                  sent=_own_message(BOT, "-200", "", repost, "", known_as=forwarding.FORWARDED))
    edit = edit_tool(tmp_path)
    refused = {
        "message_not_recorded": call(999, chat_id="-200"),
        "not_own_message": call(31, chat_id="-200"),
        "no_media": call(own_text, text="x"),
        "forwarded_message": call(77, chat_id="-200", text="x"),
    }
    for code, arguments in refused.items():
        arguments = {"text": "x", **arguments}
        answer = edit(**arguments)
        assert answer["code"] == code and "Nothing was queued" in answer["error"], (code, answer)
    assert rows(tmp_path) == []


def test_old_own_rows_and_id_only_forwards_are_readable_but_cannot_be_edited(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="shown once")
    with sqlite3.connect(tmp_path / "custody.sqlite3") as db:  # as recorded before 0.15.0
        db.execute("UPDATE telegram_messages SET source_json='' WHERE message_id=?", (message,))
    heard(value.store, video(20, 31, album="two"), video(21, 32, album="two"))
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id="-200",
          message_ids=[31, 32], request_id="album")
    drain(value)
    receipt = value.store.delivery_receipt("telegram-forward:album")
    for target in (message, *(row["message_id"] for row in receipt["provider_receipt"]["messages"])):
        assert value.store.reaction_target(BOT, DM, target)["retained"]
        assert edit_tool(tmp_path)(**call(target, text="new"))["code"] == "caption_target_unknown"
    assert rows(tmp_path) == [] and not wire.sent("editMessageCaption")


def test_channel_update_after_id_only_copy_does_not_turn_it_into_a_confirmed_media_send(tmp_path):
    from test_forward import CHANNEL

    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    original = video(20, 31, caption="original")
    heard(value.store, original)
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=channel_id, from_chat_id="-200",
          message_ids=[31], mode="copy", request_id="copy")
    drain(value)
    target = own_id(value.store, "telegram-forward:copy")
    post = {**original["message"], "chat": CHANNEL, "sender_chat": CHANNEL, "message_id": target}
    post.pop("from")
    heard(value.store, {"update_id": 21, "channel_post": post})
    assert value.store.reaction_target(BOT, channel_id, target)["retained"]
    assert edit_tool(tmp_path)(**call(target, chat_id=channel_id, text="new"))["code"] == "caption_target_unknown"
    assert rows(tmp_path) == [] and not wire.sent("editMessageCaption")


def test_own_channel_media_edit_survives_updates_and_refreshes_the_repost_after_unknown(tmp_path):
    from test_forward import CHANNEL

    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL,
            "caption": "original", "video": video(1, 7)["message"]["video"]}
    wire.answer("sendVideo", post)
    message = own_video(tmp_path, value, chat=channel_id, caption="original")
    assert message == 7

    def retained_identity():
        with sqlite3.connect(value.store.path) as db:
            return db.execute("SELECT account_id, chat_id, message_id, topic_id, author_id, is_self "
                              "FROM telegram_messages").fetchall()

    original_identity = retained_identity()
    assert len(original_identity) == 1 and original_identity[0][:4] == (BOT, channel_id, message, "")
    assert original_identity[0][-1] == 1
    heard(value.store, {"update_id": 20, "edited_channel_post":
                        {**post, "edit_date": post["date"] + 1, "caption": "first observed edit"}})
    edit = edit_tool(tmp_path)
    wire.answer("editMessageCaption", TelegramApiError("editMessageCaption", "ConnectionResetError"))
    assert edit(**call(message, chat_id=channel_id, text="lost"))["previous_caption"] == "first observed edit"
    drain(value)
    heard(value.store, {"update_id": 21, "edited_channel_post":
                        {**post, "edit_date": post["date"] + 2, "caption": "later observation"}})
    repost = {"account_id": BOT, "chat_id": DM, "from_chat_id": channel_id, "message_ids": [message], "request_id": "f"}
    assert forward_tool(tmp_path)(**repost)["code"] == "source_content_unknown"

    wire.answer("editMessageCaption", {**post, "edit_date": post["date"] + 3, "caption": "confirmed"})
    assert edit(**call(message, chat_id=channel_id, request_id="confirm", text="confirmed"))["previous_caption_unknown"]
    drain(value)
    result = value.store.forward_sources(BOT, channel_id, [message])[message]
    assert result["edits"] == "settled"
    assert result["snapshot"]["text"] == "confirmed"
    assert result["snapshot"]["sender"] == {"id": channel_id, "is_chat": True, "name": CHANNEL["title"], "self": True}
    receipt = value.store.delivery_receipt("telegram-operation:confirm")
    assert receipt["state"] == "delivered" and receipt["provider_receipt"]["result"]["message_id"] == message
    empty_post = {**post, "edit_date": post["date"] + 4}
    del empty_post["caption"]
    wire.answer("editMessageCaption", empty_post)
    assert edit(**call(message, chat_id=channel_id, request_id="clear", clear_caption=True))["previous_caption"] == "confirmed"
    drain(value)
    cleared = value.store.delivery_receipt("telegram-operation:clear")
    assert cleared["state"] == "delivered"
    assert cleared["provider_receipt"]["result"]["message_id"] == message
    assert "caption" not in cleared["provider_receipt"]["result"]
    assert retained_identity() == original_identity
    snapshot = value.store.forward_sources(BOT, channel_id, [message])[message]["snapshot"]
    assert snapshot["text"] == "" and snapshot["sender"] == result["snapshot"]["sender"]
    assert [method for method, _ in wire.calls] == ["sendVideo"] + ["editMessageCaption"] * 3


def test_protected_media_remains_ineligible(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    wire.answer("sendVideo", {**wire._result("sendVideo", {"chat_id": DM}), "has_protected_content": True})
    message = own_video(tmp_path, value)
    assert edit_tool(tmp_path)(**call(message, text="new"))["code"] == "source_protected"
    assert rows(tmp_path) == [] and not wire.sent("editMessageCaption")


def test_the_owners_group_feed_bot_is_refused_because_its_relay_has_no_caption_call(tmp_path):
    value = worker(tmp_path, Wire())
    message = own_video(tmp_path, value)
    answer = edit_tool(tmp_path, owner="7")(**call(message, account_id="7", text="x"))
    assert answer["code"] == "owner_bot_cannot_edit_caption" and "Nothing was queued" in answer["error"]
    assert rows(tmp_path) == []
    assert "editMessageCaption" not in __import__("telegram_bot.owner_feed", fromlist=["x"])._RELAY_JSON_METHODS


def test_the_bot_and_the_forum_topic_must_be_the_recorded_ones(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    media = {"message_id": 7, "date": 1_800_000_000, "chat": FORUM, "from": BOT_USER,
             "video": video(1, 7)["message"]["video"], "is_topic_message": True, "message_thread_id": 5}
    wire.answer("sendVideo", media)
    message = own_video(tmp_path, value, chat="-100", request="topical", topic=5)
    edit = edit_tool(tmp_path)
    base = call(message, chat_id="-100", text="x")
    wrong_topic = edit(**base, topic_id=6)
    assert not wrong_topic["ok"] and "forum_topic_mismatch" in wrong_topic["error"] and "topic_id=5" in wrong_topic["error"]
    assert not edit(**base)["ok"]  # a forum message without its topic would be guarded as the whole chat
    # Omitting the bot queues nothing and says what to retry with; another bot is refused outright.
    first = edit(**{**base, "account_id": ""}, topic_id=5)
    assert first["status"] == "needs_arguments" and first["code"] == "canonical_account_required"
    assert first["retry_arguments"] == {"method": "editMessageCaption", "chat_id": "-100", "message_id": message,
                                        "account_id": BOT, "topic_id": 5, "request_id": "cap", "text": "x",
                                        "markdown": True}
    assert edit(**{**base, "account_id": "10"}, topic_id=5)["code"] == "unknown_account_id"
    assert rows(tmp_path) == []
    assert edit(**first["retry_arguments"])["state"] == "queued"
    repeat = edit(**{**first["retry_arguments"], "topic_id": 6})
    assert repeat["code"] == "request_id_conflict" and "previous_caption" not in repeat
    repeat = edit(**{**first["retry_arguments"], "account_id": ""})
    assert repeat["code"] == "canonical_account_required" and "previous_caption" not in repeat
    row = value.store.outbox_payload("telegram-operation:cap")
    assert (row["topic_id"], row["account_id"], row["chat_id"]) == (5, BOT, "-100")
    wire.answer("editMessageCaption", {**media, "caption": "x", "edit_date": media["date"] + 1})
    drain(value)
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "delivered"
    assert wire.sent("editMessageCaption") == [
        {"chat_id": "-100", "message_id": message, "caption": "x", "parse_mode": "HTML"}]
    target = value.store.caption_edit_target(BOT, "-100", message)
    assert target["own"] and target["topic_id"] == "5" and target["snapshot"]["sender"]["id"] == BOT
    report = reports(value)[-1]
    assert report["conversation_id"] == "-100" and report["thread_id"] == "5"


# -- Requests, pending edits and failures ---------------------------------------------------------------------------

@pytest.mark.parametrize("first_chat", [DM, f"0{DM}"], ids=["canonical", "padded"])
def test_the_same_request_is_answered_from_its_row_and_a_different_one_is_refused(tmp_path, first_chat):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    edit = edit_tool(tmp_path)
    first = call(message, chat_id=first_chat, text="one")
    assert edit(**first)["state"] == "queued"
    # Still queued: the retry is not refused as a second pending edit.
    again = edit(**first)
    assert again["state"] == "already_queued" and again["previous_media"] == ["video"]
    assert edit(**{**first, "text": "two"})["code"] == "request_id_conflict"
    other = edit(**call(message, text="two", request_id="other"))
    assert other["code"] == "edit_pending" and "Nothing was queued" in other["error"]
    assert value.store.outbox_request_record("telegram-operation:other") is None
    drain(value)
    assert edit(**first)["state"] == "already_queued"
    assert len(wire.sent("editMessageCaption")) == 1
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "delivered"
    other = edit(**call(message, text="two", request_id="other"))
    assert other["state"] == "queued" and other["previous_caption"] == "one"


@pytest.mark.parametrize("code", [400, 403])
def test_telegrams_refusal_ends_the_row_failed_and_no_new_post_is_made(tmp_path, code):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    wire.answer("editMessageCaption", *[code] * 5)  # an edit's refusal is retried a bounded number of times, as before
    assert edit_tool(tmp_path)(**call(message, text="new"))["state"] == "queued"
    drain(value)
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "failed" and len(wire.sent("editMessageCaption")) == 5
    assert [name for name, _ in wire.calls if name in {"sendVideo", "sendMessage", "copyMessage", "forwardMessage"}] == [
        "sendVideo"]
    # The description is unchanged and settled: a repost may go on from it.
    shown = forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[message],
                                   request_id="f")
    assert shown["status"] == "needs_arguments"


@pytest.mark.parametrize("edit_chat", [DM, f"0{DM}"], ids=["canonical", "padded"])
def test_a_lost_answer_ends_uncertain_is_not_repeated_after_a_restart_and_holds_reposts(tmp_path, edit_chat):
    from test_forward import restart
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="before")
    wire.answer("editMessageCaption", TelegramApiError("editMessageCaption", "ConnectionResetError"))
    assert edit_tool(tmp_path)(**call(message, chat_id=edit_chat, text="after"))["state"] == "queued"
    drain(value)
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "uncertain"
    later = restart(tmp_path, wire)
    drain(later)
    assert forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[message],
                                  request_id="f")["code"] == "source_content_unknown"
    assert later.store.outbox_request_record("telegram-forward:f") is None
    drain(later)
    assert [method for method, _ in wire.calls] == ["sendVideo", "editMessageCaption"]
    # A later edit still shows that the old caption can no longer be named.
    follow = edit_tool(tmp_path)(**call(message, text="again", request_id="again"))
    assert follow["state"] == "queued" and follow["previous_caption_unknown"] is True


def test_a_crash_after_telegram_took_the_edit_ends_uncertain_and_is_not_repeated(tmp_path):
    from test_forward import Crash, restart
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    assert edit_tool(tmp_path)(**call(message, text="kept"))["state"] == "queued"
    original = value.store.checkpoint_outbox

    def lose_the_answer(delivery_id, payload, **more):
        if "_operation_result" in payload:
            raise Crash()  # the process ends after Telegram answered, before the answer is stored
        return original(delivery_id, payload, **more)

    value.store.checkpoint_outbox = lose_the_answer
    with pytest.raises(Crash):
        drain(value)
    value.store.checkpoint_outbox = original
    drain(restart(tmp_path, wire))
    assert len(wire.sent("editMessageCaption")) == 1
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "uncertain"
    assert forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[message],
                                  request_id="f")["code"] == "source_content_unknown"


def test_a_server_error_is_not_retried_because_the_edit_may_have_happened(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    wire.answer("editMessageCaption", 502)
    assert edit_tool(tmp_path)(**call(message, text="maybe"))["state"] == "queued"
    drain(value)
    assert len(wire.sent("editMessageCaption")) == 1
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "uncertain" and "(502)" in receipt["error"]


def test_caption_edit_queued_after_a_repost_in_the_same_lane_does_not_hold_it(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="before")
    queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id=DM, message_ids=[message], request_id="first")
    assert edit_tool(tmp_path)(**call(message, text="after"))["state"] == "queued"
    drain(value)
    assert [method for method, _ in wire.calls if method != "sendVideo"] == ["forwardMessage", "editMessageCaption"]
    assert value.store.delivery_receipt("telegram-forward:first")["state"] == "delivered"
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "delivered"


def test_edit_answer_refresh_keeps_the_newer_provider_clock(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="initial")
    first = wire._result("editMessageCaption", {"chat_id": DM, "message_id": message, "caption": "newer"})
    older = {**first, "edit_date": first["edit_date"] - 1, "caption": "older"}
    wire.answer("editMessageCaption", first, older)
    edit = edit_tool(tmp_path)
    assert edit(**call(message, text="newer"))["ok"]
    drain(value)
    assert edit(**call(message, request_id="early-answer", text="older"))["ok"]
    drain(value)
    snapshot = value.store.forward_sources(BOT, DM, [message])[message]
    assert snapshot["edits"] == "settled" and snapshot["snapshot"]["text"] == "newer"


def test_wrong_message_in_a_success_answer_is_uncertain_and_does_not_refresh_any_snapshot(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="held")
    other = own_video(tmp_path, value, request="other", caption="unchanged")
    wire.answer("editMessageCaption", wire._result("editMessageCaption", {
        "chat_id": DM, "message_id": other, "caption": "wrong target"}))
    assert edit_tool(tmp_path)(**call(message, clear_caption=True))["ok"]
    drain(value)
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "uncertain"
    held = value.store.forward_sources(BOT, DM, [message, other])
    assert held[message]["edits"] == "unknown" and held[other]["snapshot"]["text"] == "unchanged"
    assert "caption_cleared" not in reports(value)[-1]["message"]


@pytest.mark.parametrize("difference", ["caption", "topic", "media", "text_only"])
def test_success_answer_must_confirm_the_requested_media_edit(tmp_path, difference):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="before")
    answer = wire._result("editMessageCaption", {"chat_id": DM, "message_id": message, "caption": "after"})
    if difference == "caption":
        answer["caption"] = "another caption"
    elif difference == "topic":
        answer.update(is_topic_message=True, message_thread_id=5)
    elif difference == "media":
        answer["video"]["file_unique_id"] = "another-video"
    else:
        answer.pop("video")
        answer["text"] = answer.pop("caption")
    wire.answer("editMessageCaption", answer)
    assert edit_tool(tmp_path)(**call(message, text="after"))["ok"]
    drain(value)
    assert len(wire.sent("editMessageCaption")) == 1
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "uncertain" and "no message_id" not in receipt["error"]
    kept = value.store.forward_sources(BOT, DM, [message])[message]
    assert kept["edits"] == "unknown" and kept["snapshot"]["text"] == "before"


def test_a_changed_client_after_place_read_holds_the_caption_without_a_provider_call(tmp_path):
    import asyncio

    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="before")
    assert edit_tool(tmp_path)(**call(message, text="after"))["ok"]
    check_place = value._check_place

    async def place_read(*args, **kwargs):
        await check_place(*args, **kwargs)
        value.token_provider = lambda: "rotated-token"

    value._check_place = place_read
    assert asyncio.run(value.process_one_outbox())
    assert not wire.sent("editMessageCaption")
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "held" and receipt["attempts"] == 0


def test_a_caption_target_changed_after_queueing_is_not_edited(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    assert edit_tool(tmp_path)(**call(message, text="not sent"))["ok"]
    with sqlite3.connect(tmp_path / "custody.sqlite3") as db:  # an older version re-recorded the target without a snapshot
        db.execute("UPDATE telegram_messages SET source_json='' WHERE message_id=?", (message,))
    drain(value)
    assert not wire.sent("editMessageCaption")
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "failed"


@pytest.mark.parametrize("edited", [False, True], ids=["unchanged", "filtered-edit"])
def test_independent_caption_edit_checks_revision_after_http_worker_wait(tmp_path, monkeypatch, edited):
    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL,
            "caption": "Original", "video": video(1, 7)["message"]["video"]}
    wire.answer("sendVideo", post)
    message = own_video(tmp_path, value, chat=channel_id, caption="Original")
    allow_individual_senders(tmp_path)
    assert edit_tool(tmp_path)(**call(message, chat_id=channel_id, text="Queued caption",
                                     markdown=False))["state"] == "queued"
    delivery_id = "telegram-operation:cap"
    assert not value.store.outbox_payload(delivery_id).get(senders.ANSWERS)

    def receive():
        if edited:
            receive_filtered_channel_edit(value, post, caption="New edition")
            assert value.store.forward_sources(BOT, channel_id, [message])[message]["snapshot"] is None

    requests = process_at_http_worker(value, monkeypatch, "editMessageCaption", during_wait=receive,
                                      result={**post, "edit_date": post["date"] + 1, "caption": "Queued caption"})
    receipt = value.store.delivery_receipt(delivery_id)
    if edited:
        assert requests == []
        assert receipt["state"] == "failed" and not receipt["provider_receipt"]
        assert CALL_STARTED not in value.store.outbox_payload(delivery_id)
    else:
        assert requests == [("editMessageCaption", {"chat_id": channel_id, "message_id": message,
                                                    "caption": "Queued caption"})]
        assert receipt["state"] == "delivered"


def test_an_open_caption_call_left_by_a_rollback_still_has_unknown_outcome(tmp_path):
    from telegram_bot.custody import CALL_STARTED
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="initial")
    assert edit_tool(tmp_path)(**call(message, text="changed"))["ok"]
    delivery_id = "telegram-operation:cap"
    payload = {**value.store.outbox_payload(delivery_id), CALL_STARTED: {"part": 0, "method": "editMessageCaption"}}
    with sqlite3.connect(value.store.path) as db:
        db.execute("UPDATE outbox SET state='failed', failed_at=created_at, last_error='unsupported Telegram operation', "
                   "payload_json=? WHERE delivery_id=?", (json.dumps(payload), delivery_id))
    drain(value)
    assert not wire.sent("editMessageCaption")
    assert value.store.delivery_receipt(delivery_id)["state"] == "uncertain"
    assert value.store.forward_sources(BOT, DM, [message])[message]["edits"] == "unknown"


@pytest.mark.parametrize("text_only", [True, False], ids=["0.15.0", "0.15.2"])
def test_upgrade_replaces_the_legacy_index_and_uses_it_for_exact_edit_reads(tmp_path, text_only):
    from telegram_bot.custody import CustodyStore, _EDITS_OF_MESSAGES, _OUTBOX_EDITS_INDEX, _EDIT_CHAT_KEY, _EDIT_CHAT
    path = tmp_path / "custody.sqlite3"
    CustodyStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX outbox_text_caption_edits")
        legacy = _OUTBOX_EDITS_INDEX.replace(_EDIT_CHAT_KEY, _EDIT_CHAT)
        if text_only:
            legacy = (legacy.replace("outbox_text_caption_edits", "outbox_message_edits")
                      .replace(f"IN {forwarding.EDIT_METHODS}", "='editMessageText'"))
        assert "ltrim(" not in legacy
        db.execute(legacy)
    CustodyStore(path).close()
    with sqlite3.connect(path) as db:
        indexes = {row[1] for row in db.execute("PRAGMA index_list(outbox)")}
        plan = db.execute("EXPLAIN QUERY PLAN " + _EDITS_OF_MESSAGES.format(marks="?,?"),
                          (DM, 1, 2, DM.isdigit(), BOT)).fetchall()
    assert "outbox_message_edits" not in indexes
    assert any("SEARCH outbox USING INDEX outbox_text_caption_edits" in row[-1] for row in plan)


@pytest.mark.parametrize(("requested", "markdown", "provider"), [
    (" Before\r\n```python\r\nx = 1\r\n```\r\nAfter \r\n", True, "Before\nx = 1\nAfter"),
    ("Snippet:\n```python\nx = 1\n```", True, "Snippet:\nx = 1"),
    (" Before\r\n *literal* \n", False, "Before\n *literal*"),
])
def test_caption_accepts_provider_whitespace_and_keeps_the_provider_words(tmp_path, requested, markdown, provider):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    wire.answer("editMessageCaption", wire._result("editMessageCaption", {
        "chat_id": DM, "message_id": message, "caption": provider}))
    assert edit_tool(tmp_path)(**call(message, text=requested, markdown=markdown))["ok"]
    drain(value)
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "delivered"
    assert reports(value)[-1]["message"]["replacement_caption"] == provider
    record = value.store.forward_sources(BOT, DM, [message])[message]
    assert record["edits"] == "settled" and record["snapshot"]["text"] == provider


@pytest.mark.parametrize("observation", ["not_seen", "admin_edit", "admin_edit_without_own_flag"])
def test_legacy_channel_post_with_exact_send_receipt_can_be_edited_and_reposted(tmp_path, observation):
    from test_forward import CHANNEL

    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL,
            "caption": "send-time words", "video": video(1, 7)["message"]["video"]}
    wire.answer("sendVideo", post)
    message = own_video(tmp_path, value, chat=channel_id, caption="send-time words")
    with sqlite3.connect(value.store.path) as db:
        # Before 0.15.0 an own-media write kept no source_json. 0.15.0 could then see an admin edit but not the send.
        db.execute("UPDATE telegram_messages SET source_json='',source_recorded_at=0")
        if observation == "admin_edit_without_own_flag":
            db.execute("UPDATE telegram_messages SET is_self=0, author_id=?", (channel_id,))
    if observation != "not_seen":
        heard(value.store, {"update_id": 20, "edited_channel_post": {
            **post, "edit_date": post["date"] + 1, "caption": "admin words"}})

    edit = edit_tool(tmp_path)
    args = call(message, chat_id=channel_id, text="new words")
    for extra in ({}, {"original_delivery_id": "telegram-send:unknown"},
                  {"original_delivery_id": "telegram-forward:unknown"}):
        assert edit(**args, **extra)["code"] in ("caption_target_unknown", "not_own_message")
    queued = edit(**args, original_delivery_id="telegram-send:own")
    assert queued["state"] == "queued" and queued["previous_media"] == ["video"]
    if observation != "not_seen":
        assert queued["previous_caption"] == "admin words"
    else:
        assert queued["previous_caption_unknown"] and "previous_caption" not in queued
    wire.answer("editMessageCaption", {**post, "edit_date": post["date"] + 2, "caption": "new words"})
    drain(value)
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "delivered" and receipt["provider_receipt"]["result"]["message_id"] == message
    assert value.store.caption_edit_target(BOT, channel_id, message)["own"]
    retried = queue(forward_tool(tmp_path), account_id=BOT, chat_id=DM, from_chat_id=channel_id,
                    message_ids=[message], request_id="edited")
    assert retried["source"]["messages"][0]["text"] == "new words"
    drain(value)
    assert value.store.delivery_receipt("telegram-forward:edited")["state"] == "delivered"
    assert [method for method, _ in wire.calls] == ["sendVideo", "editMessageCaption", "forwardMessage"]


@pytest.mark.parametrize("timing", ["unchanged", "queued", "in_flight"])
def test_legacy_channel_caption_edit_respects_a_filtered_revision(tmp_path, monkeypatch, timing):
    from test_forward import CHANNEL

    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL,
            "caption": "Original", "video": video(1, 7)["message"]["video"]}
    wire.answer("sendVideo", post)
    message = own_video(tmp_path, value, chat=channel_id, caption="Original")
    with sqlite3.connect(value.store.path) as db:
        # A genuine old send receipt remains, but this older index never stored its description.
        db.execute("UPDATE telegram_messages SET source_json='',source_recorded_at=0")
    send_id = "telegram-send:own"
    original = value.store.delivery_receipt(send_id)["provider_receipt"]["message"]
    assert original["caption"] == post["caption"] and original["message_id"] == message
    edit = edit_tool(tmp_path)
    args = call(message, chat_id=channel_id, text="Queued caption", original_delivery_id=send_id)
    assert edit(**args)["state"] == "queued"

    def receive_filtered_edit():
        (tmp_path / "settings.json").write_text(json.dumps({"sender_filter_mode": "allowlist",
                                                            "allowed_sender_ids": ["55"]}), encoding="utf-8")
        value._commit_raw_update({"update_id": 20, "edited_channel_post": {
            **post, "edit_date": post["date"] + 2, "caption": "Filtered newer caption"}},
            account=BOT, username="presence_bot", download_limit=20 * 1024**2, group_only=False)
        assert value.store.telegram_offset() == 21
        assert value.store.inbox_event(f"telegram:{BOT}:20") is None
        assert value.store.forward_sources(BOT, channel_id, [message])[message]["snapshot"] is None

    wire.answer("editMessageCaption", {**post, "edit_date": post["date"] + 1, "caption": "Queued caption"})
    if timing == "queued":
        receive_filtered_edit()
    elif timing == "in_flight":
        answer = wire._answer

        def arrive_late(method, fields):
            result = answer(method, fields)
            if method == "editMessageCaption":
                receive_filtered_edit()
            return result

        monkeypatch.setattr(wire, "_answer", arrive_late)
    drain(value)
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert len(wire.sent("editMessageCaption")) == (timing != "queued")
    source = value.store.forward_sources(BOT, channel_id, [message])[message]["snapshot"]
    if timing == "unchanged":
        assert receipt["state"] == "delivered" and source["text"] == "Queued caption"
    else:
        assert source is None
        if timing == "queued":
            assert receipt["state"] == "failed"
        else:
            assert receipt["state"] == "delivered" and receipt["provider_receipt"]["result"]["caption"] == "Queued caption"


@pytest.mark.parametrize("legacy", [False, True], ids=["current-send", "old-index-and-receipt"])
@pytest.mark.parametrize("edited", [False, True], ids=["unchanged", "filtered-edit"])
def test_padded_channel_media_send_shares_canonical_caption_revision(tmp_path, legacy, edited):
    wire = Wire()
    value = worker(tmp_path, wire)
    channel = {**CHANNEL, "id": -100500}
    padded = "-0100500"
    post = {"message_id": 7, "date": 1_700_000_000, "chat": channel, "sender_chat": channel,
            "caption": "Original", "video": video(1, 7)["message"]["video"]}
    wire.answer("sendVideo", post)
    message = own_video(tmp_path, value, chat=padded, caption="Original")
    send_id = "telegram-send:own"
    sent = value.store.delivery_receipt(send_id)
    assert sent["state"] == "delivered" and sent["provider_receipt"]["message"]["chat"]["id"] == channel["id"]
    if legacy:
        # The old writer used the supplied spelling in its index and outbox; Telegram still returned a numeric ID.
        with sqlite3.connect(value.store.path) as db:
            db.execute("UPDATE telegram_messages SET chat_id=?,source_json='',source_recorded_at=0 "
                       "WHERE account_id=? AND message_id=?", (padded, BOT, message))
            db.execute("UPDATE outbox SET payload_json=json_set(payload_json,'$.chat_id',?) WHERE delivery_id=?",
                       (padded, send_id))
    allow_individual_senders(tmp_path)
    edit = edit_tool(tmp_path)
    args = call(message, chat_id=padded, text="Queued caption", markdown=False,
                **({"original_delivery_id": send_id} if legacy else {}))
    queued = edit(**args)
    assert queued["state"] == "queued", queued
    if legacy:
        assert queued["previous_caption_unknown"] and "previous_caption" not in queued
    if edited:
        receive_filtered_channel_edit(value, post, caption="New edition")
    wire.answer("editMessageCaption", {**post, "edit_date": post["date"] + 1, "caption": "Queued caption"})
    drain(value)

    delivery_id = "telegram-operation:cap"
    receipt = value.store.delivery_receipt(delivery_id)
    if edited:
        assert wire.sent("editMessageCaption") == []
        assert receipt["state"] == "failed" and not receipt["provider_receipt"]
        assert CALL_STARTED not in value.store.outbox_payload(delivery_id)
        assert not edit(**{**args, "request_id": "fresh"})["ok"]
        assert [name for name, _ in wire.calls] == ["sendVideo"]
    else:
        (request,) = wire.sent("editMessageCaption")
        assert int(request["chat_id"]) == channel["id"]
        assert (request["message_id"], request["caption"]) == (message, "Queued caption")
        assert receipt["state"] == "delivered"
    assert value.store.delivery_receipt(send_id)["provider_receipt"] == sent["provider_receipt"]


def test_a_changed_client_during_target_lookup_holds_without_a_provider_call(tmp_path, monkeypatch):
    import asyncio

    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    assert edit_tool(tmp_path)(**call(message, text="after"))["ok"]
    lookup = value.store.caption_edit_target

    def while_reading(*args, **kwargs):
        target = lookup(*args, **kwargs)
        value.token_provider = lambda: "rotated-token"
        return target

    monkeypatch.setattr(value.store, "caption_edit_target", while_reading)
    assert asyncio.run(value.process_one_outbox())
    assert not wire.sent("editMessageCaption")
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "held" and receipt["attempts"] == 0


@pytest.mark.parametrize("replacement", [None, "rotated-token", ""], ids=["unchanged", "rotated", "withdrawn"])
def test_caption_edit_checks_bot_after_the_final_http_worker_revision_read(tmp_path, monkeypatch, replacement):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="before")
    assert edit_tool(tmp_path)(**call(message, text="after", markdown=False))["state"] == "queued"
    delivery_id = "telegram-operation:cap"
    lookup = value.store.caption_edit_target
    worker_reads = []

    def read_then_change_bot(*args, **kwargs):
        target = lookup(*args, **kwargs)
        worker_reads.append(kwargs.get("queued"))
        if replacement is not None:
            value.token_provider = lambda: replacement
        return target

    def during_wait():
        # The earlier revision checks have passed; the real HTTP worker is poised to repeat the lookup.
        monkeypatch.setattr(value.store, "caption_edit_target", read_then_change_bot)

    fields = {"chat_id": DM, "message_id": message, "caption": "after"}
    requests = process_at_http_worker(value, monkeypatch, "editMessageCaption", during_wait=during_wait,
                                      result=wire._result("editMessageCaption", fields))
    assert worker_reads == [delivery_id]
    receipt = value.store.delivery_receipt(delivery_id)
    if replacement is None:
        assert requests == [("editMessageCaption", fields)] and receipt["state"] == "delivered"
    else:
        assert requests == [] and not receipt["provider_receipt"]
        assert receipt["state"] == "held" and receipt["attempts"] == 0
        assert CALL_STARTED not in value.store.outbox_payload(delivery_id)


def test_not_modified_with_different_retained_words_invalidates_repost_until_a_confirmed_edit(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="before")
    edit = edit_tool(tmp_path)
    wire.answer("editMessageCaption", TelegramApiError("editMessageCaption", "Bad Request: message is not modified", 400))
    assert edit(**call(message, text="after"))["ok"]
    drain(value)
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "failed" and "(400)" in receipt["error"]
    assert len(wire.sent("editMessageCaption")) == 1
    repost = {"account_id": BOT, "chat_id": "-200", "from_chat_id": DM, "message_ids": [message], "request_id": "f"}
    assert forward_tool(tmp_path)(**repost)["code"] == "source_content_unknown"
    assert edit(**call(message, text="newer", request_id="confirmed"))["previous_caption_unknown"]
    drain(value)
    source = forward_tool(tmp_path)(**repost)["retry_arguments"]["source"]
    assert source["messages"][0]["text"] == "newer"


@pytest.mark.parametrize(("caption", "retained_link", "edit_args", "current"), [
    ("Guide", True, {"text": "[Guide](https://new.example)"}, False),
    ("Guide", False, {"text": "[Guide](https://new.example)"}, False),
    ("Guide", True, {"text": "Guide", "markdown": False}, False),
    ("A & < B", False, {"text": "A & < B"}, True),
    ("Guide", False, {"text": "Guide", "markdown": False}, True),
    ("", False, {"clear_caption": True}, True),
])
def test_not_modified_certifies_only_a_matching_plain_description(tmp_path, caption, retained_link, edit_args, current):
    wire = Wire()
    value = worker(tmp_path, wire)
    if retained_link or caption == "A & < B":
        wire.answer("sendVideo", {"message_id": 91, "date": 1_800_000_000, "chat": {"id": int(DM), "type": "private"},
                                  "from": BOT_USER, "video": {"file_id": "video", "file_unique_id": "u-own"},
                                  "caption": caption, **({"caption_entities": [
                                      {"type": "text_link", "offset": 0, "length": 5, "url": "https://old.example"}]}
                                      if retained_link else {})})
    message = own_video(tmp_path, value, caption=caption)
    before = value.store.caption_edit_target(BOT, DM, message)["snapshot"]
    assert before["text"] == caption and bool(before.get("entities")) is retained_link
    wire.answer("editMessageCaption", TelegramApiError("editMessageCaption", "Bad Request: message is not modified", 400))
    assert edit_tool(tmp_path)(**call(message, **edit_args))["ok"]
    drain(value)
    receipt = value.store.delivery_receipt("telegram-operation:cap")
    assert receipt["state"] == "failed" and "message is not modified" in receipt["error"]
    assert len(wire.sent("editMessageCaption")) == 1
    assert value.store.caption_edit_target(BOT, DM, message)["snapshot"] == before
    repost = forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[message], request_id="f")
    if current:
        assert repost["retry_arguments"]["source"]["messages"][0]["text"] == caption
    else:
        assert repost["code"] == "source_content_unknown"


def test_unmarked_rollback_claims_are_not_evidence_of_a_caption_call(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    assert edit_tool(tmp_path)(**call(message, text="present"))["ok"]
    with sqlite3.connect(value.store.path) as db:
        db.execute("UPDATE outbox SET attempts=2,last_error='unsupported Telegram operation' "
                   "WHERE delivery_id='telegram-operation:cap'")
    drain(value)
    assert len(wire.sent("editMessageCaption")) == 1
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "delivered"


@pytest.mark.parametrize(("evidence", "old_acked"), [
    ("open", False), ("answered", False), ("answered_no_report", False),
    ("refused", False), ("refused", True),
])
def test_rollback_failure_does_not_override_caption_receipt_or_host_report(tmp_path, monkeypatch, evidence, old_acked):
    from test_forward import Crash
    from telegram_bot.custody import CALL_STARTED
    from telegram_bot.delivery import delivery_report

    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="initial")
    assert edit_tool(tmp_path)(**call(message, text="**after**"))["ok"]
    delivery_id = "telegram-operation:cap"

    answered = evidence.startswith("answered")
    if answered:
        def crashed(*args, **kwargs):
            raise Crash()  # Telegram's answer and its report are already checkpointed, before final state moves.

        with monkeypatch.context() as mp:
            mp.setattr(value.store, "mark_delivered", crashed)
            with pytest.raises(Crash):
                drain(value)
        payload = value.store.outbox_payload(delivery_id)
        assert "_operation_result" in payload
    else:
        payload = value.store.outbox_payload(delivery_id)
        if evidence == "refused":
            payload[forwarding.CAPTION_REFUSED] = "Telegram rejected the caption (400): message is not modified"
        else:
            payload[CALL_STARTED] = {"part": 0, "method": "editMessageCaption"}
        payload["_reporting"]["version"] = 1

    # A 0.15.0 worker could not finish this row after its bot identity changed. Keep its report as evidence.
    old_failure = delivery_report(delivery_id, payload, part_id="status", state="failed", error="bot changed")
    obsolete = {"payload": old_failure, "available_at": 1, "acked": old_acked, "attempts": int(old_acked)}
    with sqlite3.connect(value.store.path) as db:
        prior = json.loads(db.execute("SELECT reports_json FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone()[0])
        if evidence == "answered_no_report":
            prior = []
        db.execute("UPDATE outbox SET state='failed',failed_at=created_at,last_error='bot changed',"
                   "payload_json=?,reports_json=?,report_due_at=? WHERE delivery_id=?",
                   (json.dumps(payload), json.dumps([obsolete, *prior]), int(not old_acked), delivery_id))

    drain(value)
    expected = "delivered" if answered else "failed" if evidence == "refused" else "uncertain"
    receipt = value.store.delivery_receipt(delivery_id)
    assert receipt["state"] == expected and "bot changed" not in receipt["error"]
    submit = value.submitter.report_delivery

    async def check_pending(report):
        if report["delivery_id"] == delivery_id:
            old, current = value.store.delivery_receipt(delivery_id)["history_reports"]
            assert old["superseded"] and not current["acked"] and current["payload"] == report
        await submit(report)

    monkeypatch.setattr(value.submitter, "report_delivery", check_pending)
    sent = [r for r in reports(value) if r["delivery_id"] == delivery_id]
    history = value.store.delivery_receipt(delivery_id)["history_reports"]
    assert len(wire.sent("editMessageCaption")) == int(answered)
    if old_acked:
        assert not sent and history == [obsolete]
        assert receipt["error"] == payload[forwarding.CAPTION_REFUSED]
        return
    (report,) = sent
    assert report["state"] == expected
    assert history[0] == {**obsolete, "superseded": True}
    assert len(history) == 2 and history[1]["acked"] and history[1]["payload"] == report
    if answered:
        assert report["message"]["replacement_caption"] == "after"
    else:
        assert report["message"]["error"] == receipt["error"]


def test_caption_and_neighbor_operations_refuse_cross_method_request_id_reuse(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    edit = edit_tool(tmp_path)
    assert edit(**call(message, text="caption"))["state"] == "queued"
    assert edit(**call(message, method="setMessageReaction", reaction=[]))["code"] == "request_id_conflict"
    assert edit(**call(message, method="editMessageText", text="text"))["code"] == "request_id_conflict"
    wire.answer("setMessageReaction", True)
    assert edit(**call(message, method="setMessageReaction", request_id="react", reaction=[]))["state"] == "queued"
    assert edit(**call(message, request_id="react", text="caption"))["code"] == "request_id_conflict"
    drain(value)
    assert [method for method, _ in wire.calls] == ["sendVideo", "editMessageCaption", "setMessageReaction"]


def test_registered_caption_tool_uses_the_existing_send_edit_and_repost_queue(tmp_path, monkeypatch):
    import importlib.util
    import sys

    from test_forward import CAPABLE, Host
    from test_plugin import FakeApi
    from telegram_bot.api import TelegramClient

    skill = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("caption_registered", skill / "plugin.py",
                                                  submodule_search_locations=[str(skill)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    api = FakeApi(tmp_path)
    api.get_settings = lambda _keys: {"TELEGRAM_PUBLIC_BOT_TOKEN": "fake-token"}
    module.register(api)
    handlers = {name: handler for name, handler, _ in api.tools}
    value = module._RUNTIME
    wire = Wire()
    value.submitter = Host(CAPABLE)
    value._client = TelegramClient("fake-token", transport=wire)
    value._client_token, value._bot_id = "fake-token", BOT
    value.store.record_confirmed_bot("fake-token", BOT)
    try:
        clip = tmp_path / "clip.mp4"
        clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"synthetic" * 64)
        assert handlers["telegram_send"](chat_id=DM, kind="video", file_path=str(clip), request_id="own")["ok"]
        drain(value)
        message = own_id(value.store, "telegram-send:own")
        assert handlers["telegram_operation"](**call(message, text="**New** caption"))["ok"]
        drain(value)
        receipt = handlers["telegram_receipt"](operation="operation", request_id="cap", account_id=BOT)
        assert receipt["state"] == "delivered" and receipt["provider_receipt"]["result"]["message_id"] == message
        queued = queue(handlers["telegram_forward"], account_id=BOT, chat_id="-200", from_chat_id=DM,
                       message_ids=[message], request_id="repeat")
        assert queued["source"]["messages"][0]["text"] == "New caption"
        drain(value)
        assert handlers["telegram_receipt"](operation="forward", request_id="repeat", account_id=BOT)["state"] == "delivered"
        assert [method for method, _ in wire.calls] == ["sendVideo", "editMessageCaption", "forwardMessage"]
    finally:
        api.unload()


def test_missing_account_does_not_recommend_the_owner_bot_for_caption_edits(tmp_path):
    args = call(7, chat_id="-200", account_id="", text="new")
    assert edit_tool(tmp_path, account="", owner="7")(**args)["code"] == "owner_bot_cannot_edit_caption"
    ctx = SimpleNamespace(task_metadata={"presence": {"event": {
        "provider": "telegram", "account_id": "7", "conversation_id": "-200", "source_event_id": "telegram:7:10"}}})
    answer = edit_tool(tmp_path, owner="7")(ctx, **args)
    assert answer["code"] == "account_id_required" and "account_id='9'" in answer["error"]


@pytest.mark.parametrize("difference", ["account", "chat", "topic", "message", "media"])
def test_a_legacy_send_receipt_must_match_the_entire_target(tmp_path, difference):
    from test_forward import CHANNEL

    wire = Wire()
    value = worker(tmp_path, wire)
    channel_id = str(CHANNEL["id"])
    post = {"message_id": 7, "date": 1_700_000_000, "chat": CHANNEL, "sender_chat": CHANNEL,
            "video": video(1, 7)["message"]["video"]}
    wire.answer("sendVideo", post)
    message = own_video(tmp_path, value, chat=channel_id)
    with sqlite3.connect(value.store.path) as db:
        db.execute("UPDATE telegram_messages SET is_self=0,author_id=?,source_json='',source_recorded_at=0", (channel_id,))
        payload, receipt = map(json.loads, db.execute("SELECT payload_json,provider_receipt_json FROM outbox "
                                                     "WHERE delivery_id='telegram-send:own'").fetchone())
        if difference == "account":
            payload["_reporting"]["account_id"] = "72"
        elif difference == "chat":
            receipt["message"]["chat"]["id"] = -404
        elif difference == "topic":
            receipt["message"].update(is_topic_message=True, message_thread_id=8)
        elif difference == "message":
            receipt["message"]["message_id"] = 8
        else:
            receipt["message"]["video"]["file_unique_id"] = "other-media"
        db.execute("UPDATE outbox SET payload_json=?,provider_receipt_json=? WHERE delivery_id='telegram-send:own'",
                   (json.dumps(payload), json.dumps(receipt)))
    heard(value.store, {"update_id": 20, "edited_channel_post": {**post, "edit_date": post["date"] + 1}})
    reply = edit_tool(tmp_path)(**call(message, chat_id=channel_id, text="changed", original_delivery_id="telegram-send:own"))
    assert reply["code"] == "not_own_message" and rows(tmp_path) == []
