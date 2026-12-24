"""slack_send answers with what became of its message; a bad end it did not see goes back to who sent it (1.14.0).

The registered tool, the store, the outbound worker, the Slack client, the Host adapter and the companion's own daemon
are the real ones. The tool runs in a thread of its own, as a work's call does, while the test drives the worker as the
companion does; only the tool's clock is the test's. Slack and the Host are scripted HTTP; data is synthetic.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest

from lib.host_adapter import LoopbackPresenceHostAdapter
from lib.runtime import _MAX_OUTBOX_ATTEMPTS, _TEXT_REFUSALS, BridgeRuntime, OutboundWorker, _discover_reporting
from lib.slack_api import SlackClient
from lib.store import BridgeStore
from test_status_contract import _load_daemon, _SignedInSlack
from test_workers_plugin import _Api, _load_plugin

WORDS = "**Hello** from [the lab](https://example.org)"
THREE = "a" * 3900 + "b" * 3900 + "c" * 100  # the tool sends it as three messages
WORK = SimpleNamespace(task_id="work-1", task_metadata={})
RETURNS = {"presence_delivery_version": 1, "places_version": 1, "presence_undelivered_return": 1}
OLDER = {"presence_delivery_version": 1, "places_version": 1}
READER = "slack_receipt(request_id='r') reads what Slack did."
READ_IT = f"Queued is not sent: {READER}"
NOTHING_NEW = "Nothing new was queued; this is about the message saved before under this request_id."
NOT_AGAIN = "It is not tried again: a corrected message needs a new request_id."
MAYBE = "It may already have reached the person. Read that conversation before repeating it."
THE_REST = f"The other parts are tried all the same: {READER} Send again only what is missing, under a new request_id."
LOST = httpx.ReadTimeout("the answer was lost")


class Scene:
    """One bridge on its files. ``slack_says``: Slack's answers to chat.postMessage, used up in order, each a refusal
    code, a whole answer, a failure once the request arrived, or None for its yes; ``slack_opens`` its answer to every
    conversations.open. ``identity``: the Host's /identity answer, or a failure. ``lose_acks``: the Host records each
    report, and its first answer is lost."""

    def __init__(self, root, monkeypatch, identity=RETURNS):
        self.root, self.monkeypatch = root, monkeypatch
        self.slack_says, self.slack_opens, self.calls, self.reports = [], None, [], []
        self.identity, self.place, self.lose_acks = identity, "active", False
        self.start()

    def start(self):
        """The bridge's process, or its next one on the same files."""
        self.store = BridgeStore(self.root)
        self.store.set_runtime(workspace_id="T1")
        self.host = LoopbackPresenceHostAdapter(
            binding_id="", host_service_url="http://127.0.0.1:8767", skill_token="fixture-host-token",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.answer_as_host)))
        slack = SlackClient("xoxb-fixture", "xapp-fixture",
                            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.answer_as_slack)))
        BridgeRuntime(store=self.store, slack=slack, host=self.host, bot_user_id="U_BOT")  # records what it advertises
        self.worker = OutboundWorker(self.store, slack, self.host, workspace_id="T1", bot_user_id="U_BOT")
        self.plugin, api = _load_plugin(), _Api(self.root)
        self.plugin.register(api)
        self.tools = {name: handler for name, (handler, _metadata) in api.tools.items()}
        asyncio.run(_discover_reporting(self.host, self.store))

    def answer_as_slack(self, request):
        method, body = request.url.path.rpartition("/")[2], json.loads(request.content)
        self.calls.append((method, body))
        said = self.slack_opens if method == "conversations.open" else self.slack_says.pop(0) if self.slack_says else None
        if isinstance(said, Exception):
            raise said
        if said:
            return httpx.Response(200, json=said if isinstance(said, dict) else {"ok": False, "error": said})
        return httpx.Response(200, json={"ok": True, "channel": {"id": "D77"}} if method == "conversations.open" else
                              {"ok": True, "channel": body["channel"], "ts": f"1700.{len(self.calls)}"})

    def answer_as_host(self, request):
        if request.url.path == "/identity":
            if isinstance(self.identity, Exception):
                raise self.identity
            return httpx.Response(200, json=self.identity)
        if request.url.path == "/presence/place":
            return httpx.Response(200, json={"state": self.place, "label": "Team"})
        assert request.url.path == "/presence/delivery"
        report = json.loads(request.content)
        known = report in self.reports
        self.reports.append(report)
        if self.lose_acks and not known:
            raise httpx.ReadTimeout("the answer was lost after the Host recorded the report")
        return httpx.Response(200, json={"ok": True, "recorded": True, "duplicate": known})

    async def step(self):
        """One pass of the companion's worker: at most one report, then one part of a message."""
        await self.worker.process_once()
        await asyncio.gather(*filter(None, [self.worker._report_task]), return_exceptions=True)

    def sql(self, statement, *values):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            return db.execute(statement, values).fetchall()

    def send(self, *meanwhile, seconds=5.0, ctx=WORK, **arguments):
        """The tool's answer; each of ``meanwhile`` runs once the message is saved, as the companion does. The tool's
        first pause ends when they are done, and every pause moves its clock so many ``seconds``."""
        call = {"channel_or_user": "C1", "text": WORDS, "request_id": "r", **arguments}
        done, now, self.pauses = threading.Event(), [0.0], []

        def pause(asked):
            assert done.wait(30), "the companion's part never ended"
            self.pauses.append(asked)
            now[0] += seconds

        self.monkeypatch.setattr(self.plugin, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=pause))
        self.monkeypatch.setattr(self.plugin, "OUTCOME_WAIT_SECONDS", self.plugin.shipped_wait_seconds)

        async def run():
            answer = asyncio.create_task(asyncio.to_thread(self.tools["slack_send"], ctx, **call))
            while meanwhile and "parts" not in self.store.delivery_receipt("r"):
                await asyncio.sleep(0.01)
            for act in meanwhile:
                await act()
            done.set()
            return json.loads(await answer)

        return asyncio.run(run())

    def work(self, passes=8):
        """The rest of the queue's life after the answer, with no pause between tries: what the Host was told."""
        async def run():
            for _ in range(passes):
                self.sql("UPDATE outbox SET available_at=0,report_available_at=0")
                await self.step()
            await self.worker.aclose()

        asyncio.run(run())
        return [(report["part_id"], report["state"], report["message"].get("answered")) for report in self.reports]

    def marked(self):
        return [row[0] for row in self.sql("SELECT answered FROM outbox ORDER BY id")]


@pytest.fixture
def scene(tmp_path, monkeypatch):
    return Scene(tmp_path, monkeypatch)


def named(**facts):
    return {"request_id": "r", "chunks_queued": 1, "target": "C1", "thread_ts": "", **facts}


# -- The answer ------------------------------------------------------------------------------------------------------

ENDS = pytest.mark.parametrize("slack_said,answer", [
    (None, {"ok": True, "state": "delivered", "channel": "C1", "confirmed_message_ts": ["1700.1"]}),
    ("not_in_channel", {"ok": False, "state": "failed", "error": "not_in_channel", "note": NOT_AGAIN}),
    (LOST, {"ok": False, "state": "uncertain", "error": "ReadTimeout", "note": MAYBE}),
], ids=["delivered", "failed", "uncertain"])


@ENDS
def test_the_answer_is_the_end_seen_during_the_wait(scene, slack_said, answer):
    scene.slack_says = [slack_said]
    assert scene.send(scene.step) == {**named(), **answer}
    assert len(scene.pauses) <= 1  # an end is answered as soon as it is seen
    # The tool told that end itself, so nothing goes back.
    assert scene.marked() == [0] and scene.work() == [("0", answer["state"], None)]


@ENDS
def test_an_end_just_before_the_last_look_is_the_answer(scene, monkeypatch, slack_said, answer):
    scene.slack_says = [slack_said]
    look = scene.plugin.BridgeStore.delivery_receipt

    def just_in_time(store, request_id, *, owe_bad_end=False):
        if owe_bad_end:
            assert look(store, request_id)["parts"][0]["state"] == "pending"  # what the look before it saw
            asyncio.run(scene.step())
        return look(store, request_id, owe_bad_end=owe_bad_end)

    monkeypatch.setattr(scene.plugin.BridgeStore, "delivery_receipt", just_in_time)
    assert scene.send() == {**named(), **answer}
    assert scene.marked() == [0] and scene.work() == [("0", answer["state"], None)]


def test_no_part_can_end_between_the_last_look_and_the_mark(scene, monkeypatch):
    look, tried = scene.plugin.BridgeStore.delivery_receipt, []

    def the_worker_ends_a_part(statement):
        if statement.startswith("UPDATE outbox SET answered"):
            with closing(sqlite3.connect(scene.store.path, timeout=0)) as rival:
                try:
                    with rival:
                        rival.execute("UPDATE outbox SET state='failed' WHERE chunk_index=0")
                    tried.append("ended")
                except sqlite3.OperationalError as exc:
                    tried.append(str(exc))

    def watched(store, request_id, *, owe_bad_end=False):
        if owe_bad_end:
            with store._connect() as db:
                db.set_trace_callback(the_worker_ends_a_part)
        return look(store, request_id, owe_bad_end=owe_bad_end)

    monkeypatch.setattr(scene.plugin.BridgeStore, "delivery_receipt", watched)
    assert scene.send(text=THREE)["note"] == scene.plugin.COMES_BACK
    assert tried == ["database is locked"] and scene.marked() == [1, 1, 1]


def test_an_open_message_is_looked_at_five_times_a_second_for_ten_seconds(scene):
    assert scene.send(seconds=0.2)["state"] == "queued"
    assert set(scene.pauses) == {0.2} and 49 <= len(scene.pauses) <= 51


def test_a_message_to_a_person_names_the_chat_that_took_it(scene):
    answer = scene.send(scene.step, channel_or_user="U5", thread_ts=" 1700.0 ")
    assert answer == {"ok": True, "state": "delivered", **named(target="U5", thread_ts="1700.0"),
                      "channel": "D77", "confirmed_message_ts": ["1700.2"]}
    # The same message again, sent to that chat by its own ID.
    assert scene.send(channel_or_user="D77", thread_ts="1700.0") == {**answer, "target": "D77", "note": NOTHING_NEW}


@pytest.mark.parametrize("identity,ctx,promised", [
    (RETURNS, WORK, True),
    (OLDER, WORK, False),
    (RETURNS, SimpleNamespace(task_id=None, task_metadata={}), False),  # nobody to give it back to
], ids=["certain", "not-advertised", "no-work"])
def test_the_return_is_promised_only_where_it_is_certain_and_every_open_message_is_marked(
        tmp_path, monkeypatch, identity, ctx, promised):
    scene = Scene(tmp_path, monkeypatch, identity)
    scene.place = "silent"
    assert scene.send(scene.step, ctx=ctx) == {
        "ok": True, "state": "held", **named(), "reason": "Held: Team is silent",
        "note": scene.plugin.COMES_BACK if promised else READ_IT}
    assert scene.marked() == [1]


def test_a_message_queued_before_the_host_was_met_is_not_promised(tmp_path, monkeypatch):
    """It will not be reported (its own version is 0), though the Host advertises the return by the last look."""
    scene = Scene(tmp_path, monkeypatch, httpx.ConnectError("Ouroboros is starting"))

    async def the_host_answers():
        scene.identity = RETURNS
        await scene.host.discover_delivery_support()

    assert scene.send(the_host_answers) == {"ok": True, "state": "queued", **named(), "note": READ_IT}
    assert scene.store.runtime_value("presence_undelivered_return") == 1 and scene.marked() == [1]
    scene.slack_says = ["is_archived"]
    assert scene.work() == []


def test_the_promise_is_the_agreed_sentence(scene):
    assert scene.plugin.COMES_BACK == (
        "Queued; its outcome is not known yet. If it fails, or nobody can tell, that comes back here while this work "
        "runs, later to its room or its result.")


def test_a_live_call_is_answered_at_once_and_its_message_comes_back_too(scene):
    call = SimpleNamespace(task_id="work-1", task_metadata={"execution_transport": {"kind": "call"}})
    assert scene.send(ctx=call) == {"ok": True, "state": "queued", **named(), "note": scene.plugin.COMES_BACK}
    assert scene.pauses == [] and scene.marked() == [1]


def test_a_store_that_cannot_be_read_never_reads_as_a_failed_send(scene, monkeypatch):
    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(scene.plugin.BridgeStore, "delivery_receipt", locked)
        assert scene.send() == {"ok": True, "state": "saved", **named(), "note":
                                f"The message is saved, but its state could not be read now: {READER}"}
        assert scene.pauses  # it looked again until the end of the wait
        assert scene.send() == {"ok": False, "code": "receipt_source_unavailable",
                                "error": "Could not verify the saved request. No new send was queued."}
    assert scene.work() == [("0", "delivered", None)]


def test_one_look_that_fails_does_not_lose_the_mark(scene, monkeypatch):
    look, failures = scene.plugin.BridgeStore.delivery_receipt, [sqlite3.OperationalError("database is locked")]

    def once(store, request_id, *, owe_bad_end=False):
        if failures:
            raise failures.pop()
        return look(store, request_id, owe_bad_end=owe_bad_end)

    monkeypatch.setattr(scene.plugin.BridgeStore, "delivery_receipt", once)
    assert scene.send()["note"] == scene.plugin.COMES_BACK and scene.marked() == [1]


@pytest.mark.parametrize("slack_said,facts", [
    (None, {"ok": True, "state": "delivered", "channel": "C1", "confirmed_message_ts": ["1700.1"], "note": NOTHING_NEW}),
    ("is_archived", {"ok": False, "state": "failed", "error": "is_archived", "note": f"{NOTHING_NEW} {NOT_AGAIN}"}),
    ("open", {"ok": True, "state": "queued", "note": f"{NOTHING_NEW} {READ_IT}"}),
], ids=["delivered", "failed", "open"])
def test_a_reused_request_id_queues_nothing_and_shows_the_saved_message(scene, slack_said, facts):
    if slack_said == "open":  # its call was cut off before its answer: the message is saved and not marked
        scene.store.enqueue_outbox(request_id="r", target="C1", thread_ts="1700.0", chunks=[WORDS])
    else:
        scene.slack_says = [slack_said]
        scene.send(scene.step, thread_ts="1700.0")
    # Rows of the first versions kept no chat of their own: the answer names the one they were sent to.
    scene.sql("UPDATE outbox SET resolved_channel=''")
    assert scene.send(thread_ts="1700.0", text=THREE) == {**named(thread_ts="1700.0"), **facts}
    assert scene.pauses == [] and scene.marked() == [0]  # one message, and no promise about another call's


@pytest.mark.parametrize("saved_as", ["another-conversation", "another-thread", "an-edit"])
def test_a_request_id_of_another_request_is_a_conflict_that_shows_nothing_of_it(scene, saved_as):
    if saved_as == "an-edit":  # its success is no message
        scene.store.enqueue_mutation(request_id="r", operation="update_message", payload={"channel": "C1", "ts": "1.0"})
        asyncio.run(scene.step())
        assert scene.store.delivery_receipt("r")["parts"][0]["state"] == "delivered"
    else:
        scene.send(scene.step, **{"channel_or_user": "C9"} if saved_as == "another-conversation" else {"thread_ts": "9.9"})
    assert scene.send() == {"ok": False, "code": "request_id_conflict", "request_id": "r", "error":
                            "This request ID belongs to a different saved request. No new send was queued."}
    assert len(scene.marked()) == 1


@pytest.mark.parametrize("text", ["", " \n\t "])
def test_a_text_with_nothing_to_show_is_refused_before_it_is_queued(scene, text):
    assert scene.send(text=text) == {"ok": False, "error": "text is required"} and scene.marked() == []


def test_a_blank_last_piece_of_a_long_text_is_not_a_message_of_its_own(scene):
    assert scene.send(scene.step, text="a" * 3900 + "\n \n") == {
        "ok": True, "state": "delivered", **named(), "channel": "C1", "confirmed_message_ts": ["1700.1"]}
    assert [body["markdown_text"] for _method, body in scene.calls] == ["a" * 3900]


def test_a_blank_request_id_is_none_so_the_promise_can_be_kept(scene):
    """Ouroboros takes no report under a blank ID: the promised return would never come."""
    answers = [scene.send(request_id=" \n"), scene.send(request_id=" \n")]
    assert [answer["note"] for answer in answers] == [scene.plugin.COMES_BACK] * 2  # two messages, not one repeated
    scene.slack_says = ["is_archived"] * 2
    assert scene.work() == [("0", "failed", True)] * 2
    assert [report["delivery_id"] for report in scene.reports] == [answer["request_id"] for answer in answers]
    assert all(report["delivery_id"].strip() for report in scene.reports)
    reaction = json.loads(scene.tools["slack_reaction_add"](WORK, channel="C1", ts="1.0", name="eyes", request_id=" "))
    assert reaction["request_id"].strip()  # its report has the same rule


def test_a_yes_that_names_no_message_proves_none(scene):
    scene.slack_says = [{"ok": True, "channel": "C1"}]
    unknown = {"ok": False, "state": "uncertain", **named(), "error": "missing_message_ts", "note": MAYBE}
    assert scene.send(scene.step) == unknown and scene.work() == [("0", "uncertain", None)]
    # As a version before 1.14.0 kept such an answer.
    scene.sql("UPDATE outbox SET state='delivered', last_error=''")
    assert scene.send() == {**unknown, "error": "", "note": f"{NOTHING_NEW} {MAYBE}"}


# -- A text sent as several messages -------------------------------------------------------------------------------------

def test_the_first_bad_part_is_the_answer_and_nothing_goes_back(scene):
    scene.slack_says = [None, "msg_too_long", "is_archived"]
    answer = scene.send(scene.step, scene.step, text=THREE)
    assert answer == {"ok": False, "state": "failed", **named(chunks_queued=3), "channel": "C1",
                      "confirmed_message_ts": ["1700.1"], "error": "msg_too_long",
                      "note": f"Slack confirmed 1 of its 3 parts. Part 2 of 3 is not tried again. {THE_REST}"}
    assert list(answer)[:3] == ["ok", "state", "note"]  # what the answer is about stands first
    assert scene.marked() == [0, 0, 0]
    assert scene.work() == [("0", "delivered", None), ("1", "failed", None), ("2", "failed", None)]


def test_an_unknown_part_says_that_it_may_have_arrived_and_which_it_is(scene):
    scene.slack_says = [LOST]
    answer = scene.send(scene.step, text=THREE)
    assert (answer["ok"], answer["state"], answer["error"]) == (False, "uncertain", "ReadTimeout")
    assert answer["note"] == MAYBE.replace("It", "Part 1 of 3") + f" {THE_REST}"


def test_a_text_that_wholly_arrived_names_every_message(scene):
    answer = scene.send(scene.step, scene.step, scene.step, text=THREE)
    assert answer == {"ok": True, "state": "delivered", **named(chunks_queued=3), "channel": "C1",
                      "confirmed_message_ts": ["1700.1", "1700.2", "1700.3"]}


def test_only_the_open_parts_are_marked_and_the_first_bad_one_comes_back(scene):
    answer = scene.send(scene.step, text=THREE)
    assert answer == {"ok": True, "state": "queued", **named(chunks_queued=3), "channel": "C1",
                      "confirmed_message_ts": ["1700.1"],
                      "note": f"Slack confirmed 1 of its 3 parts. {scene.plugin.COMES_BACK}"}
    assert scene.marked() == [0, 1, 1]
    scene.slack_says = [LOST, "msg_too_long"]
    assert scene.work() == [("0", "delivered", None), ("1", "uncertain", True), ("2", "failed", None)]
    # Each bad one says which it is, so that a letter about one part never reads as the whole message.
    assert [report["message"].get("part") for report in scene.reports] == [None, "2 of 3", "3 of 3"]


def test_one_message_gives_one_marked_report_also_after_restarts(scene):
    scene.place = "silent"
    assert scene.send(scene.step, text=THREE)["state"] == "held" and scene.marked() == [1, 1, 1]
    scene.place, scene.slack_says, scene.lose_acks = "active", ["msg_too_long", None, "is_archived"], True
    for _ in range(9):
        scene.start()
        seen = scene.work(passes=1)
    # Each left twice, before and after a restart, with the same facts: changed ones would be refused as a conflict.
    assert seen == [("0", "failed", True)] * 2 + [("1", "delivered", None)] * 2 + [("2", "failed", None)] * 2
    assert scene.reports[::2] == scene.reports[1::2] and scene.store.status()["delivery_reports_pending"] == 0


# -- What comes back ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("slack_said,reported", [
    ("not_in_channel", ("0", "failed", True)), (LOST, ("0", "uncertain", True)), (None, ("0", "delivered", None)),
], ids=["failed", "uncertain", "delivered"])
def test_a_bad_end_after_the_answer_carries_the_mark_and_a_good_one_none(scene, slack_said, reported):
    scene.place = "silent"
    assert scene.send(scene.step, thread_ts="1700.0")["note"] == scene.plugin.COMES_BACK
    scene.place, scene.slack_says = "active", [slack_said]
    assert scene.work() == [reported]
    [report] = scene.reports
    # It is written with the end itself, so an older copy that only sends it after a rollback carries the mark too.
    assert [json.loads(row[0]) for row in scene.sql("SELECT report_payload_json FROM outbox")] == [report]
    if reported[2]:
        assert (report["text"], report["format"], report["thread_id"]) == (WORDS, "markdown", "1700.0")
        assert report["message"]["error"] == ("ReadTimeout" if slack_said is LOST else slack_said)
        assert "part" not in report["message"]  # the whole message
        assert report["origin"] == {"kind": "tool", "task_id": "work-1"}
        validate = pytest.importorskip("ouroboros.presence_delivery").validate_delivery
        assert validate(report) == report  # an older Ouroboros keeps the mark as one more fact of the message


def test_a_message_whose_worker_died_comes_back_as_unknown(scene):
    assert scene.send()["note"] == scene.plugin.COMES_BACK
    claimed = dataclasses.replace(scene.store.claim_outbox(), provider_account_id="T1")
    scene.store.begin_send(claimed)  # Slack was called, and then the process ended
    scene.sql("UPDATE outbox SET lease_until=0")
    scene.start()
    assert scene.work() == [("0", "uncertain", True)]
    assert scene.reports[0]["message"]["error"] == "send_result_unrecorded" and scene.calls == []


# -- Refusals that end a text ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("code", sorted(_TEXT_REFUSALS))
def test_a_refusal_that_a_retry_would_only_repeat_ends_a_text_at_once(scene, code):
    opens = code.startswith("user_")  # a person's chat is opened first, and that call is refused
    scene.slack_opens, scene.slack_says = (code, []) if opens else (None, [code])
    answer = scene.send(scene.step, channel_or_user="U5" if opens else "C1")
    assert (answer["ok"], answer["state"], answer["error"]) == (False, "failed", code)
    assert [method for method, _body in scene.calls] == ["conversations.open" if opens else "chat.postMessage"]
    assert scene.work() == [("0", "failed", None)] and scene.reports[0]["text"] == WORDS
    assert scene.reports[0]["message"]["error"] == code and len(scene.calls) == 1


@pytest.mark.parametrize("person,said", [
    ("C1", "ratelimited"), ("C1", "something_new"), ("C1", httpx.ConnectError("refused")),
    ("C1", {"error": "access_denied"}),  # a proxy's page: Slack's own answers say "ok": false
    ("U5", "internal_error"), ("U5", LOST),  # opening the chat again is harmless: nothing was sent
], ids=["rate-limit", "unlisted-code", "no-connection", "a-proxy", "server-error", "lost-answer"])
def test_what_may_pass_keeps_the_bounded_retry(scene, person, said):
    scene.slack_opens, scene.slack_says = (said, []) if person == "U5" else (None, [said] * 9)
    assert scene.send(scene.step, channel_or_user=person)["state"] == "queued"
    assert scene.work() == [("0", "failed", True)]
    assert len(scene.calls) == _MAX_OUTBOX_ATTEMPTS == scene.store.delivery_receipt("r")["parts"][0]["attempts"]


def test_a_failure_without_words_is_told_by_its_name(scene):
    scene.slack_says = [httpx.ConnectTimeout("")] * 9
    scene.send()
    scene.work()
    assert scene.send()["error"] == "ConnectTimeout"


# -- What this Ouroboros advertises --------------------------------------------------------------------------------------

class _Companion(_SignedInSlack):
    """Signed in to Slack; opening Socket Mode never ends."""

    async def open_socket_url(self):
        await asyncio.Event().wait()


def _advertised(store):
    return store.runtime_value("presence_undelivered_return")


@pytest.mark.parametrize("identity,advertised", [
    (RETURNS, 1), (OLDER, 0), ({**RETURNS, "presence_undelivered_return": True}, 0),  # a JSON true is not the capability
    (httpx.ConnectError("no Ouroboros"), 0),
], ids=["advertised", "older-core", "not-the-integer", "no-answer"])
def test_the_running_companion_says_what_this_ouroboros_advertises_and_nothing_after_it_stops(
        tmp_path, monkeypatch, identity, advertised):
    scene = Scene(tmp_path, monkeypatch)
    assert _advertised(scene.store) == 1  # left by a process that was killed under another core
    scene.identity, before_the_answer, stops = identity, [], []
    daemon = _load_daemon()
    monkeypatch.setenv("OUROBOROS_SKILL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(daemon, "SlackClient", _Companion)

    def fresh_adapter(*_args, **_kwargs):
        before_the_answer.append(_advertised(scene.store))
        return LoopbackPresenceHostAdapter(
            binding_id="", host_service_url="http://127.0.0.1:8767", skill_token="fixture-host-token",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(scene.answer_as_host)))

    monkeypatch.setattr(daemon, "create_host_adapter", fresh_adapter)

    async def run():
        monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda _signal, stop: stops.append(stop))
        companion = asyncio.create_task(daemon._run())
        while scene.store.runtime_value("socket_state") != "connecting":  # run() has asked the Host by then
            assert not companion.done(), companion
            await asyncio.sleep(0.01)
        assert _advertised(scene.store) == advertised
        stops[0]()
        await companion

    asyncio.run(asyncio.wait_for(run(), 30))
    assert before_the_answer == [0] and _advertised(scene.store) == 0


def test_an_older_companion_that_ends_late_leaves_what_the_newer_one_said(scene):
    scene.store.set_runtime(companion_pid=2)
    assert scene.store.finish_companion(1, presence_undelivered_return=0) is False
    assert _advertised(scene.store) == 1


def test_an_older_companion_that_hears_late_writes_nothing_over_the_newer_one(tmp_path, monkeypatch):
    scene = Scene(tmp_path, monkeypatch, httpx.ConnectError("Ouroboros is starting"))
    scene.store.set_runtime(companion_pid=os.getpid() + 1, presence_undelivered_return=0)  # the newer one has started
    scene.identity = RETURNS
    asyncio.run(scene.host.discover_delivery_support())
    assert scene.host.undelivered_return == 1 and _advertised(scene.store) == 0
    scene.store.set_runtime(companion_pid=os.getpid())
    scene.start()
    assert _advertised(scene.store) == 1


# -- Older stores and older copies -----------------------------------------------------------------------------------------

def test_an_older_store_opens_with_its_messages(scene):
    scene.store.enqueue_outbox(request_id="r", target="C1", thread_ts="", chunks=[WORDS])
    scene.sql("ALTER TABLE outbox DROP COLUMN answered")
    scene.start()
    assert scene.marked() == [0] and scene.send()["state"] == "queued"
    scene.work()
    assert [body["markdown_text"] for _method, body in scene.calls] == [WORDS]


def test_an_older_copy_still_queues_and_sends_on_this_store(scene):
    """After a rollback 1.13.3 writes its own statement, repeated here, into the store this version opened."""
    scene.send()
    now = time.time()
    scene.sql("INSERT OR IGNORE INTO outbox (request_id, chunk_index, chunk_count, target, thread_ts, text, ordering_key, "
              "created_at, updated_at, text_format, origin_json, delivery_reporting_version, output_ref) "
              "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
              "rolled-back", 0, 1, "C1", "", "Later", "C1:", now, now, "markdown", '{"kind": "tool"}', 1, "")
    assert scene.marked() == [1, 0]
    scene.work()
    assert [body["markdown_text"] for _method, body in scene.calls] == [WORDS, "Later"]
