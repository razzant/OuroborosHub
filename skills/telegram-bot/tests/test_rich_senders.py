"""Rich articles through the sender filter, SQLite custody and both connector intakes."""

import asyncio
import io
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from fake_bot_api import FakeBotApi
from test_forward import forward_tool
from test_senders import (
    ACCOUNT, ALLOWED, GROUP, IDS, MODE, OTHER, connector, event_ids, message, person, reaction, source, work_inbox,
)


CHAT = str(GROUP["id"])
DATE = 1_700_000_000
ARTICLE = "A synthetic article"
ORIGIN = {"type": "hidden_user", "date": DATE - 1, "sender_user_name": "Original Writer"}


def _photo_bytes(file_id):
    return f"fixture:{file_id}".encode()


def _article(update_id, *photos, user=ALLOWED, words=ARTICLE, kind="message", **fields):
    blocks = [{"type": "paragraph", "text": words}]
    for file_id in photos:
        blocks.append({"type": "photo", "photo": [{
            "file_id": file_id, "file_unique_id": f"u-{file_id}", "width": 10, "height": 10,
            "file_size": len(_photo_bytes(file_id)),
        }]})
    update = message(update_id, user=user, kind=kind, rich_message={"blocks": blocks}, **fields)
    del update[kind]["text"]
    return update


class _BotApi(FakeBotApi):
    # Reposts require the full checked response. Keep the scripted FakeBotApi's actual call recorder.
    async def post_json_strict(self, url, payload, timeout_sec):
        return await self.post_json(url, payload, timeout_sec)


@pytest.fixture
def bot(connector, monkeypatch):
    provider = _BotApi(bot_id=int(ACCOUNT["standalone"]))
    standalone = connector.runtimes["standalone"]
    client_type = type(standalone.client_factory("fixture"))
    standalone.client_factory = lambda token: client_type(token, transport=provider)
    host_request = connector.host.request_json

    async def relay_post(method, url, **kwargs):
        result = await host_request(method, url, **kwargs)
        if urlsplit(url).path == "/telegram/feed/call":
            body = kwargs["payload"]
            assert body["account_id"] == ACCOUNT["owner"] and body["method"] == "getFile"
            return await provider.post_json("https://telegram.invalid/getFile", body["params"], kwargs["timeout_sec"])
        return result

    async def relay_bytes(url, _headers, timeout_sec, max_bytes):
        target = urlsplit(url)
        assert target.path == "/telegram/feed/file"
        query = parse_qs(target.query)
        assert query["account_id"] == [ACCOUNT["owner"]]
        return await provider.get_bytes(query["file_path"][0], timeout_sec, max_bytes)

    monkeypatch.setattr(connector.host, "request_json", relay_post)
    connector.runtimes["owner"].owner_feed._bytes_transport = relay_bytes
    return provider


def _file_calls(bot):
    return [(method, args["file_id"]) for method, args in bot.calls if method in ("getFile", "download")]


def _staged_bytes(runtime):
    return sorted(path.read_bytes() for path in (runtime.state_dir / "staging").rglob("*") if path.is_file())


def _save_list(connector, *ids):
    connector.policy({MODE: "allowlist", IDS: [str(i) for i in ids]})


@pytest.mark.parametrize("lane", ACCOUNT)
def test_rich_article_admission_proves_the_sender_of_the_update(connector, bot, lane):
    async def exercise():
        runtime = await connector.ready(lane)
        _save_list(connector, ALLOWED)
        bot.files.update({file_id: _photo_bytes(file_id) for file_id in ("forwarded", "unproven", "allowed")})
        # A listed original author cannot vouch for the forwarder, nor can an ID without Telegram's is_bot flag.
        connector.receive(lane,
                          _article(1, "forwarded", user=OTHER, forward_origin={
                              "type": "user", "date": DATE - 1, "sender_user": person(ALLOWED)}),
                          _article(2, "unproven", **{"from": {"id": ALLOWED, "first_name": "Unproven"}}),
                          _article(3, "allowed", forward_origin=ORIGIN))
        store, account = runtime.store, ACCOUNT[lane]
        offset = store.owner_feed_offset(account) if lane == "owner" else store.telegram_offset()
        assert offset == 4
        for n in (1, 2):
            assert store.inbox_event(source(lane, n)) is None
            assert not store.reaction_target(account, CHAT, n)["retained"]
        payload, _, proof = store.inbox_record(source(lane, 3))
        assert proof == str(ALLOWED) and "_sender" not in payload
        assert store.message_author(account, CHAT, 3, person=True) == (str(ALLOWED), False)
        await work_inbox(runtime, 1)
        [turn] = connector.host.turns
        event = turn["event"]
        assert event["source_event_id"] == source(lane, 3)
        assert event["actor"]["platform_actor_id"] == str(ALLOWED)
        assert event["text"] == ARTICLE and event["message"]["forward_origin"] == ORIGIN
        assert "_sender" not in event
        [attachment] = event["message"]["attachments"]
        assert (attachment["kind"], attachment["file_id"], attachment["status"]) == ("photo", "allowed", "staged")
        assert _file_calls(bot) == [("getFile", "allowed"), ("download", "allowed")]
        assert not _staged_bytes(runtime)

    asyncio.run(exercise())


@pytest.mark.parametrize("lane", ACCOUNT)
def test_rich_article_already_queued_is_skipped_before_photo_lookup(connector, bot, lane):
    async def exercise():
        runtime = await connector.ready(lane)
        _save_list(connector, ALLOWED, OTHER)
        bot.files["revoked"] = _photo_bytes("revoked")
        connector.receive(lane, _article(1, "revoked", user=OTHER), _article(2))
        before = runtime.store.inbox_record(source(lane, 1))
        assert before[2] == str(OTHER)
        _save_list(connector, ALLOWED)
        await work_inbox(runtime, 2)
        assert event_ids(connector) == [source(lane, 2)] and _file_calls(bot) == []
        assert runtime.store.status_snapshot()["senders_filtered"] == 1
        assert runtime.store.inbox_record(source(lane, 1)) == before
        _save_list(connector, ALLOWED, OTHER)
        assert not await runtime.process_one_inbox()

    asyncio.run(exercise())


@pytest.mark.parametrize("lane", ACCOUNT)
@pytest.mark.parametrize("revoke", [False, True], ids=["allowed-control", "revoked"])
def test_second_rich_photo_getfile_rechecks_sender_and_cleans_first_file(connector, bot, monkeypatch, lane, revoke):
    async def exercise():
        runtime = await connector.ready(lane)
        _save_list(connector, ALLOWED, OTHER)
        bot.files.update({key: _photo_bytes(key) for key in ("first", "second")})
        real_post = bot.post_json
        before_second_bytes = []
        submitted = []
        real_turn = connector.host.turn_handler

        async def metadata(url, params, timeout_sec):
            response = await real_post(url, params, timeout_sec)
            if url.endswith("/getFile") and params["file_id"] == "second":
                assert response["ok"] and response["result"]["file_path"].endswith("/second")
                before_second_bytes.extend(_staged_bytes(runtime))
                if revoke:
                    _save_list(connector, ALLOWED)
            return response

        def observe_turn(body):
            submitted.extend(Path(path).read_bytes() for path in body["staged_files"])
            return real_turn(body)

        monkeypatch.setattr(bot, "post_json", metadata)
        connector.host.turn_handler = observe_turn
        connector.receive(lane, _article(1, "first", "second", user=OTHER))
        await work_inbox(runtime, 1)
        first, second = _photo_bytes("first"), _photo_bytes("second")
        assert before_second_bytes == [first]
        assert _file_calls(bot) == ([("getFile", "first"), ("download", "first"), ("getFile", "second")]
                                    + ([] if revoke else [("download", "second")]))
        assert event_ids(connector) == ([] if revoke else [source(lane, 1)])
        assert submitted == ([] if revoke else [first, second])
        assert runtime.store.status_snapshot()["senders_filtered"] == int(revoke)
        assert not _staged_bytes(runtime)

    asyncio.run(exercise())


def test_owner_article_revoked_during_relay_read_never_writes_the_photo(connector, bot, monkeypatch):
    opened = []

    def read_file(request, timeout):
        query = parse_qs(urlsplit(request.full_url).query)
        opened.append(query["file_path"][0].split("/")[-1])
        _save_list(connector, ALLOWED)  # the request has already gone out
        return io.BytesIO(_photo_bytes("first"))

    async def exercise():
        # The registered plugin loads its own module and captures bytes_transport when the bot is activated.
        feed = connector.runtimes["owner"].owner_feed
        feed._bytes_transport = None
        monkeypatch.setattr(sys.modules[type(feed).__module__], "_open_host", read_file)
        runtime = await connector.ready("owner")
        _save_list(connector, ALLOWED, OTHER)
        bot.files["first"] = _photo_bytes("first")
        connector.receive("owner", _article(1, "first", "second", user=OTHER))
        await work_inbox(runtime, 1)
        assert opened == ["first"] and _file_calls(bot) == [("getFile", "first")]
        assert runtime.store.status_snapshot()["senders_filtered"] == 1
        assert not connector.host.turns and not (runtime.state_dir / "staging").exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("lane", ACCOUNT)
def test_hidden_sender_edit_clears_rich_description_without_rewriting_history(connector, bot, tmp_path, lane):
    async def exercise():
        runtime = await connector.ready(lane)
        store, account = runtime.store, ACCOUNT[lane]
        _save_list(connector, ALLOWED, OTHER)
        bot.files["original"] = _photo_bytes("original")
        original = _article(1, "original", user=OTHER, forward_origin=ORIGIN)
        connector.receive(lane, original)
        await work_inbox(runtime, 1)
        frozen = store.inbox_record(source(lane, 1))
        assert connector.host.events[0]["text"] == ARTICLE

        tool = forward_tool(tmp_path, account=ACCOUNT["standalone"], owner=ACCOUNT["owner"])
        call = {"account_id": account, "chat_id": str(ALLOWED), "from_chat_id": CHAT, "message_ids": [1]}

        def description(request_id):
            return tool(**call, request_id=request_id)

        def queue(request_id):
            described = description(request_id)
            assert described["code"] == "canonical_content_required", described
            retry = described["retry_arguments"]
            assert tool(**retry)["state"] == "queued"
            return retry["source"]

        def cached():
            with sqlite3.connect(store.path) as db:
                return db.execute("SELECT text, source_json FROM telegram_messages "
                                  "WHERE account_id=? AND chat_id=? AND message_id=1", (account, CHAT)).fetchone()

        # A narrower list hides an excluded author's cached context from a new reaction. It leaves the prior message
        # in history and its still-current standalone description available for an independent explicit repost.
        _save_list(connector, ALLOWED)
        assert cached()[0] == ARTICLE
        connector.receive(lane, reaction(2, 1))
        await work_inbox(runtime, 1)
        target = connector.host.events[-1]["message"]["reaction"]["target"]
        assert target["message_id"] == "1" and not ({"author", "excerpt"} & target.keys())
        if lane == "standalone":
            checked = queue("current")
            [article] = checked["messages"]
            assert article["text"] == ARTICLE and [item["kind"] for item in article["media"]] == ["photo"]
            assert article["forward_origin"]["name"] == ORIGIN["sender_user_name"]
            bot.answers["forwardMessage"] = [{"ok": True, "result": {
                **original["message"], "message_id": 50, "from": bot.bot,
                "chat": {"id": ALLOWED, "type": "private"},
            }}]
            assert await runtime.process_one_outbox()
            receipt = store.delivery_receipt("telegram-forward:current")
            assert receipt["state"] == "delivered"
            assert receipt["provider_receipt"]["repeated_from"]["revision"] == checked["revision"]
            queue("before-edit")
        else:
            assert description("owner")["code"] == "owner_bot_cannot_repost"
            assert cached()[1] == ""  # the relay keeps reaction context, no descriptions for reposts

        edit_at = DATE + 60
        connector.receive(lane, _article(3, "hidden-edit", words="Hidden edit words", kind="edited_message",
                                        message_id=1, edit_date=edit_at, sender_chat=GROUP, forward_origin=ORIGIN))
        assert store.inbox_event(source(lane, 3)) is None
        assert not await runtime.process_one_inbox()
        assert store.message_author(account, CHAT, 1, person=True) == (str(OTHER), False)
        assert store.inbox_record(source(lane, 1)) == frozen
        assert connector.host.events[0]["text"] == ARTICLE
        assert event_ids(connector) == [source(lane, 1), source(lane, 2)]
        assert _file_calls(bot) == [("getFile", "original"), ("download", "original")]
        words, retained = cached()
        assert words == ""
        if lane == "standalone":
            assert json.loads(retained) == {"stale_since": edit_at}
            assert description("fresh-after-edit")["code"] == "source_unknown"
            assert await runtime.process_one_outbox()
            failed = store.delivery_receipt("telegram-forward:before-edit")
            assert failed["state"] == "failed" and "source_unknown" in failed["error"]
            assert not failed.get("provider_receipt")
            assert bot.methods("forwardMessage") == [{"chat_id": str(ALLOWED), "from_chat_id": CHAT, "message_id": 1}]

            _save_list(connector, ALLOWED, OTHER)
            connector.receive(lane, _article(4, user=OTHER, words="Same second", kind="edited_message",
                                            message_id=1, edit_date=edit_at))
            assert description("tied-edit")["code"] == "source_unknown"
            connector.receive(lane, _article(5, user=OTHER, words="Fresh words", kind="edited_message",
                                            message_id=1, edit_date=edit_at + 1))
            fresh = description("later-edit")["retry_arguments"]["source"]
            assert fresh["revision"] != checked["revision"] and fresh["messages"][0]["text"] == "Fresh words"
        else:
            assert retained == ""
            # Relisting the author does not restore cleared words to the owner feed's future reaction context.
            _save_list(connector, ALLOWED, OTHER)
            connector.receive(lane, reaction(4, 1))
            await work_inbox(runtime, 1)
            target = connector.host.events[-1]["message"]["reaction"]["target"]
            assert target["author"]["platform_actor_id"] == str(OTHER) and "excerpt" not in target

    asyncio.run(exercise())
