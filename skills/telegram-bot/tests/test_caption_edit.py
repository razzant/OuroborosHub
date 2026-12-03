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
    BOT, BOT_USER, DM, FORUM, Wire, drain, forward_tool, heard, own_id, queue, reports, said, video, worker,
)
from test_formatted_delivery import send_tool
from test_reactions import valid_receipt
from telegram_bot import forwarding
from telegram_bot.api import TelegramApiError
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
        "**Final** caption & <tag>", False)
    assert (report["message"]["previous_caption"], report["message"]["previous_media"]) == ("first caption", ["video"])
    # The recorded description is the edited one, so a repost shows the new caption, from the bot's own edit.
    again = forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[message],
                                   request_id="f2")
    (shown,) = again["retry_arguments"]["source"]["messages"]
    assert shown["known_as"] == "edited_by_this_bot" and shown["media"][0]["kind"] == "video"
    assert shown["text"] == "Final caption & <tag>"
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
    assert edit(**call(message, method="editMessageText", text="x", clear_caption=True))[
        "code"] == "clear_caption_requires_caption_edit"
    assert rows(tmp_path) == []
    assert edit(**call(message, clear_caption=True))["state"] == "queued"
    drain(value)
    assert wire.sent("editMessageCaption") == [{"chat_id": DM, "message_id": message, "caption": ""}]
    (report,) = reports(value)[-1:]
    assert (report["message"]["replacement_caption"], report["message"]["caption_cleared"]) == ("", True)
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "delivered"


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

def test_the_same_request_is_answered_from_its_row_and_a_different_one_is_refused(tmp_path):
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value)
    edit = edit_tool(tmp_path)
    assert edit(**call(message, text="one"))["state"] == "queued"
    # Still queued: the retry is not refused as a second pending edit.
    again = edit(**call(message, text="one"))
    assert again["state"] == "already_queued" and again["previous_media"] == ["video"]
    assert edit(**call(message, text="two"))["code"] == "request_id_conflict"
    other = edit(**call(message, text="two", request_id="other"))
    assert other["code"] == "edit_pending" and "Nothing was queued" in other["error"]
    drain(value)
    assert edit(**call(message, text="one"))["state"] == "already_queued"
    assert len(wire.sent("editMessageCaption")) == 1
    assert edit(**call(message, text="two", request_id="other"))["state"] == "queued"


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


def test_a_lost_answer_ends_uncertain_is_not_repeated_after_a_restart_and_holds_reposts(tmp_path):
    from test_forward import restart
    wire = Wire()
    value = worker(tmp_path, wire)
    message = own_video(tmp_path, value, caption="before")
    wire.answer("editMessageCaption", TelegramApiError("editMessageCaption", "ConnectionResetError"))
    assert edit_tool(tmp_path)(**call(message, text="after"))["state"] == "queued"
    drain(value)
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "uncertain"
    later = restart(tmp_path, wire)
    drain(later)
    assert len(wire.sent("editMessageCaption")) == 1
    assert forward_tool(tmp_path)(account_id=BOT, chat_id="-200", from_chat_id=DM, message_ids=[message],
                                  request_id="f")["code"] == "source_content_unknown"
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
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "uncertain"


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
    assert value.store.delivery_receipt("telegram-operation:cap")["state"] == "uncertain"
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


def test_upgrade_replaces_the_text_only_index_and_uses_it_for_exact_edit_reads(tmp_path):
    from telegram_bot.custody import CustodyStore, _EDITS_OF_MESSAGES, _OUTBOX_EDITS_INDEX
    path = tmp_path / "custody.sqlite3"
    CustodyStore(path).close()
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX outbox_text_caption_edits")
        db.execute(_OUTBOX_EDITS_INDEX.replace("outbox_text_caption_edits", "outbox_message_edits")
                   .replace(f"IN {forwarding.EDIT_METHODS}", "='editMessageText'"))
    CustodyStore(path).close()
    with sqlite3.connect(path) as db:
        indexes = {row[1] for row in db.execute("PRAGMA index_list(outbox)")}
        plan = db.execute("EXPLAIN QUERY PLAN " + _EDITS_OF_MESSAGES.format(marks="?,?"),
                          (DM, 1, 2, DM.isdigit(), BOT)).fetchall()
    assert "outbox_message_edits" not in indexes
    assert any("SEARCH outbox USING INDEX outbox_text_caption_edits" in row[-1] for row in plan)


def test_the_manifest_and_schema_declare_caption_edits_as_edits_whose_words_the_host_reads():
    import yaml
    root = Path(__file__).resolve().parents[1]
    front = yaml.safe_load((root / "SKILL.md").read_text(encoding="utf-8").split("---")[1])
    row = next(row for row in front["tools"] if row["name"] == "telegram_operation")
    assert row["effect"] == "write"
    assert row["sends"]["when"] == {"method": ["editMessageText", "editMessageCaption"]}
    assert (row["sends"]["target"], row["sends"]["conversation"], row["sends"]["thread"], row["sends"]["text"]) == (
        ["account_id", "chat_id"], "chat_id", "topic_id", "text")
    from telegram_bot.tools import TELEGRAM_OPERATION_SCHEMA as schema
    assert "editMessageCaption" in schema["properties"]["method"]["enum"]
    assert schema["properties"]["clear_caption"]["type"] == "boolean" and schema["additionalProperties"] is False
    assert front["version"] == "0.15.1"
