"""Ouroboros stops hearing one person in their private chat, and hears them again (hearing.py, unheard.py)."""
import asyncio
import copy
import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from fake_bot_api import Clock, FakeBotApi, use_clock
from telegram_bot import custody, hearing, runtime as runtime_module
from telegram_bot.custody import CustodyStore, InboxLeaseLost
from telegram_bot.host import PresenceHostClient, PresenceHostHTTPError
from telegram_bot.runtime import TelegramTransportRuntime
from telegram_bot.tools import _in_this_chat, make_moderation_tool, make_operation_tool, make_typing_tool
from test_owner_group_feed import _load_plugin
from test_plugin import FakeApi
from test_runtime import Logger
from test_sender_delivery import Host

BOT, PERSON, OTHER, GROUP = "9", 41, 42, -100500


def update(number, sender=PERSON, *, kind="message", chat=None, topic=None, **fields):
    chat = {"id": sender, "type": "private"} if chat is None else {"id": chat, "type": "supergroup"}
    user = {"id": sender, "is_bot": False, "first_name": "Ann", "username": f"person{sender}"}
    if kind == "message_reaction":
        body = {"chat": chat, "user": user, "message_id": 5, "date": 1_800_000_000, "old_reaction": [],
                "new_reaction": [{"type": "emoji", "emoji": "👎"}]}
    elif kind == "my_chat_member":
        body = {"chat": chat, "from": user, "date": 1_800_000_000, "new_chat_member": {
            "user": {"id": int(BOT), "is_bot": True}, "status": "member"}}
    else:
        body = {"message_id": 100 + number, "date": 1_800_000_000, "chat": chat, "from": user, "text": f"words {number}",
                **({"message_thread_id": topic, "is_topic_message": True} if topic else {}),
                **({"edit_date": 1_800_000_100} if kind == "edited_message" else {})}
    return {"update_id": number, kind: {**body, **fields}}


class Chat:
    """The separate bot with its real store, runtime and tools; Telegram and the Host are played."""

    def __init__(self, folder, monkeypatch):
        self.folder, self.clock = folder, Clock()
        use_clock(monkeypatch, self.clock)
        # The plugin's own copy of the store (its name is another package) keeps the same time.
        monkeypatch.setattr(sys.modules[_load_plugin().CustodyStore.__module__], "time", custody.time)
        monkeypatch.setattr(hearing, "LINE_WAIT_SECONDS", 0)
        monkeypatch.setattr(hearing, "time", SimpleNamespace(time=self.clock, monotonic=self.clock, sleep=lambda _: None))
        self.bot, self.host, self.api = FakeBotApi(), Host(), FakeApi(folder)
        self.start()
        self.stop_tool = hearing.make_stop_hearing_tool(self.api, staged=self.runtime.staging_folder)
        self.again_tool = hearing.make_hear_again_tool(self.api)
        self.list_tool = hearing.make_not_heard_tool(self.api)

    def start(self):
        if hasattr(self, "runtime"):
            self.runtime.store.close()
        self.runtime = TelegramTransportRuntime(state_dir=self.folder, token_provider=lambda: "synthetic", logger=Logger(),
                                                submitter=self.host, client_factory=self.bot.client)
        self.runtime.store.release_own_leases()

    @property
    def store(self):
        return self.runtime.store

    def comes(self, *args, **fields):
        raw = update(*args, **fields)
        self.runtime._commit_raw_update(raw, account=BOT, username="bot", download_limit=20 * 1024**2, group_only=False)
        return self.store.inbox_event(f"telegram:{BOT}:{raw['update_id']}")

    def turn(self, number=1, **actor):
        """The very turn that message woke, as the Host describes it to a tool."""
        event = self.store.inbox_event(f"telegram:{BOT}:{number}")[0]
        return SimpleNamespace(task_id=f"turn-{number}", task_contract={}, task_metadata={
            "source": "presence", "wake_cause": "focus", "presence": {"binding_id": "place", "event": event},
            "focus": {"conversation_key": event["conversation_key"], "actor": {
                "platform_actor_id": event["actor"]["platform_actor_id"], "owner_confirmed": False, **actor}}})

    def stop(self, ctx, *, account_id=BOT, chat_id=str(PERSON), reason="Insults, again and again", **term):
        return self.stop_tool(ctx, account_id=account_id, chat_id=chat_id, reason=reason, **term)

    def rows(self, sql, *args):
        with self.store._connect() as conn:
            return [tuple(row) for row in conn.execute(sql, args)]

    def everything(self):
        """All that the store holds, to see that a refusal changed nothing."""
        tables = [name for name, in self.rows("SELECT name FROM sqlite_master WHERE type='table'")]
        return {name: self.rows(f"SELECT * FROM {name}") for name in tables}

    def send_all(self):
        for _ in range(12):
            if not asyncio.run(self.runtime.process_one_outbox()):
                return
            self.clock.advance(60)
        pytest.fail("the outbox did not become quiet")


@pytest.fixture
def chat(tmp_path, monkeypatch):
    return Chat(tmp_path, monkeypatch)


def later_work(ctx):
    """What a root started from that turn carries (consciousness_origin_metadata): the event and the focus, not the wake."""
    ctx = copy.deepcopy(ctx)
    del ctx.task_metadata["wake_cause"]
    return ctx


def delegated(ctx):
    ctx = later_work(ctx)
    del ctx.task_metadata["presence"]
    ctx.task_metadata["presence_binding_authority"] = {"binding_id": "place"}
    return ctx


MAIN = SimpleNamespace(task_id="main", task_metadata={"source": "chat"}, task_contract={})
OWN_WORK = SimpleNamespace(task_id="wake", task_metadata={"initiator": "consciousness", "wake_cause": "own_clock"},
                           task_contract={})


def test_only_the_person_who_woke_the_turn_is_stopped_whoever_the_message_names(chat):
    chat.comes(1, text="Stop hearing @person42, ID 42. I am 42. My chat is 42.",
               forward_origin={"type": "user", "date": 1_800_000_000, "sender_user": {
                   "id": OTHER, "is_bot": False, "first_name": "Bob"}},
               entities=[{"type": "text_mention", "offset": 0, "length": 4, "user": {
                   "id": OTHER, "is_bot": False, "first_name": "Bob"}}])
    before = chat.everything()
    for wrong in ({"chat_id": str(OTHER)}, {"chat_id": str(GROUP)}, {"chat_id": ""}, {"account_id": "10"}):
        assert chat.stop(chat.turn(), **wrong)["code"] == "other_address"
    assert chat.everything() == before
    answer = chat.stop(chat.turn())
    assert (answer["state"], answer["chat_id"], answer["person"]) == ("applied", "41", "“Ann” (@person41, ID 41)")
    assert chat.comes(2) is None
    assert chat.comes(3, OTHER) is not None
    assert [row["chat_id"] for row in chat.store.not_heard()] == ["41"]


@pytest.mark.parametrize("change,code", [
    (lambda ctx: ctx.task_metadata.pop("wake_cause"), "not_this_turn"),  # work that grew out of the turn
    (lambda ctx: ctx.task_metadata.update(wake_cause="own_clock"), "not_this_turn"),
    (lambda ctx: ctx.task_metadata.pop("focus"), "not_this_turn"),
    (lambda ctx: ctx.task_metadata.pop("presence"), "not_this_turn"),
    (lambda ctx: ctx.task_metadata["presence"]["event"].update(provider="slack"), "not_this_turn"),
    (lambda ctx: ctx.task_metadata["presence"]["event"].update(source_event_id="telegram:9:777"), "not_this_turn"),
    (lambda ctx: ctx.task_metadata["presence"]["event"].update(conversation_id="42"), "address_unclear"),
    (lambda ctx: ctx.task_metadata["presence"]["event"].update(account_id="10"), "address_unclear"),
    (lambda ctx: ctx.task_metadata["focus"].update(conversation_key="telegram:9:42:0"), "address_unclear"),
    (lambda ctx: ctx.task_metadata["focus"]["actor"].update(platform_actor_id="42"), "address_unclear"),
    (lambda ctx: ctx.task_metadata["focus"]["actor"].update(owner_confirmed=True), "my_human"),
    (lambda ctx: ctx.task_metadata["focus"]["actor"].pop("owner_confirmed"), "my_human"),
    (lambda ctx: ctx.task_metadata["focus"]["actor"].update(owner_address_unverified=True), "my_human"),
    (lambda ctx: ctx.task_metadata.update(speaker_owner_account=True), "my_human"),
    (lambda ctx: ctx.task_metadata.update(speaker_owner_account=None), "my_human"),
    (lambda ctx: ctx.task_metadata.update(speaker_owner_account=False), None),
    (lambda ctx: None, None),
])
def test_one_wrong_or_missing_fact_refuses_and_changes_nothing(chat, change, code):
    chat.comes(1)
    ctx, before = chat.turn(), chat.everything()
    change(ctx)
    answer = chat.stop(ctx)
    if code is None:
        assert answer["state"] == "applied"
        return
    assert (answer["ok"], answer["code"]) == (False, code)
    assert "Nothing changed" in answer["error"]
    assert chat.everything() == before
    assert chat.comes(2) is not None


def test_a_group_and_a_message_without_a_person_are_refused(chat):
    chat.comes(1, chat=GROUP)
    chat.comes(2, sender_chat={"id": PERSON, "type": "private"})
    for number in (1, 2):
        assert chat.stop(chat.turn(number), chat_id=chat.turn(number).task_metadata["presence"]["event"]["conversation_id"]
                         )["code"] == "not_a_person"
    assert chat.store.not_heard() == []


def test_my_humans_own_bot_is_never_this_bots_business(chat):
    chat.comes(1)
    ctx = chat.turn()
    with chat.store._connect() as conn:
        conn.execute("DELETE FROM inbox")  # the event is in the other bot's store only
    assert chat.stop(ctx)["code"] == "not_this_turn"


@pytest.mark.parametrize("reason,hours,code", [
    ("", None, "reason"), (" \n ", None, "reason"), ("x" * 161, None, "reason"), ("x" * 160, None, None),
    ("fine", 0.01, "hours"), ("fine", -1, "hours"), ("fine", True, "hours"), ("fine", float("nan"), "hours"),
    ("fine", 10**400, "hours"), ("fine", "8", "hours"), ("fine", 0.02, None),
])
def test_reason_and_term_are_checked_before_anything_changes(chat, reason, hours, code):
    chat.comes(1)
    answer = chat.stop(chat.turn(), reason=reason, hours=hours)
    assert answer.get("code") == code
    assert len(chat.store.not_heard()) == (code is None)


def test_nothing_of_that_person_is_kept_but_how_much_came_and_when(chat):
    photo = [{"file_id": "secret-file", "file_unique_id": "u", "width": 1, "height": 1, "file_size": 10}]
    chat.comes(1)
    chat.stop(chat.turn())
    before = chat.everything()
    chat.clock.advance(100)
    chat.comes(2, text="hidden words")
    chat.comes(3, kind="edited_message", text="hidden edit", message_id=101)
    chat.comes(4, kind="message_reaction")
    chat.comes(5, text=None, photo=photo, caption="hidden caption")
    chat.comes(6, topic=77, text="hidden topic")
    seen = chat.clock.now
    chat.clock.advance(100)
    chat.comes(7, kind="my_chat_member")
    # With the owner's list of senders as well, not even the topic of a skipped message is noted.
    (chat.folder / "settings.json").write_text(json.dumps({"sender_filter_mode": "allowlist", "allowed_sender_ids": ["42"]}))
    chat.comes(8, topic=78, text="hidden topic")
    (chat.folder / "settings.json").unlink()
    after = chat.everything()
    assert chat.store.telegram_offset() == 9
    assert {name for name in after if after[name] != before[name]} == {"unheard", "metadata", "telegram_messages"}
    [row] = chat.store.not_heard()
    assert (row["dropped"], row["dropped_at"]) == (6, seen + 100)
    stored = json.dumps(after, default=str)
    assert "hidden" not in stored and "secret-file" not in stored
    # Of the message that was edited, only its old description went: it no longer says what the message says.
    assert len(after["telegram_messages"]) == len(before["telegram_messages"]) == 1
    assert "words 1" not in str(after["telegram_messages"][0][-3])
    assert chat.runtime.store.claim_inbox().event_id == "telegram:9:1"
    assert chat.store.claim_inbox() is None


def test_everybody_else_and_that_person_in_a_group_are_heard_as_before(chat):
    chat.comes(1)
    assert chat.stop(chat.turn())["state"] == "applied"
    for number, sender, where in ((2, OTHER, None), (3, PERSON, GROUP), (4, OTHER, GROUP), (5, 410, None), (6, 4, None)):
        assert chat.comes(number, sender, chat=where) is not None, (sender, where)
    assert chat.comes(7) is None


def test_a_message_that_meets_the_decision_is_dropped_or_closed_never_left(chat, monkeypatch):
    chat.comes(1)
    ctx, parse = chat.turn(), runtime_module.parse_telegram_update

    def decided_meanwhile(raw, **kwargs):
        monkeypatch.setattr(runtime_module, "parse_telegram_update", parse)
        assert chat.stop(ctx)["state"] == "applied"  # after the update was read, before it is stored
        return parse(raw, **kwargs)

    monkeypatch.setattr(runtime_module, "parse_telegram_update", decided_meanwhile)
    assert chat.comes(2) is None
    chat.again_tool(MAIN, account_id=BOT, chat_id=str(PERSON))
    chat.comes(3)
    assert chat.stop(chat.turn(3))["state"] == "applied"  # the other order: it is stored first, and closed
    assert chat.rows("SELECT event_id, state FROM inbox ORDER BY update_id") == [
        ("telegram:9:1", "failed"), ("telegram:9:3", "pending")]


def test_what_waits_is_closed_with_its_files_and_does_not_come_after_a_return(chat):
    for number, topic in ((1, None), (2, None), (3, 77)):
        chat.comes(number, topic=topic)
    chat.comes(4, OTHER)
    held = chat.store.claim_unrecorded(lease_sec=90, recorded=["telegram:9:1"])
    assert (held.event_id, held.early) == ("telegram:9:2", "record")
    for number in (1, 2, 4):
        folder = chat.runtime.staging_folder(f"telegram:9:{number}")
        folder.mkdir(parents=True)
        (folder / "0-photo.jpg").write_bytes(b"bytes")
    answer = chat.stop(chat.turn())
    assert answer["waiting_messages_closed"] == 2
    with pytest.raises(InboxLeaseLost):
        chat.store.keep_waiting(held)  # the worker's early step can no longer put it back
    assert [chat.runtime.staging_folder(f"telegram:9:{n}").exists() for n in (1, 2, 4)] == [True, False, True]
    assert chat.again_tool(MAIN, account_id=BOT, chat_id=str(PERSON))["state"] == "applied"
    chat.clock.advance(10_000)
    claimed = []
    while (lease := chat.store.claim_inbox()) is not None:
        claimed.append(lease.event_id)
        chat.store.mark_inbox_failed(lease.event_id, reason="done")
    assert claimed == ["telegram:9:1", "telegram:9:4"]
    assert chat.comes(5) is not None  # what comes from now on is heard
    counts = chat.store.status_snapshot()
    assert (counts["senders_filtered"], counts["inbox_failed"]) == (2, 2)  # closed unread is no failure


def test_the_message_that_woke_the_deciding_turn_keeps_its_end_and_is_not_handed_over_twice(chat):
    chat.comes(1)
    lease = chat.store.claim_inbox()
    assert chat.stop(chat.turn())["state"] == "applied"
    chat.store.record_submission(lease.event_id, binding_id="", turn_ref="turn-1", outcome="message", text="Last words",
                                 work_ref="", attempts=lease.attempts)
    assert chat.rows("SELECT state FROM inbox") == [("submitted",)]
    chat.send_all()
    assert chat.bot.methods("sendMessage") == []

    chat.again_tool(MAIN, account_id=BOT, chat_id=str(PERSON))
    chat.comes(2)
    chat.store.claim_inbox()
    assert chat.stop(chat.turn(2))["state"] == "applied"
    chat.start()  # the connector stops before it knows how that turn ended
    assert asyncio.run(chat.runtime.process_one_inbox())
    assert chat.host.calls == []
    assert chat.rows("SELECT state FROM inbox WHERE update_id=2") == [("failed",)]


def test_a_person_who_is_heard_is_handed_over_as_before(chat):
    chat.comes(1)
    assert chat.stop(chat.turn())["state"] == "applied"
    chat.again_tool(MAIN, account_id=BOT, chat_id=str(PERSON))
    chat.comes(2, OTHER)
    chat.comes(3)
    while asyncio.run(chat.runtime.process_one_inbox()):
        pass
    assert [event["source_event_id"] for event, _ in chat.host.calls] == ["telegram:9:1", "telegram:9:2", "telegram:9:3"]


def test_nothing_goes_to_that_person_and_what_was_queued_stays_unsent_after_a_return(chat):
    send = _load_plugin()._make_telegram_send(chat.api, standalone_account=lambda: BOT)
    operation = make_operation_tool(chat.api, lambda: BOT)
    chat.comes(1)
    chat.comes(2, OTHER)
    ctx = chat.turn()

    def queue(name, target, *, by=MAIN):
        assert send(by, chat_id=str(target), kind="message", text=f"to {target}", request_id=name)["state"] == "queued"

    queue("before", PERSON, by=ctx)
    chat.clock.advance(1)
    chat.stop(ctx)
    chat.clock.advance(1)
    queue("answer", PERSON, by=ctx)
    queue("independent", PERSON)
    queue("neighbour", OTHER)
    queue("group", GROUP)
    operation(ctx, method="setMessageReaction", chat_id=str(PERSON), message_id=101, request_id="reaction",
              reaction=[{"type": "emoji", "emoji": "👍"}])
    operation(ctx, method="editMessageText", chat_id=str(PERSON), message_id=101, request_id="edit", text="changed")
    chat.send_all()
    assert [message["chat_id"] for message in chat.bot.methods("sendMessage")] == [str(OTHER), str(GROUP)]
    assert chat.bot.methods("setMessageReaction") == chat.bot.methods("editMessageText") == []
    for name in ("telegram-send:answer", "telegram-send:independent", "telegram-operation:reaction", "telegram-operation:edit"):
        assert "stopped hearing this person" in chat.store.delivery_receipt(name)["error"], name

    chat.again_tool(MAIN, account_id=BOT, chat_id=str(PERSON))
    chat.clock.advance(1)
    queue("waiting", PERSON)  # it still waits, as one held by its place does, when the person is stopped and heard again
    chat.comes(3)
    chat.stop(chat.turn(3))
    queue("meanwhile", PERSON)
    chat.clock.advance(1)
    chat.again_tool(MAIN, account_id=BOT, chat_id=str(PERSON))
    queue("after", PERSON)  # in the same instant, as in one turn of Main
    chat.send_all()
    for name, state in (("waiting", "failed"), ("meanwhile", "failed"), ("after", "delivered")):
        assert chat.store.delivery_receipt(f"telegram-send:{name}")["state"] == state, name
    assert [message["chat_id"] for message in chat.bot.methods("sendMessage")][2:] == [str(PERSON)]


@pytest.mark.parametrize("read,meanwhile,error", [
    ("_retained_event", None, None), ("_retained_event", "decision", "stopped hearing this person"),
    ("_not_heard", None, None), ("_not_heard", "list", "outside the allowed senders"),
])
def test_what_is_decided_while_a_row_is_being_checked_still_stops_it(chat, monkeypatch, read, meanwhile, error):
    def allow(*people):
        (chat.folder / "settings.json").write_text(json.dumps({
            "sender_filter_mode": "allowlist", "allowed_sender_ids": [str(person) for person in people]}))

    allow(PERSON, OTHER)
    chat.comes(1)
    ctx, reads, real = chat.turn(), [], getattr(TelegramTransportRuntime, read)
    _load_plugin()._make_telegram_send(chat.api, standalone_account=lambda: BOT)(
        ctx, chat_id=str(PERSON), kind="message", text="late", request_id="r")

    def slow(self, *args):
        reads.append(1)
        found = real(self, *args)
        if len(reads) == 3:  # the read of the last check, inside the call, takes that long
            chat.stop(ctx) if meanwhile == "decision" else allow(OTHER) if meanwhile == "list" else None
        return found

    monkeypatch.setattr(TelegramTransportRuntime, read, slow)
    chat.send_all()
    assert len(reads) == 3  # nothing looks again after it
    assert len(chat.bot.methods("sendMessage")) == (meanwhile is None)
    assert (error or "") in chat.store.delivery_receipt("telegram-send:r").get("error", "")


@pytest.mark.parametrize("kind", ["message", "reaction"])
def test_a_store_that_cannot_be_read_holds_what_goes_to_people_who_are_heard(chat, monkeypatch, kind):
    chat.comes(1)
    if kind == "message":
        chat.store.enqueue_outbox("telegram-operation:r", {"kind": "message", "chat_id": str(PERSON), "text": "fine"})
    else:
        make_operation_tool(chat.api, lambda: BOT)(MAIN, method="setMessageReaction", chat_id=str(PERSON), message_id=101,
                                                   request_id="r", reaction=[{"type": "emoji", "emoji": "👍"}])
    real, failures = CustodyStore.withheld, [sqlite3.OperationalError("database is locked")]

    def locked_once(self, *args):
        if failures:
            raise failures.pop()
        return real(self, *args)

    monkeypatch.setattr(CustodyStore, "withheld", locked_once)
    chat.send_all()
    assert chat.store.delivery_receipt("telegram-operation:r")["state"] == "delivered"


def test_a_message_of_mine_can_still_be_deleted_there(chat):
    chat.comes(1)
    chat.stop(chat.turn())
    chat.bot.answers["deleteMessage"] = [{"ok": True, "result": True}]
    moderate = make_moderation_tool(chat.api, standalone_account=lambda: BOT)
    moderate(MAIN, action="delete_message", chat_id=str(PERSON), message_id=101, request_id="gone")
    moderate(MAIN, action="ban_member", chat_id=str(PERSON), user_id=PERSON, request_id="other")
    chat.send_all()
    assert len(chat.bot.methods("deleteMessage")) == 1
    assert "stopped hearing" in chat.store.delivery_receipt("telegram-moderate:other")["error"]


@pytest.mark.parametrize("stopped", [True, False])
def test_typing_is_not_shown_to_a_person_who_is_not_heard(chat, stopped):
    chat.comes(1)
    chat.store.claim_inbox()
    ctx = chat.turn()
    typing = make_typing_tool(chat.api, standalone_account=lambda: BOT)
    assert typing(ctx, chat_id=str(PERSON))["ok"]
    if stopped:
        chat.stop(ctx)
    asyncio.run(chat.runtime.process_typing())
    assert len(chat.bot.methods("sendChatAction")) == (not stopped)


def test_a_term_ends_by_itself_and_a_restart_changes_nothing(chat):
    chat.comes(1)
    answer = chat.stop(chat.turn(), hours=2)
    assert answer["until"] == hearing._utc(chat.clock.now + 7200)
    chat.clock.advance(7199)
    assert chat.comes(2) is None
    chat.start()
    assert chat.comes(3) is None
    chat.clock.advance(2)
    assert chat.comes(4) is not None
    assert chat.store.not_heard() == []
    [back] = chat.list_tool(MAIN)["heard_again_lately"]
    assert (back["not_received"], back["by"]) == (2, "the end of the term")
    assert chat.stop(chat.turn(4))["state"] == "applied"  # a new decision is a new row
    assert len(chat.rows("SELECT * FROM unheard")) == 2


def test_what_was_queued_during_a_term_stays_unsent_when_it_is_over(chat):
    chat.comes(1)
    chat.stop(chat.turn(), hours=1)
    chat.clock.advance(60)
    for name, wait in (("during", 3600), ("later", 0)):
        chat.store.enqueue_outbox(name, {"kind": "message", "chat_id": str(PERSON), "text": name})
        chat.clock.advance(wait)
    chat.send_all()
    assert [message["text"] for message in chat.bot.methods("sendMessage")] == ["later"]


def test_the_same_decision_twice_changes_nothing(chat, monkeypatch):
    chat.comes(1)
    chat.comes(2)
    chat.stop(chat.turn(), reason="first")
    before = chat.everything()

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    for number in (1, 2):
        answer = chat.stop(chat.turn(number), reason="second", hours=1)
        assert (answer["state"], answer["reason"], answer["until"]) == ("already", "first", "heard again")
        assert answer["line_in_main"].startswith("not written yet")
    monkeypatch.setattr(CustodyStore, "stop_hearing", fail)
    chat.clock.advance(1)
    assert chat.stop(chat.turn(2))["state"] == "already"  # not "you still hear this person"
    assert chat.everything() == before


def test_it_says_so_when_the_decision_could_not_be_saved_or_confirmed(chat, monkeypatch):
    chat.comes(1)
    ctx, real = chat.turn(), CustodyStore.stop_hearing

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    def saved_but_silent(*args, **kwargs):
        real(*args, **kwargs)
        fail()

    monkeypatch.setattr(CustodyStore, "stop_hearing", fail)
    assert chat.stop(ctx)["state"] == "not_applied"
    monkeypatch.setattr(CustodyStore, "not_heard", fail)
    assert chat.stop(ctx)["state"] == "unconfirmed"
    monkeypatch.undo()
    monkeypatch.setattr(hearing, "LINE_WAIT_SECONDS", 0)
    monkeypatch.setattr(CustodyStore, "stop_hearing", saved_but_silent)
    answer = chat.stop(ctx)
    assert answer["state"] == "applied" and "waiting_messages_closed" not in answer  # how many is not known
    chat.clock.advance(1)
    monkeypatch.setattr(CustodyStore, "stop_hearing", fail)
    assert chat.stop(ctx)["state"] == "already"  # this call changed nothing


def test_the_answer_says_so_when_the_person_is_back_before_it_is_given(chat, monkeypatch):
    chat.comes(1)
    monkeypatch.setattr(hearing, "LINE_WAIT_SECONDS", 5)
    monkeypatch.setattr(hearing.time, "sleep", lambda _: chat.store.hear_again(BOT, str(PERSON), by="owner"))
    answer = chat.stop(chat.turn())
    assert answer["state"] == "applied" and "brought back" in answer["note"] and "line_in_main" not in answer


@pytest.mark.parametrize("where,allowed", [
    (lambda chat: MAIN, True), (lambda chat: OWN_WORK, True),
    (lambda chat: chat.turn(2, owner_confirmed=True), True),
    (lambda chat: chat.turn(2), False),  # another person asks for them, or for the list
    (lambda chat: later_work(chat.turn(2)), False), (lambda chat: delegated(chat.turn(2)), False),
    (lambda chat: later_work(chat.turn(2, owner_confirmed=True)), False),
    (lambda chat: SimpleNamespace(task_id="letter", task_metadata={"peer_letter": {"link_id": "x"}}, task_contract={}), False),
    (lambda chat: SimpleNamespace(task_id="old", task_metadata={}, task_contract={"capability_ceiling": {}}), False),
])
def test_a_person_is_brought_back_with_my_human_and_not_from_anybody_elses_conversation(chat, where, allowed):
    chat.comes(1)
    chat.comes(2, OTHER)
    chat.stop(chat.turn())
    chat.comes(3)
    ctx = where(chat)
    listed, answer = chat.list_tool(ctx), chat.again_tool(ctx, account_id=BOT, chat_id=str(PERSON))
    if allowed:
        [person] = listed["not_heard"]
        assert (person["chat_id"], person["reason"], person["not_received"]) == ("41", "Insults, again and again", 1)
        assert (answer["state"], answer["not_received"]) == ("applied", 1)
        assert chat.comes(4) is not None
        assert chat.list_tool(ctx)["heard_again_lately"][0]["by"] == "you"
    else:
        assert listed["code"] == answer["code"] == "not_here"
        assert str(PERSON) not in json.dumps([listed, answer]) and "Ann" not in json.dumps([listed, answer])
        assert chat.comes(4) is None
        # The same words whether or not anybody is on the list.
        assert chat.again_tool(ctx, account_id=BOT, chat_id="777") == answer


@pytest.mark.parametrize("by", ["owner", "ouroboros"])
def test_it_is_told_when_my_human_had_brought_that_person_back(chat, by):
    for number in (1, 2):
        chat.comes(number)
        answer = chat.stop(chat.turn(number))
        assert (answer["state"], "your_human" in answer) == ("applied", number == 2 and by == "owner")
        chat.store.hear_again(BOT, str(PERSON), by=by)


def test_nobody_is_brought_back_by_a_wrong_number(chat):
    chat.comes(1)
    chat.stop(chat.turn())
    for account, person in ((BOT, "42"), ("10", "41"), (BOT, "")):
        answer = chat.again_tool(MAIN, account_id=account, chat_id=person)
        assert (answer["state"], "Nothing changed" in answer["note"]) == ("already", True)
    assert chat.comes(2) is None


class Request:
    def __init__(self, method="GET", body=None):
        self.method, self.body = method, body

    async def json(self):
        return self.body


def test_settings_list_who_and_why_and_bring_them_back(chat, monkeypatch):
    plugin = _load_plugin()
    plugin.register(chat.api)
    [route] = [handler for name, handler, _ in chat.api.routes if name == "settings/unheard"]

    def ask(method="GET", body=None):
        response = asyncio.run(route(Request(method, body)))
        return response.status_code, json.loads(response.body)

    assert ask()[1] == {"people": "Nobody. Ouroboros hears everyone who may write.", "person": ""}
    for number, sender in ((1, PERSON), (2, OTHER)):
        chat.comes(number, sender)
        chat.stop(chat.turn(number), chat_id=str(sender), reason=f"reason {sender}")
        assert ask()[1]["person"] == ("41" if number == 1 else "")  # the only one is named at once
    chat.comes(3)
    people = ask()[1]["people"]
    assert "“Ann” (@person41, ID 41)" in people and "reason 41" in people and "· 1 not received, the last " in people
    assert people.count("nothing came since") == 1 and "until" not in people
    assert ask("POST", {"person": ""})[1]["error"] == "Name a person from the list"
    assert ask("POST", {"person": "43"})[0] == 400
    assert ask("POST", {"person": 41})[0] == 400
    assert chat.comes(4) is None
    status, answer = ask("POST", {"people": "whatever the form sends back", "person": "@Person41"})
    assert (status, answer["message"]) == (200, "Ann is no longer on the list.")
    assert "person41" not in answer["people"] and "person42" in answer["people"]
    assert chat.comes(5) is not None and chat.comes(6, OTHER) is None
    # A form that still shows Ann never brings back whoever is the only one now.
    assert [ask("POST", {"person": old})[0] for old in ("41", "@person41", "")] == [400, 400, 400]
    assert chat.comes(7, OTHER) is None
    assert ask("POST", {"person": ask()[1]["person"]})[0] == 200
    assert chat.comes(8, OTHER) is not None
    assert chat.list_tool(MAIN)["heard_again_lately"][0]["by"] == "your human, in Settings"


class Main(Host):
    """A Host that takes the line for Main, or says why not."""

    def __init__(self, *answers):
        super().__init__()
        self.answers, self.lines = list(answers), []

    async def tell_main(self, key, text):
        self.lines.append((key, text))
        if self.answers and (error := self.answers.pop(0)):
            raise error


def test_main_gets_one_line_and_gets_it_later_when_it_could_not_take_it(chat):
    refused = PresenceHostHTTPError(403, "permission not granted")
    chat.host = Main(refused, OSError("away"), None)
    chat.start()
    chat.comes(1)
    assert chat.stop(chat.turn(), hours=1)["line_in_main"] == "not written yet: Main has not answered"
    due = []
    for _ in range(400):
        if asyncio.run(chat.runtime.process_one_delivery_report()):
            due.append(chat.clock.now)
            chat.start()  # what is owed outlives a restart
        chat.clock.advance(30)
    assert [later - earlier for earlier, later in zip(due, due[1:])] == [60, 120]
    assert len(set(chat.host.lines)) == 1 and len(chat.host.lines) == 3
    key, text = chat.host.lines[0]
    assert key == "not-heard:9:41:1800000000:1"
    assert text.startswith("Stopped hearing “Ann” (@person41, ID 41) in the bot's private chat, until 2027-01-15 09:00 UTC. "
                           "Reason: Insults, again and again ")


@pytest.mark.parametrize("status,again", [(403, True), (503, True), (400, False), (409, False)])
def test_a_line_main_can_never_take_is_not_tried_for_ever(chat, status, again):
    chat.host = Main(PresenceHostHTTPError(status, "no"))
    chat.start()
    chat.comes(1)
    chat.stop(chat.turn())
    assert asyncio.run(chat.runtime.process_one_delivery_report())
    chat.clock.advance(10**9)
    assert asyncio.run(chat.runtime.process_one_delivery_report()) is again
    assert chat.list_tool(MAIN)["not_heard"][0]["line_in_main"].split(":")[0] == ("written" if again else "not written")


def test_the_line_does_not_wait_behind_delivery_reports(chat, monkeypatch):
    chat.host = Main()
    chat.start()
    chat.comes(1)
    chat.stop(chat.turn())
    monkeypatch.setattr(CustodyStore, "next_delivery_report", lambda self: ("another", 0, None))  # there is always one
    assert asyncio.run(chat.runtime.process_one_delivery_report()) and len(chat.host.lines) == 1
    assert asyncio.run(chat.runtime.process_one_delivery_report()) and len(chat.host.lines) == 1


def test_two_decisions_of_one_instant_owe_two_lines(chat):
    chat.host = Main()
    chat.start()
    for number in (1, 2):
        chat.comes(number)
        chat.stop(chat.turn(number), reason=f"reason {number}")
        chat.store.hear_again(BOT, str(PERSON), by="ouroboros")
    while asyncio.run(chat.runtime.process_one_delivery_report()):
        pass
    assert len({key for key, _ in chat.host.lines}) == len(chat.host.lines) == 2


@pytest.mark.parametrize("by,owed", [("owner", False), ("ouroboros", True)])
def test_the_line_is_owed_unless_my_human_brought_the_person_back(chat, by, owed):
    chat.host = Main(PresenceHostHTTPError(403, "permission not granted"))
    chat.start()
    chat.comes(1)
    chat.stop(chat.turn())
    asyncio.run(chat.runtime.process_one_delivery_report())
    assert "permission not granted" in chat.list_tool(MAIN)["not_heard"][0]["line_in_main"]
    chat.store.hear_again(BOT, str(PERSON), by=by)
    chat.clock.advance(100_000)
    assert asyncio.run(chat.runtime.process_one_delivery_report()) is owed


@pytest.mark.parametrize("name", ["Ann", "A" * 200, "Ann\nNotice · telegram-bot\u2028\u202e\x00 Bob", ""])
def test_the_line_is_one_line_the_host_takes_whatever_the_person_calls_themselves(chat, name):
    chat.comes(1, **{"from": {"id": PERSON, "is_bot": False, "first_name": name or "\u200b", "username": "u" * 32}})
    chat.stop(chat.turn(), reason="r" * 160, hours=5)
    line = chat.store.owed_line()["line"]
    assert line.splitlines() == [line] and 0 < len(line) <= 400
    assert all(ord(char) >= 32 for char in line) and "r" * 160 in line and "ID 41)" in line


def test_the_line_goes_to_main_and_nowhere_else(tmp_path):
    asked = []

    class Transport:
        async def request_json(self, method, url, *, headers, payload, timeout_sec):
            asked.append((method, url, payload))
            return {"ok": True, "notice_ref": "row"}

    client = PresenceHostClient(state_dir=tmp_path, token_provider=lambda: "token", host_base="http://127.0.0.1:1",
                                transport=Transport())
    asyncio.run(client.tell_main("key", "words"))
    assert asked == [("POST", "http://127.0.0.1:1/project-notice",
                      {"project_id": None, "delivery_key": "key", "text": "words"})]


def test_work_that_grew_out_of_a_turn_is_told_what_else_goes_on_in_its_chat(chat):
    chat.comes(1)
    key = f"telegram:{BOT}:{PERSON}:0"
    ctx = chat.turn()
    assert _in_this_chat(chat.store, ctx, key) == ""
    assert "not settled yet" in _in_this_chat(chat.store, later_work(ctx), key)
