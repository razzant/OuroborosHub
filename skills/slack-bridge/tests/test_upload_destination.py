"""A queued file goes only to the account, conversation, thread and place connection it was queued for.

The public tool queues it; the real worker, SlackClient and Host adapter send it. ``RECORDED`` holds the
Host's own answers, and ``Circles`` stands in for its ``/identity`` and ``/presence/place`` in the same
shapes. Nothing here reaches a running Host or Slack.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import types

import httpx
import pytest

from card_text import card_items
from lib.events import parse_socket_envelope
from lib.host_adapter import PLACE_POLICY_UNREAD, LoopbackPresenceHostAdapter
from lib.runtime import OutboundWorker
from lib.slack_api import SlackClient
from lib.status_summary import attention_items
from lib.store import (
    UPLOAD_ACCOUNT_CHANGED, UPLOAD_PLACE_ABSENT, UPLOAD_PLACE_CHANGED, UPLOAD_PLACE_UNANSWERED,
    UPLOAD_PLACE_UNCHECKED, UPLOAD_WORKSPACE_UNKNOWN, BridgeStore,
)
from slack_upload_host import FakeSlack, UploadHost, http_client
from test_status_contract import _quiet_route_payload
from test_upload_recovery import _Bridge, _held_entry, _left_by_1_13_1, _release_backoff, _row, _source

TARGET = ("provider", "account_id", "conversation_id", "thread_id")
THREAD = "1700000000.000100"


def _facts(allowed, binding, state, code, label="", place_id=""):
    return {"ok": True, "allowed": allowed, "binding": binding, "state": state, "code": code,
            "label": label, "place_id": place_id}


# What ``ouroboros.place_guard.outbox_binding_facts`` returned at Ouroboros commit fb7d4d9795bb for thread 1.1
# of C1, with the ``ok`` that ``/presence/place`` adds. "bound", "unbound" and "unattributable" answer ``bind``;
# the first two also answer ``check`` while nothing changed, and the rest answer a ``check`` made later.
PLACE = "143331029310560b9d6652e77dbdedc7"
UNBOUND = {"version": 1, "connector": "slack-bridge", "provider": "slack", "account_id": "T1",
           "conversation_id": "C1", "thread_id": "1.1", "place_id": "", "connected_revision": 0}
BOUND = {**UNBOUND, "place_id": PLACE, "connected_revision": 2}
RECORDED = {
    "bound": _facts(True, BOUND, "active", "place_active", "general", PLACE),
    "unbound": _facts(True, UNBOUND, "unbound", "place_unbound"),
    "unattributable": _facts(False, None, "unknown", "place_unattributable"),
    "paused": _facts(False, BOUND, "paused", "place_paused", "general", PLACE),
    "thread_paused": _facts(False, BOUND, "paused", "place_paused", "topic", "topic"),
    "reconnected": _facts(False, BOUND, "disconnected", "place_disconnected", "general", PLACE),
    "unbound_then_active": _facts(True, UNBOUND, "active", "place_active", "general", PLACE),
    "unbound_then_silent": _facts(False, UNBOUND, "silent", "place_silent", "general", PLACE),
    "unbound_then_elsewhere": _facts(False, UNBOUND, "unknown", "place_unattributable"),
}


class Circles:
    """The Host's places in workspace T1, one per (conversation, thread); ``("", "")`` covers all of it."""

    def __init__(self, *, bindings: bool = True, **states: str) -> None:
        self.identity = {"places_version": 1, **({"presence_place_binding_version": 1} if bindings else {})}
        self.down, self.revision = False, 0
        self.places: dict[tuple[str, str], dict] = {}
        self.asked: list[tuple[str, str, str]] = []  # operation, conversation, thread
        self.script: list[object] = []  # called before each answer about a place
        for conversation, state in states.items():
            self.connect(conversation, state=state)

    def connect(self, conversation: str = "", thread: str = "", *, state: str = "active") -> None:
        """Connect a place, or connect it again: the same ID, a later connection."""
        self.revision += 1
        self.places[conversation, thread] = {
            "place_id": f"place-{conversation or 'workspace'}{thread and '-thread'}", "label": "Team room",
            "state": state, "connected_revision": self.revision}

    def covering(self, conversation: str, thread: str) -> dict | None:
        if not conversation:  # Without an address any closed place of the workspace restricts it.
            return min(self.places.values(), key=lambda place: place["state"] == "active", default=None)
        return next((self.places[scope] for scope in ((conversation, thread), (conversation, ""), ("", ""))
                     if scope in self.places), None)

    def facts(self, target: dict, binding: dict | None) -> dict:
        if binding and binding["place_id"]:
            bound = next((row for row in self.places.values() if row["place_id"] == binding["place_id"]), {})
            if bound.get("connected_revision") != binding["connected_revision"]:
                return _facts(False, binding, "disconnected", "place_disconnected", bound.get("label", ""),
                              binding["place_id"])
        place = self.covering(target["conversation_id"], target["thread_id"])
        if place is None and self.places:
            return _facts(False, binding, "unknown", "place_unattributable")
        place = place or {"place_id": "", "label": "", "state": "unbound", "connected_revision": 0}
        kept = binding or {"version": 1, "connector": "slack-bridge", **target, "place_id": place["place_id"],
                           "connected_revision": place["connected_revision"]}
        return _facts(place["state"] in {"active", "unbound"}, kept, place["state"], f"place_{place['state']}",
                      place["label"], place["place_id"])

    def answer(self, request: httpx.Request) -> httpx.Response:
        query = dict(request.url.params)
        operation, target = query.get("operation", ""), {key: query.get(key, "") for key in TARGET}
        if request.url.path == "/presence/place":
            assert (target["provider"], target["account_id"]) == ("slack", "T1")
            self.asked.append((operation, target["conversation_id"], target["thread_id"]))
            if self.script:
                (self.script.pop(0) or (lambda: None))()
        if self.down:
            raise httpx.ReadTimeout("no answer in time", request=request)
        if request.url.path == "/identity":
            return httpx.Response(200, json=self.identity)
        if operation:
            binding = json.loads(query["binding"]) if operation == "check" else None
            assert binding is None or {key: binding[key] for key in TARGET} == target  # else the Host answers 400
            return httpx.Response(200, json=self.facts(target, binding))
        place = self.covering(target["conversation_id"], target["thread_id"])
        if place is None:
            return httpx.Response(404, json={"ok": False, "error": "Add this place in Circles.",
                                             "code": "place_not_connected", "disposition": "blocked"})
        return httpx.Response(200, json={key: place[key] for key in ("place_id", "label", "state")})


@pytest.fixture
def host():
    server = UploadHost()
    yield server
    server.close()


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """Queue one file through the tool, signed in as B1 in T1, while ``circles`` answers it."""
    def make(circles: Circles, request_id: str = "file-1", *, credential: bool = True, **arguments):
        bridge = _Bridge(tmp_path / "state", older_host=False)
        bridge.store.set_runtime(workspace_id="T1", bot_user_id="B1")
        if credential:
            bridge.api.get_skill_token = lambda: "test"

        def get(url, *, headers, params, timeout, trust_env):
            assert headers == {"X-Skill-Token": "test"} and trust_env is False and 0 < timeout <= 30
            return circles.answer(httpx.Request("GET", url, params=params))

        monkeypatch.setattr(httpx, "get", get)
        source, digest = _source(tmp_path, 32 * 1024)
        result = json.loads(bridge.api.tools["slack_file_upload"][0](
            **{"file_path": str(source), "channel_id": "C1", "request_id": request_id, **arguments}))
        assert result["ok"] is True
        return bridge, digest, result
    return make


def _claims(store: BridgeStore, fake: FakeSlack, circles: Circles, rounds: int = 1,
            account: tuple[str, str] = ("T1", "B1"), *, release: bool = True) -> int:
    """Up to ``rounds`` claims by the real worker and Host adapter; backoffs are released after each."""
    async def run() -> int:
        async with http_client(fake) as http, httpx.AsyncClient(transport=httpx.MockTransport(circles.answer)) as local:
            adapter = LoopbackPresenceHostAdapter(binding_id="", host_service_url="http://127.0.0.1:8767",
                                                  skill_token="test", http_client=local)
            worker = OutboundWorker(store, SlackClient("xoxb-test", "xapp-test", http_client=http), adapter,
                                    workspace_id=account[0], bot_user_id=account[1])
            worked = 0
            try:
                while worked < rounds and await worker.process_once():
                    worked += 1
                    if release:
                        _release_backoff(store)
            finally:
                await worker.aclose()
            return worked
    return asyncio.run(run())


def _heard(store: BridgeStore, event_id: str, team: str, channel: str, user: str) -> None:
    """One message Slack delivered to the bridge."""
    raw = {"type": "events_api", "envelope_id": f"envelope-{event_id}", "payload": {
        "type": "event_callback", "event_id": event_id, "team_id": team, "event": {
            "type": "message", "channel": channel, "channel_type": "im" if channel[0] == "D" else "channel",
            "user": user, "text": "hello", "ts": f"1700000000.{event_id[2:]:0>6}"}}}
    store.ingest_envelope(raw, parse_socket_envelope(raw, bot_user_id="B1"))


def _part(bridge: _Bridge, request_id: str = "file-1") -> dict:
    [part] = bridge.receipt(request_id)["parts"]
    return part


def _kept(bridge: _Bridge) -> dict:
    return json.loads(_row(bridge.store)["place_binding_json"])


def _shared(fake: FakeSlack, circles: Circles) -> list[tuple[str, str]]:
    """Where files were shared; the last one exactly where the Host was last asked about."""
    addresses = [(request["channel_id"], request.get("thread_ts", "")) for request in fake.completion_requests]
    assert addresses[-1] == circles.asked[-1][1:]
    return addresses


@pytest.mark.parametrize("queued,sending,reason", [
    ("bound", "bound", ""),
    ("bound", "paused", "Held: general is paused"),
    ("bound", "thread_paused", "Held: topic is paused"),
    ("bound", "reconnected", UPLOAD_PLACE_CHANGED),
    ("unbound", "unbound", "Held: Add this place in Circles."),
    ("unbound", "unbound_then_active", ""),
    ("unbound", "unbound_then_silent", "Held: general is silent"),
    ("unbound", "unbound_then_elsewhere", "Held: Add this place in Circles."),
    ("unattributable", "bound", UPLOAD_PLACE_ABSENT),
])
def test_the_hosts_recorded_answers_decide_whether_a_file_goes(queue, host, queued, sending, reason):
    circles = Circles()
    circles.facts = lambda target, binding: RECORDED[sending if binding else queued]
    bridge, digest, result = queue(circles, thread_ts="1.1")
    snapshot = RECORDED[queued]["binding"]
    assert _kept(bridge) == (snapshot or {"unresolved": UPLOAD_PLACE_ABSENT})
    assert result["state"] == ("queued" if snapshot else "held")
    fake = FakeSlack(host)
    assert _claims(bridge.store, fake, circles) == 1
    part = _part(bridge)
    if reason:
        assert (part["state"], part["error"], part["attempts"], fake.slots) == ("held", reason, 0, [])
    else:
        assert part["state"] == "delivered" and _shared(fake, circles) == [("C1", "1.1")]
        assert host.records["F1"].sha256 == digest
        assert circles.asked == [("bind", "C1", "1.1"), *[("check", "C1", "1.1")] * 3]


@pytest.mark.parametrize("bindings", [True, False], ids=["place_bindings", "older_host"])
@pytest.mark.parametrize("closed,reason", [
    ("silent", "Held: Team room is silent"), ("paused", "Held: Team room is paused"), ("slow", PLACE_POLICY_UNREAD)])
def test_a_closed_thread_or_a_slow_host_holds_the_file_at_every_phase(queue, host, closed, reason, bindings):
    """The channel around the thread stays Active. No hold costs an attempt or sends accepted bytes again."""
    circles = Circles(C1="active", bindings=bindings)
    circles.connect("C1", THREAD)
    bridge, digest, result = queue(circles, thread_ts=THREAD)
    assert result["state"] == "queued" and circles.asked == ([("bind", "C1", THREAD)] if bindings else [])
    circles.asked.clear()
    fake = FakeSlack(host)

    def close():
        if closed == "slow":
            circles.down = True
        else:
            circles.places["C1", THREAD]["state"] = closed

    def held(slots, sent):
        assert _claims(bridge.store, fake, circles) == 1
        part = _part(bridge)
        assert (part["state"], part["error"], part["attempts"]) == ("held", reason, 0)
        assert (fake.slots, list(host.records), fake.completion_requests) == (slots, sent, [])
        circles.places["C1", THREAD]["state"], circles.down = "active", False

    close()
    held([], [])  # before the slot
    circles.script = [None, close]
    held(["F1"], [])  # before the bytes
    circles.script = [None, None, close]
    held(["F1", "F2"], ["F2"])  # before completion, with the bytes accepted
    close()
    held(["F1", "F2"], ["F2"])  # before the completion that a later claim resumes
    assert _claims(bridge.store, fake, circles, rounds=2) == 1
    assert _shared(fake, circles) == [("C1", THREAD)]
    assert fake.published == ["F2"] and host.records["F2"].sha256 == digest
    assert (_part(bridge)["state"], _part(bridge)["attempts"]) == ("delivered", 1)
    assert set(circles.asked) == {("check" if bindings else "", "C1", THREAD)}


@pytest.mark.parametrize("accepted", [False, True], ids=["not_uploaded", "bytes_accepted"])
@pytest.mark.parametrize("change", ["reconnected", "disconnected", "replaced"])
def test_a_place_connected_again_does_not_take_over_a_waiting_file(queue, host, change, accepted):
    circles = Circles(C1="active")
    bridge, _digest, _result = queue(circles)
    fake = FakeSlack(host)
    if accepted:
        circles.script = [None, None, lambda: circles.places["C1", ""].update(state="silent")]
        assert _claims(bridge.store, fake, circles) == 1
        assert _part(bridge)["upload_attempts"][-1]["bytes"] == "accepted"
    circles.places.clear()
    if change != "disconnected":
        circles.connect("C1")
    if change == "replaced":
        circles.places["C1", ""]["place_id"] = "place-other"
    assert _claims(bridge.store, fake, circles, rounds=4) == 4
    part = _part(bridge)
    assert (part["state"], part["error"], part["attempts"]) == ("held", UPLOAD_PLACE_CHANGED, 0)
    assert fake.slots == list(host.records) == (["F1"] if accepted else []) and fake.completion_requests == []
    assert _kept(bridge)["connected_revision"] == 1 and len(bridge.staged()) == 1

    # The held file does not stop what is written to the conversation later.
    bridge.store.enqueue_outbox(request_id="later", target="C1", thread_ts="", chunks=["later text"])
    with sqlite3.connect(bridge.store.path) as db:
        db.execute("UPDATE outbox SET available_at=9e12 WHERE operation='upload_file'")
    claimed = bridge.store.claim_outbox()
    assert claimed is not None and claimed.text == "later text"


def test_a_missing_host_credential_holds_until_a_new_send(queue, host):
    circles = Circles(C1="active")
    bridge, _digest, result = queue(circles, credential=False)
    assert (result["state"], result["reason"]) == ("held", UPLOAD_PLACE_UNANSWERED)
    # The Host answers now, but only for the connection of now: it is not asked, and nothing reaches Slack.
    circles.down, fake = False, FakeSlack(host)
    circles.asked.clear()
    assert _claims(bridge.store, fake, circles, rounds=2) == 2
    part = _part(bridge)
    assert (part["state"], part["error"], part["attempts"]) == ("held", UPLOAD_PLACE_UNANSWERED, 0)
    assert (circles.asked, fake.slots, len(bridge.staged())) == ([], [], 1)
    # The same request_id is the same file; a new one is a new file, which the held one does not keep waiting.
    bridge, _digest, again = queue(circles)
    assert (again["state"], again["reason"], again["deduplicated"]) == ("held", UPLOAD_PLACE_UNANSWERED, True)
    assert len(bridge.staged()) == 1
    bridge, digest, fresh = queue(circles, "file-2")
    assert fresh["state"] == "queued" and "reason" not in fresh
    assert _claims(bridge.store, fake, circles, rounds=2, release=False) == 2
    assert _part(bridge, "file-2")["state"] == "delivered" and _shared(fake, circles) == [("C1", "")]
    assert host.records["F1"].sha256 == digest and _part(bridge)["state"] == "held"


def test_a_file_queued_while_ouroboros_is_down_goes_once_after_the_same_thread_opens(queue, host):
    circles = Circles(C1="active")
    circles.connect("C1", THREAD, state="paused")
    circles.down = True
    bridge, digest, result = queue(circles, thread_ts=THREAD)
    assert result["state"] == "queued"
    fake = FakeSlack(host)
    assert _claims(bridge.store, fake, circles, rounds=4) == 4
    assert (_part(bridge)["state"], _part(bridge)["attempts"], fake.slots) == ("held", 0, [])
    circles.down = False
    assert _claims(bridge.store, fake, circles) == 1
    assert (_part(bridge)["state"], _part(bridge)["attempts"], fake.slots) == ("held", 0, [])
    circles.places["C1", THREAD]["state"] = "active"
    assert _claims(bridge.store, fake, circles, rounds=4) == 1
    assert _part(bridge)["state"] == "delivered" and _shared(fake, circles) == [("C1", THREAD)]
    assert fake.slots == fake.published == ["F1"] and host.records["F1"].sha256 == digest


@pytest.mark.parametrize("known_conversation", [False, True], ids=["first_dm", "known_dm_thread"])
def test_a_file_to_a_member_waits_for_ouroboros_at_the_queued_address(
        tmp_path, queue, host, known_conversation):
    circles = Circles()
    if known_conversation:
        _heard(BridgeStore(tmp_path / "state"), "Ev1", "T1", "D1", "U1")
        circles.connect()
        address = ("D1", THREAD)
    else:
        address = ("", "")
    circles.connect(*address, state="paused")
    circles.down = True
    bridge, digest, result = queue(circles, channel_id="U1", thread_ts=address[1])
    assert result["state"] == "queued"
    assert _kept(bridge) == {"pending": True, "conversation_id": address[0], "thread_id": address[1]}
    fake = FakeSlack(host)
    assert _claims(bridge.store, fake, circles, rounds=4) == 4
    assert (_part(bridge)["state"], _part(bridge)["attempts"], fake.opened, fake.slots) == ("held", 0, [], [])
    circles.down = False
    assert _claims(bridge.store, fake, circles) == 1
    assert circles.asked[-1] == ("bind", *address) and _part(bridge)["attempts"] == 0
    assert (_part(bridge)["state"], fake.opened, fake.slots) == ("held", [], [])
    circles.places[address]["state"] = "active"
    assert _claims(bridge.store, fake, circles, rounds=4) == 1
    assert _part(bridge)["state"] == "delivered" and _shared(fake, circles) == [("D1", address[1])]
    assert len(fake.opened) == 1 and fake.slots == fake.published == ["F1"]
    assert host.records["F1"].sha256 == digest


def test_a_member_upload_keeps_its_known_dm_if_slack_reports_a_different_one(tmp_path, queue, host):
    _heard(BridgeStore(tmp_path / "state"), "Ev1", "T1", "D2", "U1")
    circles = Circles()
    circles.connect()  # Both addresses share this policy; it does not change the queued destination.
    bridge, _digest, _result = queue(circles, channel_id="U1", thread_ts=THREAD)
    assert _kept(bridge)["conversation_id"] == "D2"
    fake = FakeSlack(host)  # Slack reports D1 as this member's DM now.
    assert _claims(bridge.store, fake, circles) == 1
    part = _part(bridge)
    assert (part["state"], part["error"], fake.slots, fake.published) == ("held", UPLOAD_PLACE_CHANGED, [], [])


def test_the_card_says_which_held_files_do_not_go_by_themselves(queue, host):
    def lines() -> list[str]:
        payload = {**bridge.store.status(), **_quiet_route_payload()}
        [item] = card_items([{**payload, "attention": attention_items(payload)}])[0]
        return item["lines"]

    circles = Circles(C1="active")
    bridge, _digest, _result = queue(circles, credential=False)
    unanswered = f"Reason: {UPLOAD_PLACE_UNANSWERED.removeprefix('Held: ')}"
    assert lines() == [unanswered]
    circles.down = False
    bridge, _digest, _result = queue(circles, "file-2")
    circles.places["C1", ""]["state"] = "paused"
    assert _claims(bridge.store, FakeSlack(host), circles, rounds=2, release=False) == 2
    assert lines() == [f"{unanswered} (1)", "Reason: Team room is paused (1)", "Kept back until the reason clears, "
                       "then sent by themselves, except where the reason says to send again."]


@pytest.mark.parametrize("since,reason", [
    ("edited", ""), ("reconnected", UPLOAD_PLACE_CHANGED), ("another_thread", UPLOAD_PLACE_ABSENT)])
def test_the_turns_own_place_is_evidence_for_its_own_address(queue, host, since, reason):
    circles = Circles()
    circles.connect("C1", THREAD)
    circles.revision += 2  # edited since it was connected, before the turn began
    turn = types.SimpleNamespace(task_metadata={"presence": {
        "event": {"provider": "slack", "account_id": "T1", "conversation_id": "C1", "thread_id": THREAD},
        "place": {"place_id": "place-C1-thread", "revision": circles.revision}}})
    circles.down = True
    bridge, digest, result = queue(circles, ctx=turn, thread_ts="1.9" if since == "another_thread" else THREAD)
    assert result["state"] == "queued"
    circles.down, circles.revision, fake = False, circles.revision + 1, FakeSlack(host)
    if since == "reconnected":
        circles.connect("C1", THREAD)
    assert _claims(bridge.store, fake, circles) == 1
    if reason:
        assert (_part(bridge)["state"], _part(bridge)["error"], fake.slots) == ("held", reason, [])
    else:
        assert _part(bridge)["state"] == "delivered" and _shared(fake, circles) == [("C1", THREAD)]
        assert host.records["F1"].sha256 == digest and _kept(bridge)["connected_revision"] == 1
        # Shown to be that same connection once, then only checked.
        assert [operation for operation, *_ in circles.asked] == ["bind", "check", "check"]


def test_a_person_gets_a_file_through_the_place_that_covers_their_conversation(queue, host):
    circles = Circles()
    circles.connect()  # the whole workspace
    bridge, digest, result = queue(circles, channel_id="U1")
    assert result["state"] == "queued" and circles.asked == [("bind", "", "")]  # Slack has not named D1 yet
    fake = FakeSlack(host)
    circles.script = [None, lambda: circles.places["", ""].update(state="silent")]
    assert _claims(bridge.store, fake, circles) == 1
    assert _part(bridge)["error"] == "Held: Team room is silent"
    assert fake.slots == [] and [request["users"] for request in fake.opened] == ["U1"]
    assert _kept(bridge)["conversation_id"] == "D1"
    circles.places["", ""]["state"] = "active"
    assert _claims(bridge.store, fake, circles) == 1
    assert _shared(fake, circles) == [("D1", "")] and len(fake.opened) == 1
    assert host.records["F1"].sha256 == digest and _part(bridge)["state"] == "delivered"
    assert circles.asked[1:] == [("check", "", ""), ("bind", "D1", ""), *[("check", "D1", "")] * 3]


def test_a_first_file_to_a_person_with_a_place_of_their_own_goes_when_sent_again(queue, host):
    circles = Circles(C9="active", D1="active")
    bridge, _digest, result = queue(circles, channel_id="U1")
    assert result["state"] == "queued" and _kept(bridge)["place_id"] == "place-C9"
    fake = FakeSlack(host)
    assert _claims(bridge.store, fake, circles) == 1
    assert (_part(bridge)["error"], fake.slots) == (UPLOAD_PLACE_UNANSWERED, [])  # It had named another place.
    # Slack named their conversation meanwhile, so the next file is asked about by its address.
    bridge, digest, _result = queue(circles, "file-2", channel_id="U1")
    assert circles.asked[-1] == ("bind", "D1", "")
    assert _claims(bridge.store, fake, circles, rounds=2, release=False) == 2
    assert _shared(fake, circles) == [("D1", "")] and host.records["F1"].sha256 == digest
    assert _part(bridge, "file-2")["state"] == "delivered"


def test_a_persons_conversation_is_known_from_what_they_wrote_there(tmp_path):
    store = BridgeStore(tmp_path)
    for number, message in enumerate([("T1", "D1", "U1"), ("T1", "C1", "U1"), ("T2", "D2", "U1"), ("T1", "D3", "U3")]):
        _heard(store, f"Ev{number}", *message)
    assert [store.direct_channel(*person) for person in (("T1", "U1"), ("T2", "U1"), ("T1", "U3"), ("T1", "U9"))] == [
        "D1", "D2", "D3", ""]


def test_a_file_waits_for_the_account_it_was_queued_under(tmp_path, queue, host):
    circles = Circles(C1="active")
    # The bridge signs in elsewhere while the tool waits for the Host's answer about T1.
    circles.script = [lambda: BridgeStore(tmp_path / "state").set_runtime(workspace_id="T2", bot_user_id="B2")]
    bridge, _digest, _result = queue(circles)
    row = _row(bridge.store)
    assert bridge.store.signed_in() == ("T2", "B2")
    assert (row["provider_account_id"], row["provider_bot_user_id"], _kept(bridge)["account_id"]) == ("T1", "B1", "T1")
    circles.asked.clear()
    fake = FakeSlack(host)
    # The stored sign-in is T1 again, but each worker answers for the account it signed in to itself.
    bridge.store.set_runtime(workspace_id="T1", bot_user_id="B1")
    for account in (("T2", "B2"), ("T2", "B1"), ("T1", "B2"), ("", "")):
        assert _claims(bridge.store, fake, circles, account=account) == 1
        part = _part(bridge)
        assert (part["state"], part["error"], part["attempts"]) == ("held", UPLOAD_ACCOUNT_CHANGED, 0)
    assert (circles.asked, fake.slots, fake.opened) == ([], [], [])
    assert _claims(bridge.store, fake, circles) == 1 and fake.published == ["F1"]


@pytest.mark.parametrize("identity", [
    {"places_version": 1}, {"places_version": 1, "presence_place_binding_version": True},
    {"places_version": 1, "presence_place_binding_version": 2}], ids=["no_bindings", "not_a_version", "later_version"])
def test_a_host_without_these_bindings_is_asked_as_before_and_cannot_clear_a_bound_file(queue, host, identity):
    circles = Circles(C1="active")
    current, circles.identity = circles.identity, identity
    bridge, _digest, result = queue(circles)
    assert result["state"] == "queued" and _row(bridge.store)["place_binding_json"] == ""
    fake = FakeSlack(host)
    assert _claims(bridge.store, fake, circles) == 1 and _shared(fake, circles) == [("C1", "")]
    assert circles.asked == [("", "C1", "")] * 3

    circles.identity = current
    bridge, _digest, _result = queue(circles, "file-2")
    circles.identity = identity  # Ouroboros went back to such a version while the file waited.
    assert _claims(bridge.store, fake, circles) == 1
    assert (_part(bridge, "file-2")["state"], _part(bridge, "file-2")["error"]) == ("held", UPLOAD_PLACE_UNCHECKED)
    circles.identity = current
    assert _claims(bridge.store, fake, circles) == 1 and fake.published == ["F1", "F2"]


UNREADABLE = {
    "unavailable": lambda facts: httpx.Response(503, json={"ok": False, "code": "places_unavailable"}),
    "not_json": lambda facts: httpx.Response(200, text="not JSON"),
    "not_an_object": lambda facts: httpx.Response(200, json=[facts]),
    "not_ok": lambda facts: httpx.Response(200, json={**facts, "ok": False}),
    "no_binding": lambda facts: httpx.Response(200, json={**facts, "binding": None}),
    "malformed_binding": lambda facts: httpx.Response(200, json={
        **facts, "binding": {**facts["binding"], "connected_revision": "1"}}),
    "another_conversation": lambda facts: httpx.Response(200, json={
        **facts, "binding": {**facts["binding"], "conversation_id": "C2"}}),
}


@pytest.mark.parametrize("unreadable", list(UNREADABLE))
def test_an_answer_that_cannot_be_read_allows_nothing(queue, host, unreadable):
    circles = Circles(C1="active")
    bridge, _digest, _result = queue(circles)
    fake, ordinary = FakeSlack(host), circles.answer
    circles.answer = lambda request: (ordinary(request) if request.url.path == "/identity"
                                      else UNREADABLE[unreadable](ordinary(request).json()))
    assert _claims(bridge.store, fake, circles) == 1
    assert (_part(bridge)["state"], _part(bridge)["error"], fake.slots) == ("held", PLACE_POLICY_UNREAD, [])
    _bridge, _digest, result = queue(circles, "file-2")
    assert (result["state"], result["reason"]) == ("held", UPLOAD_PLACE_UNANSWERED)
    circles.answer = ordinary
    assert _claims(bridge.store, fake, circles) == 1 and fake.published == ["F1"]


def test_a_fresh_slot_after_a_discarded_upload_keeps_the_same_place(queue, host):
    circles = Circles(C1="active")
    bridge, digest, _result = queue(circles)
    snapshot = _kept(bridge)
    fake = FakeSlack(host, complete_answers=[httpx.Response(200, json={"ok": False, "error": "file_not_found"})])
    assert _claims(bridge.store, fake, circles, rounds=4) == 2
    assert _part(bridge)["upload_attempts"][0]["failure"]["class"] == "upload_missing"
    assert fake.slots == ["F1", "F2"] and fake.published == ["F2"] and host.records["F2"].sha256 == digest
    assert _kept(bridge) == snapshot and (_part(bridge)["state"], _part(bridge)["attempts"]) == ("delivered", 2)


def test_a_completion_answer_that_was_lost_takes_no_fresh_slot(queue, host):
    circles = Circles(C1="active")
    bridge, _digest, _result = queue(circles)
    fake = FakeSlack(host)
    fake.complete_answers = [fake.shared_then_lost(httpx.ReadTimeout)]
    assert _claims(bridge.store, fake, circles, rounds=4) == 1
    assert (_part(bridge)["state"], fake.slots, fake.published) == ("uncertain", ["F1"], ["F1"])


@pytest.mark.parametrize("evidence", ["sign_in", "source_event", "none"])
def test_an_older_row_goes_only_to_a_workspace_on_record(tmp_path, host, evidence):
    bridge = _Bridge(tmp_path / "state")
    source, _digest = _source(tmp_path, 1024)
    bridge.upload(source, "file-1")
    with sqlite3.connect(bridge.store.path) as db:
        if evidence != "sign_in":  # The current sign-in was recorded only after the row was queued.
            db.execute("UPDATE outbox SET created_at=1000")
        if evidence == "source_event":
            db.execute("UPDATE outbox SET origin_json=?", (json.dumps({"source_event_id": "Ev1"}),))
    if evidence == "source_event":
        _heard(bridge.store, "Ev1", "T1", "C2", "U2")
    _left_by_1_13_1(bridge, 1, [_held_entry(1, accepted=False)])
    fake = FakeSlack(host, prefix="G")
    circles = Circles(C1="active")
    # A worker that does not know whom it signed in as sends nothing; the stored sign-in does not stand in for it.
    assert bridge.store.signed_in()[0] == "T1" and _claims(bridge.store, fake, circles, account=("", "")) == 1
    assert (_part(bridge)["state"], circles.asked, fake.slots) == ("held", [], [])
    assert _claims(bridge.store, fake, circles) == 1
    part = _part(bridge)
    if evidence == "none":
        assert (part["state"], part["error"], fake.slots) == ("held", UPLOAD_WORKSPACE_UNKNOWN, [])
    else:
        # Queued before the bridge kept a place connection: the place is asked about as before.
        assert part["state"] == "delivered" and fake.published == ["G1"]
        assert [operation for operation, *_ in circles.asked] == ["", "", ""]
