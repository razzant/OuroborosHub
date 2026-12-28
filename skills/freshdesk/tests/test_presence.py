"""The companion's Presence protocol against a scripted host and the loopback Freshdesk."""
from __future__ import annotations

import importlib.util
import json
import socket
import sys
import time
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_freshdesk import KEY, FakeFreshdesk  # noqa: E402
from freshdesk_lib.host import HostLink, HostUnavailable  # noqa: E402
from freshdesk_lib.presence import Presence  # noqa: E402
from freshdesk_lib.sends import Sends  # noqa: E402
from freshdesk_lib.service import Service, write_settings  # noqa: E402
from freshdesk_lib.store import dump  # noqa: E402

HOST = "example.freshdesk.com"
CAPABLE = {"places_version": 1, "presence_explicit_completion": 1, "presence_identity": 1,
           "presence_delivery_version": 1, "presence_work_output_version": 1, "presence_continuation_version": 1,
           "presence_continuation_versions": [1, 2]}


class ScriptedHost:
    def __init__(self, identity=None, state="active"):
        self.identity_answer = dict(CAPABLE if identity is None else identity)
        self.state = state
        self.revision = 1  # the place's connection; a disconnect and reconnect makes a new one
        self.turns, self.reports, self.works = [], [], {}
        self.answers: dict = {}
        self.calls: list = []  # the order of bind and turn calls
        self.down = False  # the Host Service does not answer
        self.invalid = False  # the host calls a retained binding invalid

    def identity(self):
        return self.identity_answer

    def place(self, account_id, conversation_id="", thread_id=""):
        if self.down:
            raise HostUnavailable("host_unreachable")
        return {"state": self.state, "label": "Freshdesk"}

    def bind(self, account_id, conversation_id, thread_id, *, require_place=True):
        if self.down:
            raise HostUnavailable("host_unreachable")
        self.calls.append(("bind", conversation_id))
        if self.state == "unbound":
            return {"ok": True, "allowed": False, "binding": None, "state": "unknown", "code": "place_not_connected"}
        return {"ok": True, "allowed": self.state == "active", "state": self.state, "binding": {
            "version": 1, "connector": "freshdesk", "provider": "freshdesk", "account_id": account_id,
            "conversation_id": conversation_id, "thread_id": thread_id, "place_id": "p-1",
            "connected_revision": self.revision}}

    def check(self, binding, account_id, conversation_id, thread_id):
        if self.down:
            raise HostUnavailable("host_unreachable")
        if self.invalid:
            return {"ok": False, "code": "place_binding_invalid", "disposition": "rejected"}
        if binding["connected_revision"] != self.revision or self.state == "unbound":
            return {"ok": True, "allowed": False, "state": "disconnected", "code": "place_disconnected"}
        return {"ok": True, "allowed": self.state == "active", "state": self.state, "code": f"place_{self.state}"}

    def turn(self, payload):
        self.calls.append(("turn", payload["event"]["source_event_id"]))
        self.turns.append(payload)
        answer = self.answers.get(payload["event"]["source_event_id"], (200, {"status": "completed", "outcome": "silent"}))
        return answer() if callable(answer) else answer

    def work(self, ref):
        return self.works.get(ref, (404, {}))

    def delivery(self, report):
        self.reports.append(report)
        return 200, {"ok": True, "recorded": True, "duplicate": False}


@pytest.fixture()
def fake():
    server = FakeFreshdesk()
    server.base = server.start()
    yield server
    server.stop()


@pytest.fixture()
def wired(fake, tmp_path):
    write_settings(tmp_path, {"domain": HOST})
    host = ScriptedHost()
    service = Service(tmp_path, lambda: KEY, base_url=fake.base, timeout=3.0, host=host)
    store = service.store()
    presence = Presence(store, host, sends=Sends(service), account=HOST)
    yield presence, host, service, store
    presence.close()
    store.close()


def queue(store, event_id, ticket_id, seq):
    event = {"source_event_id": event_id, "provider": "freshdesk", "account_id": HOST, "conversation_id": str(ticket_id),
             "thread_id": str(ticket_id), "conversation_key": f"freshdesk:{HOST}:{ticket_id}:{ticket_id}",
             "actor": {"platform": "freshdesk", "attribution": "unknown"}, "conversation": {}, "message": {},
             "text": "x", "facts": ["any_message"]}
    store.db.execute("INSERT INTO inbox(source_event_id, ticket_id, seq, event) VALUES(?,?,?,?)",
                     (event_id, str(ticket_id), seq, dump(event)))


def drain(presence):
    for _ in range(50):
        presence.settle()
        if not presence.inflight:
            return
        time.sleep(0.02)


def test_an_older_host_is_a_visible_gap(wired):
    presence, host, _, store = wired
    host.identity_answer = {**CAPABLE, "presence_continuation_versions": [1]}
    capabilities = presence.negotiate()
    assert capabilities["ready"] is False and capabilities["missing"] == ["presence_continuation_versions[2]"]
    assert store.gaps()[0]["code"] == "host_capability_gap"


def test_each_ticket_offers_its_oldest_event_first(wired):
    presence, host, _, store = wired
    queue(store, "a1", 1, 1)
    queue(store, "a2", 1, 2)
    queue(store, "b1", 2, 3)
    presence.dispatch()
    drain(presence)
    assert [t["event"]["source_event_id"] for t in host.turns] == ["a1", "b1"]
    assert {t["continuation_version"] for t in host.turns} == {2} and host.turns[0]["delivery_reporting_version"] == 1
    presence.dispatch()
    drain(presence)
    assert [t["event"]["source_event_id"] for t in host.turns] == ["a1", "b1", "a2"]


def test_a_retry_keeps_the_event_at_the_head_of_its_ticket(wired):
    presence, host, _, store = wired
    queue(store, "a1", 1, 1)
    queue(store, "a2", 1, 2)
    host.answers["a1"] = (429, {"ok": False, "code": "presence_capacity_full", "disposition": "retry", "retry_after": 1})
    presence.dispatch()
    drain(presence)
    presence.dispatch()
    drain(presence)
    assert [t["event"]["source_event_id"] for t in host.turns] == ["a1"]  # a2 waits behind its ticket's head
    row = store.one("SELECT state, due FROM inbox WHERE source_event_id='a1'")
    assert row["state"] == "ready" and row["due"] > time.time()


@pytest.mark.parametrize("answer, state", [
    ((200, {"ok": False, "disposition": "retained", "turn_ref": "t-1"}), "retained"),
    ((409, {"ok": False, "code": "presence_attempt_outcome_unknown", "disposition": "retained", "turn_ref": "t-1"}),
     "retained"),
    ((409, {"ok": False, "code": "presence_event_identity_conflict", "disposition": "rejected"}), "rejected"),
    ((403, {"ok": False, "code": "place_not_connected", "disposition": "blocked"}), "blocked"),
    ((409, {"ok": False, "code": "presence_bindings_unreadable", "disposition": "blocked"}), "blocked"),
    ((409, {"ok": False, "code": "presence_start_unwritable", "disposition": "retry"}), "ready"),
    ((503, {"ok": False}), "ready"),  # no disposition and no answer: retryable, never decided by status
])
def test_dispositions_are_followed_whatever_the_status(wired, answer, state):
    presence, host, _, store = wired
    queue(store, "a1", 1, 1)
    host.answers["a1"] = answer
    presence.dispatch()
    drain(presence)
    assert store.one("SELECT state FROM inbox WHERE source_event_id='a1'")["state"] == state
    if state == "retained":  # its work is observed through /presence/work, never resubmitted
        assert tuple(store.one("SELECT ref, kind FROM refs")) == ("t-1", "turn")


def test_a_blocked_event_is_offered_again_after_repair_and_its_ticket_follows(wired):
    presence, host, _, store = wired
    queue(store, "a1", 1, 1)
    queue(store, "a2", 1, 2)
    host.answers["a1"] = (409, {"ok": False, "code": "presence_bindings_unreadable", "disposition": "blocked"})
    presence.dispatch()
    drain(presence)
    del host.answers["a1"]  # repaired
    store.db.execute("UPDATE inbox SET due=0 WHERE source_event_id='a1'")
    for _ in range(2):
        presence.dispatch()
        drain(presence)
    assert [t["event"]["source_event_id"] for t in host.turns] == ["a1", "a1", "a2"]
    assert {r["state"] for r in store.rows("SELECT state FROM inbox")} == {"accepted"}


def test_an_event_offered_when_the_companion_ended_is_offered_again(wired):
    spec = importlib.util.spec_from_file_location("freshdesk_companion", ROOT / "scripts" / "watcher.py")
    companion = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(companion)
    presence, host, _, store = wired
    store.set_meta("connected_at", "2026-01-05T09:00:00Z")  # the connection that heard it still stands
    queue(store, "a1", 1, 1)
    store.db.execute("UPDATE inbox SET state='submitting', connection='2026-01-05T09:00:00Z'")
    companion.recover(store, starting=True)
    presence.dispatch()
    drain(presence)
    assert [t["event"]["source_event_id"] for t in host.turns] == ["a1"]
    queue(store, "b1", 2, 2)  # offered under a connection that ended and came back: the event ends with it
    store.db.execute("UPDATE inbox SET state='submitting', connection='2026-01-05T09:00:00Z' "
                     "WHERE source_event_id='b1'")
    store.set_meta("connected_at", "2026-01-05T10:00:00Z")
    companion.recover(store, starting=True)
    assert store.one("SELECT state FROM inbox WHERE source_event_id='b1'")["state"] == "ended"
    queue(store, "c1", 3, 3)  # no connection at all now
    store.db.execute("UPDATE inbox SET state='submitting', connection='2026-01-05T10:00:00Z' "
                     "WHERE source_event_id='c1'")
    store.db.execute("DELETE FROM meta WHERE key='connected_at'")
    companion.recover(store, starting=True)
    assert store.one("SELECT state FROM inbox WHERE source_event_id='c1'")["state"] == "ended"


def test_a_released_output_is_posted_once_as_a_private_note_and_reported(wired, fake):
    presence, host, service, store = wired
    ticket = fake.add_ticket(subject="Refund", description="please")
    queue(store, "e1", ticket["id"], 1)
    host.answers["e1"] = (200, {"status": "continuing", "outcome": "deferred", "text": "", "turn_ref": "w-1",
                                "continuation_ref": "w-1", "continuation_version": 2})
    presence.dispatch()
    drain(presence)
    host.works["w-1"] = (200, {"status": "completed", "outcome": "message", "text": "Refund issued today.",
                               "output_ref": "out-1", "outputs": [{"output_ref": "out-1", "outcome": "message",
                                                                   "text": "Refund issued today."}]})
    store.db.execute("UPDATE refs SET due=0")
    presence.poll_refs()
    presence.deliver_outputs()
    presence.deliver_outputs()
    entries = fake.conversations[ticket["id"]]
    assert [(e["body_text"], e["private"]) for e in entries] == [("Refund issued today.", True)]
    presence.report_receipts()
    [report] = host.reports
    assert report["origin"] == {"kind": "automatic", "source_event_id": "e1"}
    assert (report["conversation_id"], report["thread_id"], report["part_id"], report["state"]) == (
        str(ticket["id"]), str(ticket["id"]), "0", "delivered")
    assert report["message"] == {"message_id": str(entries[0]["id"])} and report["text"] == "Refund issued today."


def test_a_tool_reply_is_reported_with_its_task(wired, fake):
    presence, host, service, store = wired
    ticket = fake.add_ticket(subject="A", description="b")
    result = Sends(service).reply({"task_id": "task-7"}, account_id=HOST, ticket_id=ticket["id"], text="Hello",
                                  request_id="r-1")
    assert result["ok"]
    presence.report_receipts()
    [report] = host.reports
    assert report["delivery_id"] == "r-1" and report["state"] == "accepted"
    assert report["origin"] == {"kind": "tool", "task_id": "task-7"}


def test_a_send_with_no_place_reports_nothing(wired, fake):
    presence, host, service, store = wired
    host.state = "unbound"
    ticket = fake.add_ticket(subject="A", description="b")
    assert Sends(service).reply(None, account_id=HOST, ticket_id=ticket["id"], text="Hello", request_id="r-2")["ok"]
    presence.report_receipts()
    assert host.reports == [] and store.journal("r-2")["report_state"] == "none"


@pytest.mark.parametrize("state, code", [("silent", "place_silent"), ("unbound", "place_not_connected")])
def test_a_silent_or_disconnected_place_holds_a_released_output(wired, fake, state, code):
    presence, host, _, store = wired
    ticket = fake.add_ticket(subject="A", description="b")
    store.db.execute("INSERT INTO outputs(output_ref, ticket_id, text, source_event_id) VALUES('o-2', ?, 'Text', 'e2')",
                     (str(ticket["id"]),))
    host.state = state
    presence.deliver_outputs()
    assert fake.conversations[ticket["id"]] == []
    assert store.one("SELECT state FROM outputs WHERE output_ref='o-2'")["state"] == "held"
    assert json.loads(store.one("SELECT detail FROM outputs WHERE output_ref='o-2'")["detail"])["code"] == code


@pytest.mark.parametrize("reconnected", [False, True])
def test_work_queued_before_a_disconnect_stays_held_even_after_reconnect(wired, fake, reconnected):
    presence, host, _, store = wired
    host.identity_answer = {**CAPABLE, "presence_place_binding_version": 1}
    assert presence.negotiate()["place_binding"] is True
    ticket = fake.add_ticket(subject="Refund", description="please")
    queue(store, "e1", ticket["id"], 1)
    host.answers["e1"] = (200, {"status": "continuing", "outcome": "deferred", "text": "", "turn_ref": "w-1",
                                "continuation_ref": "w-1", "continuation_version": 2})
    presence.dispatch()
    drain(presence)
    assert json.loads(store.one("SELECT binding FROM refs WHERE ref='w-1'")["binding"])["connected_revision"] == 1
    if reconnected:
        host.revision += 1  # the owner disconnected the place and connected it again
    else:
        host.state = "unbound"
    host.works["w-1"] = (200, {"status": "completed", "outcome": "message", "text": "Refund issued today.",
                               "output_ref": "out-1", "outputs": [{"output_ref": "out-1", "outcome": "message",
                                                                   "text": "Refund issued today."}]})
    store.db.execute("UPDATE refs SET due=0")
    presence.poll_refs()
    presence.deliver_outputs()
    assert fake.conversations[ticket["id"]] == []
    row = store.one("SELECT state, detail FROM outputs WHERE output_ref='out-1'")
    assert row["state"] == "held" and json.loads(row["detail"])["code"] == "place_disconnected"


def test_a_bound_output_is_posted_while_its_place_stays_active(wired, fake):
    presence, host, _, store = wired
    host.identity_answer = {**CAPABLE, "presence_place_binding_version": 1}
    presence.negotiate()
    ticket = fake.add_ticket(subject="Refund", description="please")
    queue(store, "e1", ticket["id"], 1)
    host.answers["e1"] = (200, {"status": "completed", "outcome": "message", "text": "Done.", "output_ref": "t:final",
                                "turn_ref": "t", "continuation_version": 2})
    presence.dispatch()
    drain(presence)
    presence.deliver_outputs()
    assert [(e["body_text"], e["private"]) for e in fake.conversations[ticket["id"]]] == [("Done.", True)]


def bound(presence, host):
    host.identity_answer = {**CAPABLE, "presence_place_binding_version": 1}
    assert presence.negotiate()["place_binding"] is True


def test_the_place_is_bound_before_the_event_is_offered(wired, fake):
    presence, host, _, store = wired
    bound(presence, host)
    ticket = fake.add_ticket(subject="Refund", description="please")
    queue(store, "e1", ticket["id"], 1)
    host.down = True  # the host does not answer the bind: the event waits rather than going out unbound
    presence.dispatch()
    drain(presence)
    assert host.turns == [] and store.one("SELECT state FROM inbox WHERE source_event_id='e1'")["state"] == "ready"
    host.down = False
    store.db.execute("UPDATE inbox SET due=0")
    presence.dispatch()
    drain(presence)
    assert host.calls == [("bind", str(ticket["id"])), ("turn", "e1")]


def test_a_binding_the_host_calls_invalid_holds_the_output(wired, fake):
    presence, host, _, store = wired
    bound(presence, host)
    ticket = fake.add_ticket(subject="Refund", description="please")
    queue(store, "e1", ticket["id"], 1)
    host.answers["e1"] = (200, {"status": "completed", "outcome": "message", "text": "Done.", "output_ref": "t:final",
                                "turn_ref": "t", "continuation_version": 2})
    presence.dispatch()
    drain(presence)
    host.invalid = True
    presence.deliver_outputs()
    row = store.one("SELECT state, hold FROM outputs WHERE output_ref='t:final'")
    assert (row["state"], row["hold"]) == ("held", "place_binding_invalid") and fake.conversations[ticket["id"]] == []


def test_a_host_blip_keeps_the_output_queued_and_it_goes_out_later(wired, fake):
    presence, host, _, store = wired
    ticket = fake.add_ticket(subject="A", description="b")
    store.db.execute("INSERT INTO outputs(output_ref, ticket_id, text, source_event_id) VALUES('o-3', ?, 'Text', 'e3')",
                     (str(ticket["id"]),))
    host.down = True
    presence.deliver_outputs()
    row = store.one("SELECT state, due FROM outputs WHERE output_ref='o-3'")
    assert row["state"] == "queued" and row["due"] > time.time()
    host.down = False
    store.db.execute("UPDATE outputs SET due=0")
    presence.deliver_outputs()
    assert [e["body_text"] for e in fake.conversations[ticket["id"]]] == ["Text"]


def test_an_output_held_at_its_own_check_goes_out_once_the_place_is_active(wired, fake):
    presence, host, _, store = wired
    ticket = fake.add_ticket(subject="A", description="b")
    store.db.execute("INSERT INTO outputs(output_ref, ticket_id, text, source_event_id) VALUES('o-4', ?, 'Text', 'e4')",
                     (str(ticket["id"]),))
    host.state = "silent"  # the place turned Silent between the host's release and this post
    presence.deliver_outputs()
    assert store.one("SELECT state FROM outputs WHERE output_ref='o-4'")["state"] == "held"
    assert presence.resume_held() == 1  # still Silent: it is held again, nothing posted
    presence.deliver_outputs()
    assert fake.conversations[ticket["id"]] == []
    host.state = "active"
    presence.resume_held()
    presence.deliver_outputs()
    assert [e["body_text"] for e in fake.conversations[ticket["id"]]] == ["Text"]
    assert store.gaps() == []  # its hold is over


@pytest.mark.parametrize("base, address", [
    ("http://localhost:8767", ("127.0.0.1", 8767)),
    ("http://127.0.0.1:8888", ("127.0.0.1", 8888)),
    ("http://[::1]", ("::1", 80)),
])
def test_host_link_connects_directly_and_never_follows_redirects(monkeypatch, base, address):
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:8080")
    monkeypatch.setenv("no_proxy", "")
    connect = Mock()
    monkeypatch.setattr(socket, "create_connection", connect)
    wire = connect.return_value
    wire.makefile.side_effect = [
        BytesIO(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}'),
        BytesIO(b'HTTP/1.1 307 Redirect\r\nLocation: http://example.invalid/\r\n\r\n'),
    ]
    token = Mock(side_effect=["fixture-one", "fixture-two"])
    host = HostLink(token, base)
    token.assert_not_called()
    assert host.identity() == {}
    with pytest.raises(HostUnavailable, match="host_redirect"):
        host.delivery({"state": "sent"})
    assert [call.args[0] for call in connect.call_args_list] == [address, address]
    sent = b"".join(call.args[0] for call in wire.sendall.call_args_list)
    assert b"GET /identity HTTP/1.1" in sent and b"POST /presence/delivery HTTP/1.1" in sent
    for value in ("fixture-one", "fixture-two"):
        assert sent.count(f"x-skill-token: {value}\r\n".encode()) == 1
        assert value not in str(host) and value not in repr(host)


@pytest.mark.parametrize("base", ["http://example.invalid", "ftp://127.0.0.1", "http://user@localhost"])
def test_host_link_checks_origin_before_reading_token(base):
    token = Mock()
    with pytest.raises(ValueError):
        HostLink(token, base)
    token.assert_not_called()


def test_an_invalid_binding_is_a_verdict_and_an_outage_is_not():
    def answering(status, body):
        return HostLink(lambda: "fixture-skill-token", transport=lambda *_: (status, body))

    verdict = answering(400, {"ok": False, "code": "place_binding_invalid", "disposition": "rejected"})
    assert verdict.check({"version": 1}, HOST, "1", "1")["code"] == "place_binding_invalid"
    with pytest.raises(HostUnavailable):
        answering(503, {"ok": False}).check({"version": 1}, HOST, "1", "1")


def companion_module():
    spec = importlib.util.spec_from_file_location("freshdesk_companion_cycle", ROOT / "scripts" / "watcher.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_hold_made_during_an_active_cycle_goes_out_on_the_next(wired, fake):
    presence, host, _, store = wired
    cycle = companion_module().presence_cycle
    ticket = fake.add_ticket(subject="A", description="b")
    store.db.execute("INSERT INTO outputs(output_ref, ticket_id, text, source_event_id) VALUES('o-5', ?, 'Text', 'e5')",
                     (str(ticket["id"]),))
    flips = iter(["silent"])  # the owner made the place Silent right after this cycle read it as Active
    helpdesk_wide = host.place

    def place(account_id, conversation_id="", thread_id=""):
        state = next(flips, None) if conversation_id else None
        return {"state": state, "label": "Freshdesk"} if state else helpdesk_wide(account_id, conversation_id, thread_id)

    host.place = place
    assert cycle(presence, store) == "active"
    assert store.one("SELECT state FROM outputs WHERE output_ref='o-5'")["state"] == "held"
    assert cycle(presence, store) == "active"  # Active again: released on this very next cycle
    assert [e["body_text"] for e in fake.conversations[ticket["id"]]] == ["Text"]


def test_a_removed_place_offers_nothing_and_ends_answers_that_settle_late(wired):
    presence, host, _, store = wired
    cycle = companion_module().presence_cycle
    store.set_meta("connected_at", "2026-01-05T09:00:00Z")
    queue(store, "a1", 1, 1)
    queue(store, "a2", 1, 2)
    queue(store, "b1", 2, 3)
    queue(store, "c1", 3, 4)
    store.db.execute("UPDATE inbox SET state='submitting' WHERE source_event_id='c1'")  # in flight at the removal
    host.state = "unbound"
    assert cycle(presence, store) == "unbound"
    drain(presence)
    assert host.turns == [] and store.meta("connected_at") is None
    store.db.execute("UPDATE inbox SET state='ready' WHERE source_event_id='c1'")  # its answer came back as retry
    cycle(presence, store)
    assert {r["state"] for r in store.rows("SELECT state FROM inbox")} == {"ended"} and host.turns == []
    assert store.meta("connection_ended")["events_not_offered"] == 4


def test_an_event_whose_place_went_away_is_not_offered(wired, fake):
    presence, host, _, store = wired
    bound(presence, host)
    ticket = fake.add_ticket(subject="Refund", description="please")
    queue(store, "e1", ticket["id"], 1)
    host.state = "unbound"  # removed between the cycle's place read and this offer
    presence.dispatch()
    drain(presence)
    row = store.one("SELECT state, due FROM inbox WHERE source_event_id='e1'")
    assert host.turns == [] and row["state"] == "ready" and row["due"] > time.time()


def test_an_answer_that_returns_after_a_reconnect_is_not_offered_again(wired):
    presence, host, _, store = wired
    store.set_meta("connected_at", "2026-01-05T09:00:00Z")
    queue(store, "a1", 1, 1)
    host.answers["a1"] = (429, {"ok": False, "code": "presence_capacity_full", "disposition": "retry"})
    presence.dispatch()
    store.set_meta("connected_at", "2026-01-05T10:00:00Z")  # removed and connected again while the turn ran
    drain(presence)
    assert store.one("SELECT state FROM inbox WHERE source_event_id='a1'")["state"] == "ended"
    presence.dispatch()
    drain(presence)
    assert [t["event"]["source_event_id"] for t in host.turns] == ["a1"]  # offered once, never again


def test_an_output_whose_note_was_recorded_uncertain_stays_uncertain(wired, fake):
    import hashlib
    presence, host, _, store = wired
    ticket = fake.add_ticket(subject="A", description="b")
    store.db.execute("INSERT INTO outputs(output_ref, ticket_id, text, source_event_id) VALUES('o-9', ?, 'Text', 'e9')",
                     (str(ticket["id"]),))
    from freshdesk_lib.store import digest
    request_id = "output:" + hashlib.sha256(b"o-9").hexdigest()[:40]
    same_call = digest({"ticket": str(ticket["id"]), "text": "Text", "html": False, "public": False, "notify": [],
                        "edit": "", "files": []})  # the companion ended mid-call; recover() recorded it uncertain
    store.db.execute("INSERT INTO journal(request_id, tool, digest, host, agent_id, ticket_id, state, attempted_at) "
                     "VALUES(?, 'freshdesk_note', ?, ?, '9001', ?, 'uncertain', '2026-01-05T09:00:00Z')",
                     (request_id, same_call, HOST, str(ticket["id"])))
    presence.deliver_outputs()
    row = store.one("SELECT state FROM outputs WHERE output_ref='o-9'")
    assert row["state"] == "uncertain" and fake.conversations[ticket["id"]] == []
