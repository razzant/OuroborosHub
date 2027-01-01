"""A send answers with what became of its message; a bad end it did not see goes back to who sent it (0.18.0).

The registered tools, both bots' runtimes and their stores are the real ones. The tool runs in a thread of its own, as a
work's call does, while the test drives the runtime as the server does; only the tool's clock is the test's. Telegram and
the Host are scripted (test_owner_group_feed); data is synthetic.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import test_owner_group_feed as feed
from telegram_bot.delivery import undelivered_words
from telegram_bot.events import parse_telegram_update

plugin = feed.plugin
CustodyStore = feed.CustodyStore
TOOLS = sys.modules[f"{plugin.__name__}.telegram_bot.tools"]
RUNTIME = sys.modules[f"{plugin.__name__}.telegram_bot.runtime"]
BOT, OWNER_BOT, GROUP, OTHER = "2002", "1001", "-100500", "-100600"
WORDS = "**Hello** from [the lab](https://example.org)"
WORK = SimpleNamespace(task_id="work-1", task_metadata={})
RETURNS = {"presence_delivery_version": 1, "places_version": 1, "telegram_group_feed": 1,
           "presence_undelivered_return": 1}
NOTHING_NEW = "Nothing new was queued; this is about the message saved before under this request_id."
AGAIN = "It is not tried again: a corrected message needs a new request_id."
MAYBE = "It may already have reached the person."


def look(why, **bot):
    lookup = ", ".join(f"{key}={value!r}" for key, value in {"operation": "send", "request_id": "r", **bot}.items())
    return f"{why}: telegram_receipt({lookup}) reads what Telegram did."


QUEUED = "Telegram has not confirmed it yet; it goes out by itself when it can"
READ_IT = look(QUEUED)
UNREAD = look("The message is saved, but its state could not be read now")


def locked(*_args):
    raise sqlite3.OperationalError("database is locked")


class Telegram(feed._FakeTelegramTransport):
    """``answers`` to sendMessage, used up in order: Telegram's refusal code, or a failure once the request arrived."""

    def __init__(self):
        super().__init__(bot_id=int(BOT))
        self.answers = []

    async def post_json(self, url, payload, timeout_sec):
        answer = self.answers.pop(0) if self.answers and url.endswith("/sendMessage") else None
        accepted = await super().post_json(url, payload, timeout_sec)
        if isinstance(answer, int):
            return {"ok": False, "error_code": answer, "description": "Forbidden: bot was blocked by the user"}
        if answer is not None:
            raise answer
        return accepted


class Host(feed._ScriptedHostTransport):
    """``identity_caps`` may be an exception; ``lose_acks`` reports are recorded, but their answer is lost."""

    lose_acks = 0

    async def request_json(self, method, url, **kwargs):
        if url.endswith("/identity") and "/feed/" not in url and not isinstance(self.identity_caps, dict):
            raise self.identity_caps
        answer = await super().request_json(method, url, **kwargs)
        if url.endswith("/presence/delivery") and self.lose_acks:
            self.lose_acks -= 1
            raise OSError("the answer was lost after the Host recorded the report")
        return answer


class Scene:
    def __init__(self, root, monkeypatch):
        self.root, self.monkeypatch = root, monkeypatch
        self.telegram = Telegram()
        self.host = Host(identity_caps=RETURNS, feed_identity=feed._v2_identity(OWNER_BOT), owner_places={
            (OWNER_BOT, GROUP): {"place_id": "p-team", "connected_revision": 1, "label": "Team"}})
        self.start()

    def start(self):
        """One process of the skill, or its next one on the same files."""
        self.api = feed._FakeApi(self.root, bot_token=f"{BOT}:synthetic")
        plugin.register(self.api)
        self.bot, self.owner = plugin._RUNTIME, plugin._OWNER_RUNTIME
        self.bot.submitter.transport = self.owner.submitter.transport = self.host
        self.bot.client_factory = lambda token: feed.TelegramClient(token, transport=self.telegram)
        self.bot.store.release_own_leases()

    def activate_owner(self):
        async def activate():
            self.owner._activate_owner_client(await self.owner.owner_feed.identity())

        asyncio.run(activate())

    def send(self, *meanwhile, step=5.0, ctx=WORK, **arguments):
        """The tool's answer; each of ``meanwhile`` runs once the row is saved, as the server's process does. The tool's
        first pause ends when they are done, and every pause moves its clock ``step`` seconds."""
        call = {"chat_id": GROUP, "kind": "message", "text": WORDS, "request_id": "r", **arguments}
        store = self.owner.store if arguments.get("account_id") == OWNER_BOT else self.bot.store
        done, now, self.pauses = threading.Event(), [0.0], []

        def pause(seconds):
            assert done.wait(30), "the server's part never ended"
            self.pauses.append(seconds)
            now[0] += step

        self.monkeypatch.setattr(TOOLS, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=pause))
        self.monkeypatch.setattr(TOOLS, "OUTCOME_WAIT_SECONDS", TOOLS.shipped_wait_seconds)

        async def run():
            answer = asyncio.create_task(asyncio.to_thread(self.api.tools["telegram_send"][0], ctx, **call))
            if meanwhile:
                await feed._wait_until(lambda: store.delivery_receipt("telegram-send:r")["state"] != "not_found")
            for act in meanwhile:
                await act()
            done.set()
            return await answer

        return asyncio.run(run())

    def work(self, runtime=None, *, outbox_steps=4):
        """The rest of the row's life after the tool's answer: its call, then its reports."""
        runtime = runtime or self.bot

        async def run():
            for _ in range(outbox_steps):
                with sqlite3.connect(runtime.store.path) as db:
                    db.execute("UPDATE outbox SET available_at=0 WHERE state='pending'")
                if not await runtime.process_one_outbox():
                    break
            for _ in range(4):
                with sqlite3.connect(runtime.store.path) as db:
                    for delivery_id, raw in db.execute("SELECT delivery_id, reports_json FROM outbox").fetchall():
                        entries = [{**entry, "available_at": 1} for entry in json.loads(raw)]
                        db.execute("UPDATE outbox SET reports_json=?, report_due_at=MIN(report_due_at, 1) "
                                   "WHERE delivery_id=?", (json.dumps(entries), delivery_id))
                if not await runtime.process_one_delivery_report():
                    break
            assert not await runtime.process_one_delivery_report()

        asyncio.run(run())
        return [(report["part_id"], report["state"], report["message"].get("answered")) for report in self.host.reports]

    def marked(self, store=None):
        with sqlite3.connect((store or self.bot.store).path) as db:
            return [bool(row[0]) for row in db.execute("SELECT answered FROM outbox ORDER BY rowid")]


@pytest.fixture
def scene(tmp_path, monkeypatch):
    value = Scene(tmp_path / "state", monkeypatch)
    yield value
    value.api.unload_cb()


def named(**facts):
    return {"request_id": "r", "chat_id": GROUP, "kind": "message", **facts}


def spoken(scene):
    return [payload["text"] for method, payload in scene.telegram.calls if method == "sendMessage"]


# -- The answer ------------------------------------------------------------------------------------------------------

ENDS = pytest.mark.parametrize("telegram_said,state,note", [
    (None, "delivered", None), (403, "failed", AGAIN), (TimeoutError("lost"), "uncertain", MAYBE),
], ids=["delivered", "failed", "uncertain"])


def check_end(answer, state, note, telegram):
    if state == "delivered":
        assert answer == {"ok": True, "state": state, **named(), "confirmed_message_ids": [900 + len(telegram.calls)]}
        return
    assert answer == {"ok": False, "state": state, "note": note, **named(), "error": answer["error"]}
    assert ("(403): Forbidden: bot was blocked by the user" if state == "failed" else "TimeoutError") in answer["error"]


@ENDS
def test_the_answer_is_the_end_seen_during_the_wait(scene, telegram_said, state, note):
    scene.telegram.answers = [telegram_said]
    answer = scene.send(scene.bot.process_one_outbox)
    check_end(answer, state, note, scene.telegram)
    assert len(scene.pauses) <= 1  # an end is answered as soon as it is seen
    # The tool told that end itself, so nothing goes back.
    assert scene.marked() == [False]
    assert scene.work() == [("0" if state == "delivered" else "status", state, None)]


@ENDS
def test_an_end_between_the_last_look_and_the_mark_is_the_answer(scene, monkeypatch, telegram_said, state, note):
    scene.telegram.answers = [telegram_said]
    mark = CustodyStore.owe_bad_end

    def just_too_late(store, delivery_id):
        assert store.delivery_receipt(delivery_id)["state"] == "pending"  # what the last look saw
        assert asyncio.run(scene.bot.process_one_outbox())
        return mark(store, delivery_id)

    monkeypatch.setattr(CustodyStore, "owe_bad_end", just_too_late)
    check_end(scene.send(), state, note, scene.telegram)
    assert scene.marked() == [False]
    assert scene.work() == [("0" if state == "delivered" else "status", state, None)]


def test_an_open_message_is_looked_at_five_times_a_second_for_ten_seconds(scene):
    assert scene.send(step=0.2)["state"] == "queued"
    assert set(scene.pauses) == {0.2} and 49 <= len(scene.pauses) <= 51


def test_a_long_text_refused_midway_says_how_much_arrived(scene):
    text = "first part " * 300 + "\n\n" + "second part " * 300
    scene.telegram.answers = [None, 403]
    answer = scene.send(scene.bot.process_one_outbox, text=text)
    assert (answer["ok"], answer["state"], answer["note"]) == (
        False, "failed", f"Telegram confirmed 1 of its 2 parts. {AGAIN}")
    [arrived] = answer["confirmed_message_ids"]
    assert scene.work() == [("0", "delivered", None), ("status", "failed", None)]
    assert scene.host.reports[0]["message"]["message_id"] == arrived
    assert scene.host.reports[1]["text"].startswith("second part") and "first" not in scene.host.reports[1]["text"]


@pytest.mark.parametrize("identity_caps,ctx,met_its_bot,promised", [
    (RETURNS, WORK, True, True),
    (RETURNS, WORK, False, False),  # its bot is not known to it yet: it could still end without a report
    (RETURNS, SimpleNamespace(task_id=None, task_metadata={}), True, False),  # nobody to give it back to
    ({key: value for key, value in RETURNS.items() if key != "presence_undelivered_return"}, WORK, True, False),
    ({**RETURNS, "presence_undelivered_return": True}, WORK, True, False),  # a JSON true is not the capability
    (feed.PresenceHostHTTPError(500, "starting"), WORK, True, False),
], ids=["certain", "no-bot-yet", "no-work", "older-core", "not-the-integer", "no-answer"])
def test_the_return_is_promised_only_where_it_is_certain_and_every_open_row_is_marked(
        scene, identity_caps, ctx, met_its_bot, promised):
    scene.host.identity_caps = identity_caps
    scene.host.place_states[(BOT, GROUP)] = "silent"
    answer = scene.send(*([scene.bot.process_one_outbox] if met_its_bot else []), ctx=ctx)
    if met_its_bot:
        assert answer.pop("reason").startswith("Held: ")
    assert answer == {"ok": True, "state": "held" if met_its_bot else "queued",
                      "note": TOOLS.COMES_BACK if promised else READ_IT, **named()}
    assert scene.marked() == [True]


def arrived(store, update_id, *, chat=GROUP, topic=None, reaction=False, bot=BOT):
    """One update of a chat as this bot keeps it, received a known moment ago."""
    head = {"chat": {"id": int(chat), "type": "supergroup", "title": "Room"}, "date": 1_700_000_000 + update_id}
    update = ({"message_reaction": {**head, "message_id": 5, "user": {"id": 3, "is_bot": False, "first_name": "Ann"},
                                    "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "👍"}]}} if reaction else
              {"message": {**head, "message_id": update_id, "text": "hello", "from": {
                  "id": 3, "is_bot": False, "first_name": "Ann"},
                  **({"message_thread_id": topic, "is_topic_message": True} if topic else {})}})
    event = parse_telegram_update({"update_id": update_id, **update}, bot_account_id=bot, places=True, bot_username="bot")
    store.commit_update(update_id, event)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE inbox SET received_at=? WHERE update_id=?", (1_700_000_000 + update_id, update_id))
    return event


def test_other_work_that_writes_to_a_chat_learns_what_is_not_settled_there(scene, monkeypatch):
    """This bot's queue is seen by nobody else: people whose own turn was still to come were written to twice."""
    store, asked = scene.bot.store, itertools.count()

    def said(**call):
        return scene.send(request_id=f"r{next(asked)}", **call).get("in_this_chat")

    def one(at):
        return f"1 message of this chat, received 2023-11-14T22:13:{at}Z, is not settled yet: a turn may still answer it."

    # Until Telegram has confirmed which bot this is, nothing is said of its chats.
    first = arrived(store, 4)
    assert said() is None
    store.record_confirmed_bot(f"{BOT}:synthetic", BOT)
    # A reaction, another chat, another topic of this one and another bot's messages are not this.
    arrived(store, 2, chat=OTHER), arrived(store, 3, topic=7), arrived(store, 9, reaction=True), arrived(store, 8, bot="77")
    assert said() == one(24)
    arrived(store, 5)
    assert said() == ("2 messages of this chat, the oldest received 2023-11-14T22:13:24Z, are not settled yet: "
                      "a turn may still answer them.")
    assert said(topic_id="7") == one(23)
    # The chat's own turn needs no telling: what comes later reaches it, but not the work that grew out of it.
    begun = {"focus": {"conversation_key": first.conversation_key}, "presence": {"event": {
        "provider": "telegram", "account_id": BOT, "conversation_id": GROUP, "thread_id": "",
        "conversation_key": first.conversation_key, "source_event_id": first.source_event_id}}}
    assert said(ctx=SimpleNamespace(task_id="turn-1", task_metadata={**begun, "wake_cause": "focus"})) is None
    assert said(ctx=SimpleNamespace(task_id="work-2", task_metadata=begun)).startswith("2 messages of this chat")
    lease = store.claim_inbox()
    while lease.event_id != first.source_event_id:
        lease = store.claim_inbox()
    store.record_submission(first.source_event_id, binding_id="", turn_ref="turn-1", outcome="deferred", text="",
                            work_ref="", delivery_reporting_version=1, continuation_ref="turn-1")
    assert said() == ("A turn that a message of this chat began has not reported its end: it may still write there. "
                      + one(25))
    monkeypatch.setattr(CustodyStore, "chat_now", locked)
    answer = scene.send(request_id="last")
    assert (answer["ok"], answer["state"], "in_this_chat" in answer) == (True, "queued", False)


def test_the_promise_is_the_agreed_sentence():
    assert TOOLS.COMES_BACK == (
        "Queued; its outcome is not known yet. If it fails, or nobody can tell, that comes back here while this work "
        "runs, later to its room or its result.")


def test_a_live_call_is_answered_at_once_and_its_row_is_marked(scene):
    call = SimpleNamespace(task_id="work-1", task_metadata={"execution_transport": {"kind": "call"}})
    assert scene.send(ctx=call) == {"ok": True, "state": "queued", **named(), "note": READ_IT}
    assert scene.pauses == [] and scene.marked() == [True]


def test_a_message_whose_state_cannot_be_read_is_called_saved_and_its_bad_end_still_comes_back(scene, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(CustodyStore, "delivery_receipt", locked)
        answer = scene.send()
    assert answer == {"ok": True, "state": "saved", "note": UNREAD, **named()}
    scene.telegram.answers = [403]
    assert scene.work() == [("status", "failed", True)]


def test_an_end_that_cannot_be_read_back_is_not_called_queued(scene, monkeypatch):
    mark = CustodyStore.owe_bad_end

    def just_too_late(store, delivery_id):
        assert asyncio.run(scene.bot.process_one_outbox())
        patch.setattr(CustodyStore, "delivery_receipt", locked)
        return mark(store, delivery_id)

    with monkeypatch.context() as patch:
        patch.setattr(CustodyStore, "owe_bad_end", just_too_late)
        answer = scene.send()
    assert answer == {"ok": True, "state": "saved", "note": UNREAD, **named()} and scene.marked() == [False]


@pytest.mark.parametrize("text", ["[](https://example.org/plan)", "[\u200b](https://example.org/plan)",
                                  "[](https://example.org/__init__.py)", "```\n```"],
                         ids=["link-without-label", "invisible-label", "emphasis-in-url", "empty-code"])
def test_a_text_that_renders_to_nothing_is_refused_before_it_is_queued(scene, text):
    refused = scene.send(text=text)
    assert (refused["ok"], refused["code"]) == (False, "text_blank") and "Nothing was queued" in refused["error"]
    assert scene.marked() == []
    assert scene.send(scene.bot.process_one_outbox, text=text, markdown=False)["state"] == "delivered"
    assert spoken(scene) == [text]


@pytest.mark.parametrize("markdown", [True, False])
def test_format_controls_alone_are_blank_but_stay_in_visible_text(scene, markdown):
    assert scene.send(text="") == {"ok": False, "error": "text is required for a message"}
    for text in (" \t", " \u200b\u200d", "\ufe0f", "\U000e0100", "\u180b", "\u180c", "\u180d", "\u180f"):
        assert scene.send(text=text, markdown=markdown)["code"] == "text_blank"
    assert not scene.marked()
    words = "👩\u200d💻 one\u200btwo ✈\ufe0f"
    assert scene.send(scene.bot.process_one_outbox, text=words, markdown=markdown)["state"] == "delivered"
    assert spoken(scene) == [words]


def test_quotes_in_a_link_do_not_hide_its_label_or_the_following_text(scene):
    link = '[](https://example.org/?q="a"&x=)'
    assert scene.send(text=link)["code"] == "text_blank"
    words = '[plan](https://example.org/?q="a"&x=) is ready for you'
    assert scene.send(scene.bot.process_one_outbox, text=words)["state"] == "delivered"
    assert spoken(scene) == ['<a href="https://example.org/?q="a"&amp;x=">plan</a> is ready for you']


def test_blank_repeat_cannot_read_a_different_bot_or_conditional_send(scene):
    scene.bot.store.record_confirmed_bot(f"{BOT}:synthetic", BOT)
    for key, fields in [("rotated", {"_reporting": {"account_id": OWNER_BOT}}),
                        ("direct", {"account_id": BOT, plugin.OWNER_DM: {"conversation_id": GROUP}})]:
        scene.bot.store.enqueue_outbox("telegram-send:" + key, {"kind": "message", "chat_id": GROUP, **fields})
        answer = scene.send(request_id=key, text="\u200b", account_id=BOT)
        assert answer["code"] == "request_id_conflict" and "state" not in answer
    assert scene.marked() == [False, False]


def test_only_an_unbound_repeat_can_read_a_delivery_that_names_no_bot(scene):
    store = scene.bot.store
    store.record_confirmed_bot(scene.api.bot_token, BOT)
    store.enqueue_outbox("telegram-send:r", {"kind": "message", "chat_id": GROUP, "text": "Old"})
    lease = store.claim_outbox()
    assert store.mark_delivered(lease.delivery_id, attempts=lease.attempts,
                                provider_receipt={"kind": "message", "messages": [{"message_id": 12}]})
    event = feed.parse_telegram_update({"update_id": 1, "message": {
        "message_id": 13, "from": {"id": 55}, "chat": {"id": int(GROUP), "type": "supergroup"},
        "text": "Hi"}}, bot_account_id=BOT, places=True)
    store.commit_update(1, event)
    turn = SimpleNamespace(task_id="turn", task_metadata={"presence": {"event": event.to_dict()}})
    assert scene.api.tools["telegram_receipt"][0](request_id="r", account_id=BOT) == {"state": "not_found"}
    for text in (WORDS, "\u200b"):
        assert scene.send(text=text)["confirmed_message_ids"] == [12]
        for call in ({"account_id": BOT}, {"ctx": turn}):
            answer = scene.send(text=text, **call)
            assert answer["code"] == "request_id_conflict" and "state" not in answer
    assert scene.marked() == [False] and not spoken(scene)


def test_a_held_attempt_does_not_pin_an_unnamed_send_after_a_bot_change(scene):
    scene.host.place_states[(BOT, GROUP)] = "silent"
    assert scene.send(scene.bot.process_one_outbox)["state"] == "held"
    saved = scene.bot.store.outbox_payload("telegram-send:r")
    assert saved["_reporting"]["account_id"] == BOT and not scene.bot._pinned_account(saved)
    scene.api.bot_token = "3003:synthetic"
    scene.bot.store.record_confirmed_bot(scene.api.bot_token, "3003")
    scene.telegram.bot_id = 3003
    assert scene.send(account_id="3003")["code"] == "request_id_conflict"
    assert scene.send()["state"] == "held"
    assert scene.bot.store.outbox_payload("telegram-send:r") == saved
    scene.work()
    assert not feed.owner_store_exists(scene.root)  # a missing store neither blocks the change nor gets created
    assert scene.bot.recorded_bot() == "3003" and len(spoken(scene)) == 1
    assert scene.host.reports[0]["account_id"] == "3003"
    assert scene.send(account_id="3003")["state"] == "delivered"
    assert scene.api.tools["telegram_receipt"][0](request_id="r", account_id=BOT) == {"state": "not_found"}


@pytest.mark.parametrize("fault", [None, "stat", "read"], ids=["readable", "stat", "read"])
def test_a_held_send_cannot_reuse_the_replacement_bots_owner_report(scene, monkeypatch, fault):
    scene.activate_owner()
    assert scene.send(scene.owner.process_one_outbox, account_id=OWNER_BOT)["state"] == "delivered"
    assert scene.work(scene.owner) == [("0", "delivered", None)]
    scene.bot.store.record_confirmed_bot(scene.api.bot_token, BOT)
    scene.host.place_states[(BOT, GROUP)] = "silent"
    assert scene.send(scene.bot.process_one_outbox)["state"] == "held"
    scene.host.feed_identity = feed._v2_identity("3003")
    scene.activate_owner()
    scene.api.bot_token = f"{OWNER_BOT}:synthetic"
    scene.telegram.bot_id = int(OWNER_BOT)
    if fault:
        threads = []

        def unreadable_stat():
            raise PermissionError("cannot inspect the other store")

        def other_store(root):
            threads.append(threading.get_ident())
            if fault == "stat":
                return SimpleNamespace(stat=unreadable_stat, is_file=lambda: False)
            return feed.owner_store_path(root)

        with monkeypatch.context() as patch:
            patch.setattr(TOOLS, "owner_store_path", other_store)
            if fault == "read":
                patch.setattr(scene.owner.store, "delivery_receipt", locked)
                scene.host.place_states[(OWNER_BOT, GROUP)] = "silent"  # even another hold could save the wrong key
            assert scene.work(outbox_steps=1) == [("0", "delivered", None)]
            row = scene.bot.store.delivery_receipt("telegram-send:r")
            assert (row["state"], row["attempts"], row["delivery_reporting"]["account_id"]) == ("pending", 1, BOT)
            assert "delivery history is unavailable" in row["error"] and not spoken(scene)
            assert threads and threading.get_ident() not in threads
        scene.host.place_states.clear()
    assert scene.work() == [("0", "delivered", None), ("status", "failed", True)]
    assert [r["account_id"] for r in scene.host.reports] == [OWNER_BOT, BOT]
    assert len(scene.host.feed_calls) == 1 and not spoken(scene)
    receipt = scene.api.tools["telegram_receipt"][0]
    assert receipt(request_id="r", account_id=OWNER_BOT)["state"] == "delivered"
    assert "already used the request ID in its other role" in receipt(request_id="r", account_id=BOT)["error"]
    assert scene.send(account_id=OWNER_BOT)["code"] == "request_id_conflict"


def test_an_unreadable_other_role_fails_the_bot_change_and_releases_the_chat(scene, monkeypatch):
    scene.host.place_states[(BOT, GROUP)] = "silent"
    assert scene.send(scene.bot.process_one_outbox)["state"] == "held"
    scene.api.bot_token = "3003:synthetic"
    scene.telegram.bot_id = 3003
    monkeypatch.setattr(scene.owner.store, "delivery_receipt", locked)
    assert scene.send(request_id="next", text="Next")["state"] == "queued"

    limit = RUNTIME._MAX_OUTBOX_ATTEMPTS
    assert scene.work(outbox_steps=limit) == [("status", "failed", True)]
    row = scene.bot.store.delivery_receipt("telegram-send:r")
    assert (row["state"], row["attempts"], row["delivery_reporting"]["account_id"]) == ("failed", limit, BOT)
    assert "delivery history is unavailable" in row["error"] and not spoken(scene)
    [report] = scene.host.reports
    assert (report["account_id"], report["delivery_id"]) == (BOT, "telegram-send:r")
    assert report["message"]["error"] == row["error"]

    assert scene.work() == [("status", "failed", True), ("0", "delivered", None)]
    assert spoken(scene) == ["Next"]


def test_an_old_files_sender_can_contradict_the_reporting_bot(scene):
    scene.bot.store.record_confirmed_bot(scene.api.bot_token, BOT)
    scene.bot.store.enqueue_outbox("telegram-send:r", {
        "kind": "document", "chat_id": GROUP, "_reporting": {"version": 1, "account_id": BOT},
        "_sent_media": {"message_id": 42, "from": {"id": 3003, "is_bot": True}}})
    scene.work()
    assert scene.send()["confirmed_message_ids"] == [42]
    assert scene.send(account_id=BOT)["code"] == "request_id_conflict"
    assert scene.api.tools["telegram_receipt"][0](request_id="r", account_id=BOT) == {"state": "not_found"}
    assert not scene.telegram.calls


def test_a_stored_success_that_sent_nothing_is_not_shown_as_delivered(scene):
    """Before 0.18.0 such a text was queued, and its row ended delivered without one message."""
    scene.bot.store.enqueue_outbox("telegram-send:r", {
        "kind": "message", "chat_id": GROUP, "text": "[](https://example.org/plan)", "_rendered_chunks": []})
    lease = scene.bot.store.claim_outbox()
    assert scene.bot.store.mark_delivered(lease.delivery_id, attempts=lease.attempts,
                                          provider_receipt={"kind": "message", "messages": []})
    assert scene.bot.store.status_snapshot()["outbox_delivered"] == 1  # the historical row itself stays intact
    assert scene.send() == {"ok": False, "state": "failed", "note": f"{NOTHING_NEW} {AGAIN}", **named(),
                            "error": "Nothing was sent: the rendered text is blank."}
    receipt = scene.api.tools["telegram_receipt"][0](WORK, request_id="r")
    assert (receipt["state"], receipt["delivered_at"]) == ("failed", "") and spoken(scene) == []


@pytest.mark.parametrize("telegram_said,state", [(None, "delivered"), (403, "failed"), ("open", "queued")])
def test_a_reused_request_id_queues_nothing_and_shows_the_saved_message(scene, telegram_said, state):
    if telegram_said != "open":
        scene.telegram.answers = [telegram_said]
        scene.send(scene.bot.process_one_outbox)
    else:  # its call ended before its answer, as a restart ends it: the row is saved and not marked
        scene.bot.store.enqueue_outbox("telegram-send:r", {"kind": "message", "chat_id": GROUP, "text": WORDS})
    again = scene.send(text="Something else")
    assert again == {
        "ok": state != "failed", "state": state,
        "note": " ".join([NOTHING_NEW, *{"failed": [AGAIN], "queued": [READ_IT]}.get(state, [])]), **named(), **(
            {"confirmed_message_ids": again.get("confirmed_message_ids")} if state == "delivered" else
            {"error": again.get("error")} if state == "failed" else {})}
    assert list(again)[:3] == ["ok", "state", "note"]  # that this call's own words were not queued is read first
    assert scene.pauses == [] and scene.marked() == [False]  # one row, and no promise about another call's message
    assert len(spoken(scene)) == (state != "queued")


@pytest.mark.parametrize("elsewhere", [{"chat_id": OTHER}, {"topic_id": "7"}], ids=["another-chat", "another-topic"])
def test_a_request_id_of_another_conversation_is_a_conflict_that_shows_nothing_of_it(scene, elsewhere):
    scene.host.place_states[(BOT, GROUP)] = "silent"
    assert scene.send(scene.bot.process_one_outbox)["state"] == "held"
    assert scene.send(**elsewhere) == {
        "ok": False, "code": "request_id_conflict",
        "error": "This request ID belongs to a different saved send. No new send was queued."}
    assert scene.marked() == [True]


@pytest.mark.parametrize("now,kept_for,separate,conflict", [
    (OWNER_BOT, OWNER_BOT, BOT, True),  # the separate bot became the owner's
    (BOT, BOT, BOT, True),  # or the owner's bot the separate one
    (OWNER_BOT, BOT, BOT, False),
    (BOT, OWNER_BOT, BOT, False),
    (OWNER_BOT, "", BOT, False),  # not sent yet: it goes through today's separate bot
    (OWNER_BOT, "", "", True),  # and nobody can say which bot that is
], ids=["was-separate", "was-the-owners", "two-bots", "two-bots-reversed", "unsent", "unsent-by-an-unknown-bot"])
def test_a_request_id_the_same_bot_used_in_its_other_role_is_a_conflict(scene, now, kept_for, separate, conflict):
    """The Host knows a message by its bot and ID, whatever the role: it would refuse the report of a second one."""
    scene.activate_owner()
    if separate:
        scene.bot.store.record_confirmed_bot(f"{BOT}:synthetic", separate)
    here, other = (scene.owner.store, scene.bot.store) if now == OWNER_BOT else (scene.bot.store, scene.owner.store)
    earlier = {"kind": "message", "chat_id": OTHER, "text": "Before", "_reporting": {"version": 1, "account_id": kept_for}}
    other.enqueue_outbox("telegram-send:r", earlier)
    answer = scene.send(account_id=now)
    if not conflict:
        assert answer["state"] == "queued" and scene.marked(here) == [True]
        return
    assert answer == {"ok": False, "code": "request_id_conflict",
                      "error": "This request ID belongs to a different saved send. No new send was queued."}
    assert scene.marked(here) == []
    # 0.17.1 queued such an ID in both stores: the message of this role is still answered as the same one.
    here.enqueue_outbox("telegram-send:r", {**earlier, "chat_id": GROUP, "_reporting": {"version": 1, "account_id": now}})
    assert scene.send(account_id=now)["note"].startswith(NOTHING_NEW)


def test_the_other_role_stops_no_send_with_a_fresh_id_or_while_its_store_cannot_be_read(scene, monkeypatch):
    monkeypatch.setattr(scene.owner.store, "delivery_receipt", locked)
    assert scene.send()["state"] == "queued"
    monkeypatch.setattr(plugin, "used_in_other_role", None)  # not even asked: a call of it would raise
    assert scene.send(request_id="")["state"] == "queued"


def test_a_delivered_message_kept_without_its_id_is_shown_without_one(scene):
    """A version before 0.12.1 kept any ok answer of Telegram's."""
    scene.bot.store.enqueue_outbox("telegram-send:r", {"kind": "photo", "chat_id": GROUP, "caption": "A view"})
    with sqlite3.connect(scene.bot.store.path) as db:
        db.execute("UPDATE outbox SET state='delivered', provider_receipt_json=?",
                   (json.dumps({"kind": "photo", "message": {"ok": True}}),))
    assert scene.send() == {"ok": True, "state": "delivered", "note": NOTHING_NEW, **named(kind="photo")}


# -- What comes back ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("telegram_said,reported", [
    (403, ("status", "failed", True)), (TimeoutError("lost"), ("status", "uncertain", True)),
    (None, ("0", "delivered", None)),
], ids=["failed", "uncertain", "delivered"])
def test_a_bad_end_after_the_answer_carries_the_mark_and_a_good_one_none(scene, telegram_said, reported):
    scene.host.place_states[(BOT, GROUP)] = "silent"
    assert scene.send(scene.bot.process_one_outbox)["note"] == TOOLS.COMES_BACK
    scene.host.place_states.clear()
    scene.telegram.answers = [telegram_said]
    scene.host.lose_acks = 4  # every try of this process: the Host records it, and its answer is lost
    assert scene.work() == [reported] * 4
    scene.api.unload_cb()
    scene.start()
    assert scene.work() == [reported] * 5 == scene.work()  # acknowledged after the restart: nothing more leaves
    report = scene.host.reports[0]
    # The same facts every time, or the Host would refuse them as a conflict; and as the commit that ended the row wrote
    # them, so an older copy that only reports them after a rollback says the same.
    stored = scene.bot.store.delivery_receipt("telegram-send:r")["history_reports"]
    assert [entry["payload"] for entry in stored] == [report] and scene.host.reports == [report] * 5
    if reported[2]:
        assert (report["text"], report["format"]) == (WORDS, "markdown")
        assert report["message"]["error"] and report["origin"] == {"kind": "tool", "task_id": "work-1"}
        validate = pytest.importorskip("ouroboros.presence_delivery").validate_delivery
        assert validate(report) == report  # an older Ouroboros keeps the mark as one more fact of the message


def test_the_owners_bot_promises_from_its_own_row_and_a_look_at_it_names_that_bot(scene):
    scene.host.owner_places[(OWNER_BOT, GROUP)]["state"] = "silent"
    scene.activate_owner()
    held = {"ok": True, "state": "held", **named(account_id=OWNER_BOT), "reason": "Held: Team is silent"}
    assert scene.send(scene.owner.process_one_outbox, account_id=OWNER_BOT) == {**held, "note": TOOLS.COMES_BACK}
    assert scene.marked(scene.owner.store) == [True] and scene.marked() == []  # the separate bot had no part in it
    assert scene.send(account_id=OWNER_BOT) == {
        **held, "note": f"{NOTHING_NEW} {look(QUEUED, account_id=OWNER_BOT)}"}
    scene.host.owner_places[(OWNER_BOT, GROUP)]["state"] = "active"
    scene.host.call_handler = lambda _body: feed.PresenceHostHTTPError(
        403, "refused", {"ok": False, "error_code": 403, "description": "Forbidden: bot was kicked"})
    assert scene.work(scene.owner) == [("status", "failed", True)]
    assert scene.host.reports[0]["account_id"] == OWNER_BOT


@pytest.mark.parametrize("payload,expected", [
    ({"kind": "message", "text": WORDS, "markdown": True}, (WORDS, "markdown")),
    ({"kind": "message", "text": "*as is*", "markdown": False}, ("*as is*", "plain")),
    ({"kind": "message", "text": "all", "_sent_messages": [{"message_id": 1}], "_rendered_chunks": [
        {"text": "one", "parse_mode": "HTML"}, {"text": "<b>two</b> &amp; 2", "parse_mode": "HTML"},
        {"text": "<3", "parse_mode": ""}]}, ("two & 2\n\n<3", "plain")),
    ({"kind": "photo", "caption": "A view", "markdown": True, "file_path": "/x/view.jpg"}, ("A view", "markdown")),
    ({"kind": "document", "caption": "", "markdown": True, "file_path": "/x/a.pdf"}, ("", "")),
    ({"kind": "album", "markdown": True, "items": [{"caption": "one"}, {"caption": ""}, {"caption": "two"}]},
     ("one\ntwo", "markdown")),
], ids=["text", "literal", "after-a-confirmed-part", "file", "file-without-words", "album"])
def test_a_failed_report_carries_the_words_that_did_not_arrive(payload, expected):
    assert undelivered_words(payload) == expected


# -- Older stores and older copies -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("before_direct_states", [False, True], ids=["0.17", "before-0.14.1"])
def test_an_older_store_opens_with_its_rows(tmp_path, before_direct_states):
    path = tmp_path / "custody.sqlite3"
    CustodyStore(path).close()
    with sqlite3.connect(path) as db:
        if before_direct_states:
            [(table,)] = db.execute("SELECT sql FROM sqlite_master WHERE name='outbox'").fetchall()
            db.execute("DROP TABLE outbox")
            db.execute(table.replace("'direct_pending','direct_leased',", ""))
        db.execute("ALTER TABLE outbox DROP COLUMN answered")
        db.execute("INSERT INTO outbox(delivery_id, payload_json, state, available_at, created_at) "
                   "VALUES('telegram-send:old', ?, 'pending', 0, 1)", (json.dumps({"kind": "message", "chat_id": "1"}),))
    store = CustodyStore(path)
    assert store.delivery_receipt("telegram-send:old")["state"] == "pending"
    assert store.owe_bad_end("telegram-send:old")
    assert store.claim_outbox().delivery_id == "telegram-send:old"
    store.close()


def test_an_older_copy_still_queues_and_sends_on_this_store(scene):
    """After a rollback 0.17.1 writes its own statements, repeated here, into the store this version opened."""
    scene.send()
    now = time.time()
    with sqlite3.connect(scene.bot.store.path) as db:
        db.execute("INSERT OR IGNORE INTO outbox(delivery_id, payload_json, state, attempts, available_at, created_at) "
                   "VALUES (?, ?, ?, 0, ?, ?)",
                   ("telegram-send:rolled-back", json.dumps({"kind": "message", "chat_id": GROUP, "text": "Later"}),
                    "pending", now, now))
    assert scene.marked() == [True, False]
    scene.work()
    assert spoken(scene) == ['<b>Hello</b> from <a href="https://example.org">the lab</a>', "Later"]
