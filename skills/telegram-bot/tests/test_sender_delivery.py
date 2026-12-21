"""Sender policy at actual delivery, using the queue and a synthetic Bot API."""
import asyncio
import json
import sys
import urllib.request
from types import SimpleNamespace

import pytest

import test_owner_group_feed as relay_tests
from fake_bot_api import Clock, FakeBotApi, use_clock
from telegram_bot import api as api_module
from telegram_bot import runtime as runtime_module
from telegram_bot.api import TelegramClient
from telegram_bot.custody import CALL_STARTED
from telegram_bot.events import parse_telegram_update
from telegram_bot.formatting import prepare_text
from telegram_bot.forwarding import EDIT_ACCOUNT, EDIT_BEGUN, EDIT_UNKNOWN
from telegram_bot.host import PresenceWorkResult
from telegram_bot.runtime import TelegramTransportRuntime
from telegram_bot.tools import make_operation_tool, make_react_tool, make_typing_tool
from test_owner_group_feed import _load_plugin
from test_plugin import FakeApi
from test_runtime import AcceptingSubmitter, Logger
from test_unknown_outcomes import Wire


CHAT = "-100500"
OTHER_CHAT = "-100600"
TOPIC = "23"
REMOVED, LISTED = 51, 67
BAD_HTML = {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"}


def _update(update_id, sender, *, is_bot=False):
    return {"update_id": update_id, "message": {
        "message_id": 100 + update_id, "message_thread_id": int(TOPIC), "is_topic_message": True,
        "date": 1_800_000_000, "text": "Synthetic question",
        "from": {"id": sender, "is_bot": is_bot, "first_name": "Reader"},
        "chat": {"id": int(CHAT), "type": "supergroup", "is_forum": True},
    }}


class Host(AcceptingSubmitter):
    places_version = 1
    delivery_reporting_status = "supported"
    delivery_reporting_version = 1
    presence_reaction_context = 1
    presence_explicit_completion = 1

    async def discover_delivery_support(self):
        return 1

    async def place_hold(self, account_id, conversation_id, thread_id=""):
        return ""

    async def poll(self, work_ref, binding_id):
        return PresenceWorkResult(status="completed", outcome="message", text="Late reply", work_ref=work_ref)


def _context(event, **fields):
    payload = {**event.to_dict(), **fields}
    return SimpleNamespace(task_id=f"turn-{payload['source_event_id']}", task_metadata={"presence": {"event": payload}})


class Scenario:
    def __init__(self, state_dir, monkeypatch):
        self.state_dir = state_dir
        self.clock = Clock()
        use_clock(monkeypatch, self.clock)
        self.bot, self.host = FakeBotApi(), Host()
        self.plugin = _load_plugin()
        self.api = FakeApi(state_dir)
        self.send = self.plugin._make_telegram_send(self.api, standalone_account=lambda: "9")
        self.restart()

    def restart(self):
        if hasattr(self, "runtime"):
            self.runtime.store.close()
        self.runtime = TelegramTransportRuntime(
            state_dir=self.state_dir, token_provider=lambda: "synthetic", logger=Logger(),
            submitter=self.host, client_factory=self.bot.client,
        )
        self.runtime.store.release_own_leases()

    @property
    def store(self):
        return self.runtime.store

    def policy(self, *sender_ids):
        (self.state_dir / "settings.json").write_text(json.dumps({
            "sender_filter_mode": "allowlist", "allowed_sender_ids": [str(value) for value in sender_ids],
        }), encoding="utf-8")

    def capture(self, update_id, sender, *, is_bot=False):
        update = _update(update_id, sender, is_bot=is_bot)
        event = parse_telegram_update(update, bot_account_id="9", places=True)
        self.runtime._commit_raw_update(update, account="9", username="fixture_bot",
                                        download_limit=20 * 1024**2, group_only=False)
        assert event and self.store.inbox_event(event.source_event_id) is not None
        return event

    def answer(self, event, *, text="Reply", late=False, anchor=None):
        lease = self.store.claim_inbox()
        assert lease and lease.event_id == event.source_event_id
        self.store.record_submission(
            lease.event_id, binding_id="", turn_ref=f"turn-{lease.event_id}",
            outcome="deferred" if late else "message" if text else "silent",
            work_ref=f"work-{lease.event_id}" if late else "", text="" if late else text,
            delivery_reporting_version=1, reply_anchor=anchor,
        )
        if late:
            assert asyncio.run(self.runtime.process_one_work())
        return f"presence:{lease.event_id}:{'work' if late else 'turn'}"

    def queue(self, ctx, request_id, *, chat=CHAT, topic=TOPIC, text="Tool reply", **kwargs):
        result = self.send(ctx, chat_id=chat, topic_id=topic, text=text, request_id=request_id, **kwargs)
        assert result.get("state") == "queued", result
        return f"telegram-send:{request_id}"

    def drain(self):
        for _ in range(12):
            if not asyncio.run(self.runtime.process_one_outbox()):
                return
            self.clock.advance(60)
        pytest.fail("Delivery queue did not become quiet")

    def assert_unsent(self, delivery):
        receipt = self.store.delivery_receipt(delivery)
        assert receipt["state"] == "failed", receipt
        assert not receipt.get("provider_receipt"), receipt


@pytest.fixture
def scene(tmp_path, monkeypatch):
    return Scenario(tmp_path, monkeypatch)


@pytest.mark.parametrize("late", [False, True], ids=["automatic", "late"])
@pytest.mark.parametrize("keep", [LISTED, REMOVED], ids=["removed", "listed"])
def test_queued_presence_answer_uses_current_policy_after_worker_restart(scene, late, keep):
    scene.policy(REMOVED, LISTED)
    delivery = scene.answer(scene.capture(1, REMOVED), late=late)
    scene.policy(keep)
    scene.restart()
    scene.drain()
    sent = scene.bot.methods("sendMessage")
    if keep == REMOVED:
        [message] = sent
        assert message["text"] == ("Late reply" if late else "Reply")
        assert message["reply_parameters"]["message_id"] == 101
        assert scene.store.delivery_receipt(delivery)["state"] == "delivered"
    else:
        assert sent == []
        scene.assert_unsent(delivery)
        scene.policy(REMOVED, LISTED)
        scene.restart()
        scene.drain()
        assert scene.bot.methods("sendMessage") == []  # a skipped row is terminal, even if this sender returns


@pytest.mark.parametrize("drop", ["source", "anchor", None], ids=["source-removed", "anchor-removed", "both-listed"])
def test_reply_to_another_captured_message_checks_source_and_actual_anchor(scene, drop):
    scene.policy(REMOVED, LISTED)
    source = scene.capture(1, LISTED)
    anchor = scene.capture(2, REMOVED)
    delivery = scene.answer(source, anchor={"source_event_id": anchor.source_event_id, "message": anchor.message})
    if drop:
        scene.policy(REMOVED if drop == "source" else LISTED)
    scene.restart()
    scene.drain()
    sent = scene.bot.methods("sendMessage")
    if drop:
        assert sent == []  # in particular, no fallback to a reply on the other eligible message
        scene.assert_unsent(delivery)
    else:
        [message] = sent
        assert message["reply_parameters"]["message_id"] == 102
        assert scene.store.delivery_receipt(delivery)["state"] == "delivered"


def test_queued_tool_response_checks_same_chat_other_topic_and_source_direct_chat_only(scene):
    scene.policy(REMOVED, LISTED)
    source = scene.capture(1, REMOVED)
    ctx = _context(source)
    listed_ctx = _context(scene.capture(2, LISTED))
    denied = [scene.queue(ctx, "same", text="Same topic"),
              scene.queue(listed_ctx, "anchor", text="Reply to another sender", reply_to_message_id="101"),
              scene.queue(ctx, "topic", topic="24", text="Other topic"),
              scene.queue(ctx, "private", chat=str(REMOVED), topic="", text="Direct reply")]
    accepted = [scene.queue(ctx, "separate", chat=OTHER_CHAT, topic="", text="Independent note"),
                scene.queue(None, "proactive", text="Proactive note")]
    # The user-session connector has its own event namespace, even in the same group.
    accepted.append(scene.queue(_context(source, account_id="82", source_event_id="telegram:82:-100500:23:101"),
                                "foreign", text="Other connector"))
    scene.policy(LISTED)
    scene.restart()
    scene.drain()
    assert sorted((m["chat_id"], m["text"]) for m in scene.bot.methods("sendMessage")) == sorted([
        (OTHER_CHAT, "Independent note"), (CHAT, "Proactive note"), (CHAT, "Other connector"),
    ])
    for delivery in denied:
        scene.assert_unsent(delivery)
    assert [scene.store.delivery_receipt(row)["state"] for row in accepted] == ["delivered"] * 3


@pytest.mark.parametrize("target", ["-0100500", "0051"])
def test_a_leading_zero_does_not_make_a_response_independent(scene, target):
    source = scene.capture(1, REMOVED)
    delivery = scene.queue(_context(source), "padded", chat=target, topic="")
    assert scene.store.outbox_payload(delivery)["_answers_event"] == source.source_event_id
    scene.policy(LISTED)
    scene.drain()
    scene.assert_unsent(delivery)
    assert not scene.bot.methods("sendMessage")


def test_a_listed_sender_can_receive_an_explicit_reply_to_a_padded_chat(scene):
    scene.policy(REMOVED)
    source = scene.capture(1, REMOVED)
    delivery = scene.queue(_context(source), "padded-reply", chat="-0100500", reply_to_message_id="101")
    assert scene.store.outbox_payload(delivery)["account_id"] == "9"
    scene.drain()
    [sent] = scene.bot.methods("sendMessage")
    assert int(sent["chat_id"]) == int(CHAT) and sent["reply_parameters"]["message_id"] == 101
    assert scene.store.delivery_receipt(delivery)["state"] == "delivered"


def test_new_independent_tool_upload_does_not_require_retained_turn_origin(scene, tmp_path):
    source = scene.capture(1, REMOVED)
    path = tmp_path / "fixture.txt"
    path.write_text("Synthetic attachment", encoding="utf-8")
    delivery = scene.queue(_context(source), "independent-upload", chat=OTHER_CHAT, topic="",
                           kind="document", file_path=str(path))
    # The unrelated send was queued by today's writer. A missing turn record must not turn it into a legacy reply.
    with scene.store._connect() as conn:
        conn.execute("DELETE FROM inbox WHERE event_id=?", (source.source_event_id,))
    scene.policy(LISTED)
    scene.restart()
    scene.drain()
    [sent] = scene.bot.methods("sendDocument")
    assert sent["chat_id"] == OTHER_CHAT
    assert scene.store.delivery_receipt(delivery)["state"] == "delivered"


def test_old_tool_response_with_lost_source_is_withheld(scene):
    source = scene.capture(1, REMOVED)
    delivery = scene.queue(_context(source), "old-reply")
    payload = scene.store.outbox_payload(delivery)
    payload.pop("_answers_event")
    with scene.store._connect() as conn:
        conn.execute("UPDATE outbox SET payload_json=? WHERE delivery_id=?", (json.dumps(payload), delivery))
        conn.execute("DELETE FROM inbox WHERE event_id=?", (source.source_event_id,))
    scene.policy(LISTED)
    scene.restart()
    scene.drain()
    scene.assert_unsent(delivery)
    assert not scene.bot.methods("sendMessage")


@pytest.mark.parametrize("with_listed", [False, True], ids=["removed-only", "same-topic-listed-too"])
def test_live_typing_is_rechecked_per_source_without_silencing_the_topic(scene, with_listed):
    scene.policy(REMOVED, LISTED)
    typing = make_typing_tool(scene.api, standalone_account=lambda: "9")
    sources = [scene.capture(1, REMOVED)]
    if with_listed:
        sources.append(scene.capture(2, LISTED))
    for source in sources:
        # Keep the turn live as a retained continuation, without queueing any reply.
        lease = scene.store.claim_inbox()
        assert lease and lease.event_id == source.source_event_id
        scene.store.record_submission(
            lease.event_id, binding_id="", turn_ref=f"turn-{lease.event_id}",
            outcome="silent", text="", work_ref="", continuation_ref=f"turn-{lease.event_id}",
        )
        assert typing(_context(source), chat_id=CHAT, topic_id=TOPIC)["ok"]
    assert asyncio.run(scene.runtime.process_typing()) == 1  # all requests initially share one indicator
    scene.clock.advance(5)
    scene.policy(LISTED)
    assert asyncio.run(scene.runtime.process_typing()) == int(with_listed)
    assert len(scene.bot.methods("sendChatAction")) == 1 + int(with_listed)
    assert [row["source_event_id"] for row in scene.store.typing_requests()] == [
        source.source_event_id for source in sources[1:]
    ]


@pytest.mark.parametrize("reason", ["removed", "ended"])
def test_typing_cannot_start_after_removal_or_turn_end_while_the_worker_was_busy(scene, monkeypatch, reason):
    source = scene.capture(1, REMOVED)
    lease = scene.store.claim_inbox()
    scene.store.record_submission(lease.event_id, binding_id="", turn_ref=f"turn-{lease.event_id}",
                                  outcome="silent", text="", work_ref="", continuation_ref=f"turn-{lease.event_id}")
    typing = make_typing_tool(scene.api, standalone_account=lambda: "9")
    assert typing(_context(source), chat_id=CHAT, topic_id=TOPIC)["ok"]
    opened = []

    def open_json(request, timeout_sec, *, strict=False):
        if request.full_url.endswith("/getMe"):
            return {"ok": True, "result": {"id": 9, "username": "fixture_bot"}}
        opened.append(request.full_url.rsplit("/", 1)[-1])
        return {"ok": True, "result": True}

    original = api_module.UrllibTelegramTransport._post_json

    def post(url, *args):
        if url.endswith("/sendChatAction"):
            if reason == "removed":
                scene.policy(LISTED)
            else:
                scene.policy(REMOVED)
                with scene.store._connect() as db:
                    assert db.execute("UPDATE presence_work SET state='completed' WHERE work_ref=?",
                                      (f"turn-{lease.event_id}",)).rowcount == 1
        return original(url, *args)

    monkeypatch.setattr(api_module.UrllibTelegramTransport, "_post_json", staticmethod(post))
    monkeypatch.setattr(api_module, "_open_json", open_json)
    scene.runtime.client_factory = lambda token: TelegramClient(token, api_server="http://telegram.invalid")
    assert asyncio.run(scene.runtime.process_typing()) == 0
    assert json.loads((scene.state_dir / "settings.json").read_text())["allowed_sender_ids"] == [
        str(LISTED if reason == "removed" else REMOVED)]
    assert scene.store.turn_live(lease.event_id, f"turn-{lease.event_id}") is (reason != "ended")
    assert "sendChatAction" not in opened and not scene.store.typing_requests()


@pytest.mark.parametrize("method", ["sendMessage", "sendChatAction"])
@pytest.mark.parametrize("remove", [False, True], ids=["still-listed", "removed-during-custody-read"])
def test_dispatch_uses_current_policy_after_reading_retained_origin(scene, monkeypatch, method, remove):
    scene.policy(REMOVED, LISTED)
    source = scene.capture(1, REMOVED)
    if method == "sendMessage":
        delivery = scene.answer(source)
    else:
        lease = scene.store.claim_inbox()
        assert lease and lease.event_id == source.source_event_id
        ref = f"turn-{lease.event_id}"
        scene.store.record_submission(lease.event_id, binding_id="", turn_ref=ref, outcome="silent",
                                      text="", work_ref="", continuation_ref=ref)
        typing = make_typing_tool(scene.api, standalone_account=lambda: "9")
        assert typing(_context(source), chat_id=CHAT, topic_id=TOPIC)["ok"]

    opened = []
    in_request = read_origin = False
    post_json = api_module.UrllibTelegramTransport._post_json
    retained = scene.runtime._retained_event

    def post(url, *args, **kwargs):
        nonlocal in_request
        in_request = url.endswith(f"/{method}")
        try:
            return post_json(url, *args, **kwargs)
        finally:
            in_request = False

    def retained_while_policy_changes(event_id):
        nonlocal read_origin
        event = retained(event_id)
        # Only the final provider-thread check trips this hook; earlier worker checks used the same list.
        if in_request and event_id == source.source_event_id and not read_origin:
            read_origin = True
            assert event is not None
            if remove:
                scene.policy(LISTED)
        return event

    def open_json(request, timeout_sec, *, strict=False):
        endpoint = request.full_url.rsplit("/", 1)[-1]
        if endpoint == "getMe":
            return {"ok": True, "result": {"id": 9, "username": "fixture_bot"}}
        if endpoint == "deleteWebhook":
            return {"ok": True, "result": True}
        assert endpoint == method
        opened.append(endpoint)
        return {"ok": True, "result": {"message_id": 701} if method == "sendMessage" else True}

    monkeypatch.setattr(scene.runtime, "_retained_event", retained_while_policy_changes)
    monkeypatch.setattr(api_module.UrllibTelegramTransport, "_post_json", staticmethod(post))
    monkeypatch.setattr(api_module, "_open_json", open_json)
    scene.runtime.client_factory = lambda token: TelegramClient(token, api_server="http://telegram.invalid")
    if method == "sendMessage":
        scene.drain()
        if remove:
            scene.assert_unsent(delivery)
            assert CALL_STARTED not in scene.store.outbox_payload(delivery)
        else:
            assert scene.store.delivery_receipt(delivery)["state"] == "delivered"
    else:
        assert asyncio.run(scene.runtime.process_typing()) == (0 if remove else 1)
        assert bool(scene.store.typing_requests()) == (not remove)
    assert read_origin, "the provider request must reach the retained-origin read"
    assert opened == ([] if remove else [method])


def test_queued_reactions_to_removed_sender_do_not_reach_the_provider(scene):
    scene.policy(REMOVED, LISTED)
    react = make_react_tool(make_operation_tool(scene.api, confirmed_account=lambda: "9"))
    for update_id, actor, request_id in [(1, REMOVED, "removed"), (2, LISTED, "listed")]:
        event = scene.capture(update_id, actor)
        queued = react(_context(event), action="set", chat_id=CHAT, message_id=100 + update_id,
                       topic_id=int(TOPIC), emoji="👍", request_id=request_id)
        assert queued["ok"], queued
        scene.answer(event, text="")
    scene.policy(LISTED)
    scene.restart()
    scene.drain()
    assert [m["message_id"] for m in scene.bot.methods("setMessageReaction")] == [102]
    scene.assert_unsent("telegram-operation:removed")
    assert scene.store.delivery_receipt("telegram-operation:listed")["state"] == "delivered"


def test_unreadable_sender_list_holds_answers_but_not_an_independent_send(scene):
    scene.policy(LISTED)
    answer = scene.answer(scene.capture(1, LISTED))
    note = scene.queue(None, "independent", chat=OTHER_CHAT, topic="", text="Independent note")
    (scene.state_dir / "settings.json").write_text("{", encoding="utf-8")
    assert asyncio.run(scene.runtime.process_one_outbox())
    assert asyncio.run(scene.runtime.process_one_outbox())
    assert [m["text"] for m in scene.bot.methods("sendMessage")] == ["Independent note"]
    assert scene.store.delivery_receipt(note)["state"] == "delivered"
    scene.policy(LISTED)
    scene.clock.advance(500)
    scene.drain()
    assert [m["text"] for m in scene.bot.methods("sendMessage")] == ["Independent note", "Reply"]
    assert scene.store.delivery_receipt(answer)["state"] == "delivered"


class WorkerExited(BaseException):
    pass


@pytest.mark.parametrize("prior", ["partial", "unknown", "confirmed"])
def test_policy_change_only_blocks_unsent_parts_and_preserves_provider_evidence(scene, monkeypatch, prior):
    scene.policy(REMOVED, LISTED)
    text = "One."
    if prior == "partial":
        text = "First part. " * 290 + "\n\n" + "Second part. " * 290
        scene.bot.answers["sendMessage"] = [None, {"ok": False, "error_code": 429, "description": "Retry later"}]
    elif prior == "unknown":
        scene.bot.answers["sendMessage"] = [WorkerExited()]
    source = scene.capture(1, REMOVED)
    delivery = scene.queue(_context(source), "previous", text=text, markdown=False)
    if prior == "confirmed":
        # The provider receipt for the last part survives an exit before final settlement.
        def exit_before_finishing(*args, **kwargs):
            raise WorkerExited()

        with monkeypatch.context() as patch:
            patch.setattr(scene.store, "mark_delivered", exit_before_finishing)
            with pytest.raises(WorkerExited):
                asyncio.run(scene.runtime.process_one_outbox())
    elif prior == "unknown":
        with pytest.raises(WorkerExited):
            asyncio.run(scene.runtime.process_one_outbox())
    else:
        assert asyncio.run(scene.runtime.process_one_outbox())

    calls_before = len(scene.bot.methods("sendMessage"))
    assert calls_before == (2 if prior == "partial" else 1)
    scene.policy(LISTED)
    scene.clock.advance(60)
    scene.restart()
    scene.drain()
    receipt = scene.store.delivery_receipt(delivery)
    assert len(scene.bot.methods("sendMessage")) == calls_before
    if prior == "partial":
        scene.assert_unsent(delivery)
        assert [m["message_id"] for m in receipt["confirmed_messages"]] == [501]
    elif prior == "unknown":
        assert receipt["state"] == "uncertain" and not receipt.get("confirmed_messages")
    else:
        assert receipt["state"] == "delivered"
        assert [m["message_id"] for m in receipt["provider_receipt"]["messages"]] == [501]


@pytest.mark.parametrize("remove", [False, True], ids=["listed-control", "removed-after-html-refusal"])
def test_policy_rechecked_after_html_text_refusal_before_plain_retry(scene, monkeypatch, remove):
    scene.policy(REMOVED, LISTED)
    source = scene.capture(1, REMOVED)
    delivery = scene.queue(_context(source), "html-text", text="**Fixture**", markdown=True)
    requests = []

    def open_json(request, timeout_sec, *, strict=False):
        if request.full_url.endswith("/deleteWebhook"):
            return {"ok": True, "result": True}
        if request.full_url.endswith("/getMe"):
            return {"ok": True, "result": {"id": 9, "username": "fixture_bot"}}
        assert request.full_url.endswith("/sendMessage")
        requests.append(json.loads(request.data))
        if len(requests) == 1:
            if remove:
                scene.policy(LISTED)
            return BAD_HTML
        return {"ok": True, "result": {"message_id": 701}}

    monkeypatch.setattr(api_module, "_open_json", open_json)
    scene.runtime.client_factory = lambda token: TelegramClient(token, api_server="http://telegram.invalid")
    scene.drain()
    assert [(row.get("parse_mode"), row["text"]) for row in requests] == (
        [("HTML", "<b>Fixture</b>")] if remove else [("HTML", "<b>Fixture</b>"), (None, "Fixture")])
    assert CALL_STARTED not in scene.store.outbox_payload(delivery)
    receipt = scene.store.delivery_receipt(delivery)
    assert receipt["state"] == ("failed" if remove else "delivered")
    if remove:
        scene.assert_unsent(delivery)
    else:
        assert [m["message_id"] for m in receipt["provider_receipt"]["messages"]] == [701]
    reports = [row["payload"] for row in receipt["history_reports"]]
    assert [row["state"] for row in reports] == (["failed"] if remove else ["delivered"])
    assert reports[0]["origin"]["source_event_id"] == source.source_event_id


@pytest.mark.parametrize("kind,method", [("document", "sendDocument"), ("album", "sendMediaGroup")])
@pytest.mark.parametrize("remove", [False, True], ids=["listed-control", "removed-during-begin"])
def test_standalone_multipart_checks_policy_after_upload_progress_begins(scene, tmp_path, monkeypatch,
                                                                       kind, method, remove):
    scene.policy(REMOVED, LISTED)
    ctx = _context(scene.capture(1, REMOVED))
    files = [b"Synthetic first attachment"]
    if kind == "album":
        files.append(b"Synthetic second attachment")
    items = []
    for index, content in enumerate(files):
        path = tmp_path / f"fixture-{index}.txt"
        path.write_bytes(content)
        items.append({"kind": "document", "file_path": str(path)})
    delivery = scene.queue(ctx, "upload-begin", **({"kind": kind, "items": items} if kind == "album" else items[0]))
    begun, requests = [], []
    begin = runtime_module._Upload.begin

    def change_policy(self, file_bytes_total):
        begin(self, file_bytes_total)
        begun.append(file_bytes_total)
        if remove:
            scene.policy(LISTED)

    def open_json(request, timeout_sec, *, strict=False):
        if request.full_url.endswith("/deleteWebhook"):
            return {"ok": True, "result": True}
        if request.full_url.endswith("/getMe"):
            return {"ok": True, "result": {"id": 9, "username": "fixture_bot"}}
        assert request.full_url.endswith(f"/{method}")
        requests.append(b"".join(request.data))
        assert len(requests[-1]) == int(request.get_header("Content-length"))
        messages = [{"message_id": 701 + index} for index in range(len(files))]
        return {"ok": True, "result": messages if kind == "album" else messages[0]}

    monkeypatch.setattr(runtime_module._Upload, "begin", change_policy)
    monkeypatch.setattr(api_module, "_open_json", open_json)
    scene.runtime.client_factory = lambda token: TelegramClient(token, api_server="http://telegram.invalid")
    scene.drain()
    assert begun == [sum(map(len, files))]
    assert CALL_STARTED not in scene.store.outbox_payload(delivery)
    if remove:
        assert requests == []
        scene.assert_unsent(delivery)
    else:
        [body] = requests
        assert all(content in body for content in files)
        assert scene.store.delivery_receipt(delivery)["state"] == "delivered"


def test_policy_rechecked_after_html_multipart_refusal_before_plain_retry(scene, tmp_path, monkeypatch):
    scene.policy(REMOVED, LISTED)
    path = tmp_path / "note.txt"
    path.write_text("Synthetic attachment", encoding="utf-8")
    ctx = _context(scene.capture(1, REMOVED))
    delivery = scene.queue(ctx, "upload", kind="document", file_path=str(path), caption="**A note**")
    wire = Wire()
    wire.answer("sendDocument", 400)

    def open_request(_opener, request, data=None, timeout=None):
        try:
            return wire(request, timeout)
        finally:
            if request.full_url.endswith("/sendDocument") and len(wire.sent("sendDocument")) == 1:
                scene.policy(LISTED)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_request)
    scene.runtime.client_factory = lambda token: TelegramClient(token, api_server="http://telegram.invalid")
    scene.drain()
    uploads = wire.sent("sendDocument")
    assert len(uploads) == 1 and uploads[0][0]["parse_mode"] == "HTML"
    scene.assert_unsent(delivery)


@pytest.mark.parametrize("remove_during,expected_modes", [
    (1, []), (2, ["HTML"]), (None, ["HTML", None]),
], ids=["first-upload", "plain-retry", "listed-control"])
def test_relay_upload_checks_policy_after_file_metadata(scene, tmp_path, monkeypatch,
                                                         remove_during, expected_modes):
    """Use the actual owner relay transport; the fake host marks the possible external effect."""
    scene.policy(REMOVED, LISTED)
    path = tmp_path / "fixture.txt"
    path.write_text("Synthetic attachment", encoding="utf-8")
    account = "1001"
    binding = relay_tests._binding(account, CHAT, thread_id=TOPIC)
    api = relay_tests._FakeApi(tmp_path)
    plugin = relay_tests.plugin
    plugin.register(api)
    runtime = plugin._OWNER_RUNTIME
    prepared, modes = [], []
    relay_module = sys.modules[f"{plugin.__name__}.telegram_bot.owner_feed"]
    build_metadata = relay_module._confined_file_meta

    def metadata(*args):
        result = build_metadata(*args)
        prepared.append(result)
        if len(prepared) == remove_during:
            scene.policy(LISTED)
        return result

    def upload(body):
        modes.append(body["params"].get("parse_mode"))
        if len(modes) == 1:
            return relay_tests.PresenceHostHTTPError(400, BAD_HTML["description"], BAD_HTML)
        return {"ok": True, "result": {"message_id": 601, "chat": {"id": int(CHAT), "type": "supergroup"}}}

    monkeypatch.setattr(relay_module, "_confined_file_meta", metadata)
    host = relay_tests._ScriptedHostTransport(
        identity_caps={"places_version": 1, "telegram_group_feed": 1},
        feed_identity=relay_tests._v2_identity(account), owner_places={(account, CHAT): binding},
        upload_handler=upload,
    )
    plugin._RUNTIME.submitter.transport = runtime.submitter.transport = host

    async def exercise():
        runtime._activate_owner_client(await runtime.owner_feed.identity())
        update = _update(1, REMOVED)
        runtime._commit_feed_item({"feed_id": 1, "update": update, "place": binding}, account=account,
                                  username="fixture_bot", download_limit=20 * 1024**2)
        event = parse_telegram_update(update, bot_account_id=account, places=True)
        assert runtime.store.inbox_event(event.source_event_id) is not None
        queued = api.tools["telegram_send"][0](_context(event), account_id=account, chat_id=CHAT, topic_id=TOPIC,
                                              kind="document", file_path=str(path), caption="**Fixture**",
                                              request_id="relay-metadata")
        assert queued["state"] == "queued", queued
        delivery = "telegram-send:relay-metadata"
        assert runtime.store.outbox_payload(delivery)["_answers_event"] == event.source_event_id
        assert await runtime.process_one_outbox()
        receipt = runtime.store.delivery_receipt(delivery)
        assert len(prepared) >= (remove_during or 2)
        assert modes == expected_modes
        assert receipt["state"] == ("failed" if remove_during else "delivered"), receipt
        assert CALL_STARTED not in runtime.store.outbox_payload(delivery)
        assert bool(receipt.get("provider_receipt")) == (remove_during is None)
        assert not await runtime.process_one_outbox()

    try:
        asyncio.run(exercise())
    finally:
        api.unload_cb()


@pytest.mark.parametrize("remove", [True, False], ids=["removed", "listed-control"])
def test_video_upload_checks_after_display_size_preparation(scene, tmp_path, monkeypatch, remove):
    scene.policy(REMOVED, LISTED)
    path = tmp_path / "fixture.mp4"
    path.write_bytes(b"Synthetic video bytes")
    delivery = scene.queue(_context(scene.capture(1, REMOVED)), "video-size", kind="video",
                           file_path=str(path), caption="**Fixture**")
    prepared = []

    def display_size(path):
        prepared.append(path.read_bytes())
        if remove:
            scene.policy(LISTED)
        return 640, 360

    monkeypatch.setattr(runtime_module, "video_display_size", display_size)
    scene.drain()
    assert prepared == [b"Synthetic video bytes"]
    uploads = scene.bot.methods("sendVideo")
    if remove:
        assert uploads == []
        scene.assert_unsent(delivery)
        assert CALL_STARTED not in scene.store.outbox_payload(delivery)
    else:
        [fields] = uploads
        assert (fields["width"], fields["height"]) == ("640", "360")
        assert scene.store.delivery_receipt(delivery)["state"] == "delivered"


@pytest.mark.parametrize("prior,state", [
    ("fresh-listed", "delivered"), ("fresh-removed", "failed"),
    ("confirmed", "delivered"), (EDIT_BEGUN, "uncertain"), (EDIT_UNKNOWN, "uncertain"),
    ("legacy-unjournaled", "uncertain"),
])
def test_standalone_group_edit_settles_existing_evidence_before_sender_policy(scene, monkeypatch, prior, state):
    scene.policy(REMOVED, LISTED)
    source = scene.capture(1, REMOVED)
    edit = make_operation_tool(scene.api, confirmed_account=lambda: "9")
    queued = edit(_context(source), method="editMessageText", chat_id=CHAT, topic_id=int(TOPIC),
                  message_id=501, text="Edited fixture", request_id="group-edit")
    assert queued["ok"], queued
    delivery = "telegram-operation:group-edit"
    provider_result = {"message_id": 501, "chat": {"id": int(CHAT), "type": "supergroup"}, "text": "Edited fixture"}
    scene.bot.answers["editMessageText"] = [{"ok": True, "result": provider_result}]
    if prior == "confirmed":
        def exit_before_finishing(*_args, **_kwargs):
            raise WorkerExited()

        with monkeypatch.context() as patch:
            patch.setattr(scene.store, "mark_delivered", exit_before_finishing)
            with pytest.raises(WorkerExited):
                asyncio.run(scene.runtime.process_one_outbox())
        assert scene.store.outbox_payload(delivery)["_operation_result"] == provider_result
    elif prior in (EDIT_BEGUN, EDIT_UNKNOWN):
        lease = scene.store.claim_outbox(lease_sec=120)
        assert lease and lease.delivery_id == delivery
        # Persist the two earlier-version journal states independently (including UNKNOWN without BEGUN).
        assert scene.store.checkpoint_outbox(delivery, {**lease.payload, prior: True, EDIT_ACCOUNT: "9"},
                                             attempts=lease.attempts)
    elif prior == "legacy-unjournaled":
        # A crashed 0.13.1 attempt had resolved reporting, with neither a provider result nor any edit journal.
        # Seed the expired lease directly: claiming with this worker would add a modern attempt stamp.
        payload = scene.store.outbox_payload(delivery)
        payload.pop("_answers_event", None)
        payload["_reporting"] = {**payload["_reporting"], "version": 1, "status": "supported", "account_id": "9"}
        with scene.store._connect() as conn:
            conn.execute("UPDATE outbox SET state='leased', attempts=1, lease_until=1, payload_json=? "
                         "WHERE delivery_id=?", (json.dumps(payload), delivery))
    if prior != "fresh-listed":
        scene.policy(LISTED)
    scene.clock.advance(180)
    scene.restart()
    scene.drain()
    assert len(scene.bot.methods("editMessageText")) == int(prior in ("fresh-listed", "confirmed"))
    receipt = scene.store.delivery_receipt(delivery)
    assert receipt["state"] == state, receipt
    if state == "delivered":
        assert receipt["provider_receipt"]["result"] == provider_result
    else:
        assert not receipt.get("provider_receipt")
    if prior == "legacy-unjournaled":
        assert "not sent" not in str(receipt.get("error", "")).lower(), receipt
        [report] = [row["payload"] for row in receipt["history_reports"]]
        assert report["state"] == "uncertain" and report["message"]["confirmed_parts"] == 0
        assert "not sent" not in report["message"]["error"].lower(), report


@pytest.mark.parametrize("keep", [REMOVED, LISTED, None], ids=["listed-control", "removed", "unreadable"])
def test_old_tool_rows_use_only_proven_linked_bot_events(scene, keep):
    scene.policy(REMOVED, LISTED)
    source = scene.capture(1, REMOVED)
    ctx = _context(source)
    linked = scene.queue(ctx, "old-linked", text="Linked reply")
    independent = scene.queue(ctx, "old-other-chat", chat=OTHER_CHAT, topic="", text="Independent note")
    foreign_id = f"telegram:82:{CHAT}:{TOPIC}:101"
    foreign = scene.queue(_context(source, account_id="82", source_event_id=foreign_id),
                          "old-other-connector", topic="24", text="Other connector")
    for row, source_id in ((linked, source.source_event_id), (independent, source.source_event_id), (foreign, foreign_id)):
        payload = scene.store.outbox_payload(row)
        assert payload["_reporting"]["origin"]["source_event_id"] == source_id
        # The preceding writer stored tool_origin but did not yet stamp an answered event.
        payload.pop("_answers_event", None)
        with scene.store._connect() as conn:
            conn.execute("UPDATE outbox SET payload_json=? WHERE delivery_id=?", (json.dumps(payload), row))
    if keep is None:
        (scene.state_dir / "settings.json").write_text("{", encoding="utf-8")
    else:
        scene.policy(keep)
    scene.restart()
    for _ in range(3):
        if not asyncio.run(scene.runtime.process_one_outbox()):
            break
    expected = [(OTHER_CHAT, "Independent note"), (CHAT, "Other connector")]
    if keep == REMOVED:
        expected.append((CHAT, "Linked reply"))
    assert sorted((msg["chat_id"], msg["text"]) for msg in scene.bot.methods("sendMessage")) == sorted(expected)
    assert scene.store.delivery_receipt(independent)["state"] == scene.store.delivery_receipt(foreign)["state"] == "delivered"
    assert scene.store.delivery_receipt(linked)["state"] == {REMOVED: "delivered", LISTED: "failed", None: "held"}[keep]


def test_first_claim_sender_denial_reports_outcome_for_tool_origin(scene):
    scene.policy(REMOVED, LISTED)
    source = scene.capture(1, REMOVED)
    delivery = scene.queue(_context(source), "withheld")
    assert scene.store.outbox_payload(delivery)["_reporting"]["version"] == -1
    scene.policy(LISTED)
    assert asyncio.run(scene.runtime.process_one_outbox())
    scene.assert_unsent(delivery)
    assert scene.bot.methods("sendMessage") == []
    pending = scene.store.next_delivery_report()
    assert pending is not None, "A known unsent response still owes its supported Host a delivery report"
    assert pending[0] == delivery and pending[2]["state"] == "failed"
    assert pending[2]["origin"]["source_event_id"] == source.source_event_id


@pytest.mark.parametrize("mode", ["allowlist", "unreadable", "all"])
def test_pre_reporting_tool_reply_obeys_sender_policy_on_claim_and_reclaim(scene, mode):
    # 0.2.2 (e4e8e5e) _make_telegram_send stored the reply ID without any origin or answer marker.
    reply, note = "telegram-send:legacy-reply", "telegram-send:legacy-note"
    base = {"kind": "message", "markdown": False}
    for delivery, text, route in (
        (reply, "Legacy reply", {"chat_id": CHAT, "topic_id": TOPIC, "reply_to_message_id": "42"}),
        (note, "Independent note", {"chat_id": OTHER_CHAT}),
    ):
        assert scene.store.enqueue_outbox(delivery, {
            **base, **route, "text": text, "_rendered_chunks": prepare_text(text, markdown=False),
        })
    settings = scene.state_dir / "settings.json"
    everyone = json.dumps({"sender_filter_mode": "all", "allowed_sender_ids": []})
    if mode == "allowlist":
        scene.policy(LISTED)
    else:
        settings.write_text("{" if mode == "unreadable" else everyone, encoding="utf-8")
    scene.restart()
    assert asyncio.run(scene.runtime.process_one_outbox())
    assert asyncio.run(scene.runtime.process_one_outbox())
    assert scene.store.delivery_receipt(note)["state"] == "delivered"
    if mode == "allowlist":
        scene.assert_unsent(reply)
    elif mode == "unreadable":
        for reclaim in (False, True):
            if reclaim:
                scene.clock.advance(60)
                scene.restart()
                assert asyncio.run(scene.runtime.process_one_outbox())
            receipt = scene.store.delivery_receipt(reply)
            assert receipt["state"] == "held" and not receipt.get("provider_receipt"), receipt
            assert [m["text"] for m in scene.bot.methods("sendMessage")] == ["Independent note"]
        settings.write_text(everyone, encoding="utf-8")
        scene.clock.advance(60)
        scene.drain()
    actual = sorted((m["chat_id"], m.get("reply_parameters", {}).get("message_id"))
                    for m in scene.bot.methods("sendMessage"))
    expected = [(OTHER_CHAT, None)]
    if mode != "allowlist":
        assert scene.store.delivery_receipt(reply)["state"] == "delivered"
        expected.append((CHAT, 42))
    assert actual == sorted(expected)


@pytest.mark.parametrize("remove_target_author", [True, False], ids=["removed-target-author", "listed-control"])
def test_reply_to_reaction_anchor_checks_the_underlying_message_author(scene, remove_target_author):
    scene.policy(REMOVED, LISTED)
    source = scene.capture(1, LISTED)
    scene.capture(2, REMOVED)
    message = _update(2, REMOVED)["message"]
    update = {"update_id": 3, "message_reaction": {
        "message_id": 102, "chat": message["chat"], "date": message["date"],
        "user": {"id": LISTED, "is_bot": False}, "old_reaction": [],
        "new_reaction": [{"type": "emoji", "emoji": "👍"}],
    }}
    scene.runtime._commit_raw_update(update, account="9", username="fixture_bot",
                                     download_limit=20 * 1024**2, group_only=False)
    retained = scene.store.inbox_event("telegram:9:3")
    assert retained is not None
    reaction, _ = retained
    assert reaction["message"]["event_kind"] == "message_reaction"
    delivery = scene.answer(source, anchor={"source_event_id": "telegram:9:3", "message": reaction["message"]})
    queued = scene.store.outbox_payload(delivery)
    assert (queued["_anchor_event"], queued["reply_to_message_id"]) == ("telegram:9:3", 102)
    if remove_target_author:
        scene.policy(LISTED)
    scene.drain()
    if remove_target_author:
        assert scene.bot.methods("sendMessage") == []
        scene.assert_unsent(delivery)
    else:
        [sent] = scene.bot.methods("sendMessage")
        assert sent["reply_parameters"]["message_id"] == 102
        assert scene.store.delivery_receipt(delivery)["state"] == "delivered"


def test_queued_replies_distinguish_own_messages_from_listed_bot_messages(scene):
    other_bot = 81
    ctx = _context(scene.capture(1, LISTED))
    foreign = scene.capture(2, other_bot, is_bot=True)
    foreign_id = foreign.message["message_id"]
    assert scene.store.reaction_target("9", CHAT, foreign_id)["retained"]
    own_note = scene.queue(None, "own-note", text="Our own note")
    scene.drain()
    [own_message] = scene.store.delivery_receipt(own_note)["provider_receipt"]["messages"]
    own_id = own_message["message_id"]
    foreign_reply = scene.queue(ctx, "foreign-bot", reply_to_message_id=str(foreign_id))
    own_reply = scene.queue(ctx, "own-bot", reply_to_message_id=str(own_id))

    scene.policy(LISTED, other_bot)  # a bot's ID does not prove a human sender
    scene.drain()
    assert [msg.get("reply_parameters", {}).get("message_id") for msg in scene.bot.methods("sendMessage")] == [
        None, own_id,
    ]
    scene.assert_unsent(foreign_reply)
    assert scene.store.delivery_receipt(own_reply)["state"] == "delivered"
