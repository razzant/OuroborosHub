"""The tool checks Places per send. The companion discovers reporting independently."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from itertools import repeat
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from lib.host_adapter import LoopbackPresenceHostAdapter, PLACE_POLICY_UNREAD
from lib.runtime import EmailRuntime
from lib.service import MailService
from lib.store import EmailStore
from test_binding_core import release_hold
from test_delivery_reports import enqueue, ready_reports
from test_transport import FakeClient, FakeIMAP
from test_unsent_mail_rule_a import draft_raw, mail as gmail_mail


ACCOUNT = "bot@example.org"
URL = "http://127.0.0.1:8767"
mail = gmail_mail
CAPABLE = {"presence_delivery_version": 1, "places_version": 1, "presence_place_binding_version": 1,
           "presence_identity": 1, "presence_continuation_versions": [2]}
SUPPORTED = {"version": 1, "status": "supported", "presence_identity": 1, "presence_continuation_version": 2}


class Wire:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.probes = 0
        self.paused = self.lose_ack = False
        self.reports, self.turns, self.places = [], [], []

    def __call__(self, request):
        assert request.headers["X-Skill-Token"] == "fixture"
        if request.url.path == "/identity":
            self.probes += 1
            assert request.extensions["timeout"]["read"] == 10
            answer = next(self.answers)
            if callable(answer):
                answer = answer()
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, int):
                return httpx.Response(answer, text="private response")
            return httpx.Response(200, json=answer)
        if request.url.path == "/presence/place":
            params = request.url.params
            self.places.append((params.get("operation"), params["conversation_id"], params["thread_id"], params.get("match")))
            binding = {"conversation_id": params["conversation_id"], "thread_id": params["thread_id"],
                       "place_id": "p"}
            if params.get("operation") == "check":
                assert json.loads(params["binding"]) == binding
            return httpx.Response(200, json={"allowed": not self.paused, "binding": binding,
                                             "state": "paused" if self.paused else "active"})
        if request.url.path == "/presence/turn":
            self.turns.append(json.loads(request.content))
            return httpx.Response(200, json={"status": "completed", "outcome": "silent"})
        assert request.url.path == "/presence/delivery"
        self.reports.append(json.loads(request.content))
        if self.lose_ack:
            self.lose_ack = False
            raise httpx.ReadTimeout("lost ACK")
        return httpx.Response(200, json={"ok": True, "recorded": True})


@pytest.fixture
def tool_wire(monkeypatch):
    # Replace only the HTTP transport. Every adapter the service opens starts with unknown capabilities.
    wire = Wire()
    wire.answers = repeat(CAPABLE)
    monkeypatch.delenv("HOST_SERVICE_URL", raising=False)
    monkeypatch.delenv("HOST_SERVICE_TOKEN", raising=False)

    def adapter(*args, **kwargs):
        sync = httpx.Client(timeout=10, transport=httpx.MockTransport(wire))
        return LoopbackPresenceHostAdapter(*args, **kwargs, place_http_client=sync)

    monkeypatch.setattr("lib.service.LoopbackPresenceHostAdapter", adapter)
    return wire


@pytest.fixture
def tool(tmp_path, tool_wire):
    return MailService(SimpleNamespace(get_state_dir=lambda: tmp_path, get_settings=lambda _: {"EMAIL_USER": ACCOUNT},
                                       get_skill_token=lambda: "fixture"))


@pytest.fixture
def send(tool, tool_wire):
    def queue(rid):
        before = tool_wire.probes
        result = tool.send(account_id=ACCOUNT, to="reader@example.org", body="Hello", request_id=rid)
        assert tool_wire.probes == before + 1
        assert result["ok"] and result["receipt"]["delivery_reporting"]["version"] == -1
        return result["receipt"]

    return queue


@asynccontextmanager
async def companion(tmp_path, wire, *, async_wire=None, mailbox=None):
    async with httpx.AsyncClient(transport=httpx.MockTransport(async_wire or wire)) as http:
        with httpx.Client(timeout=10, transport=httpx.MockTransport(wire)) as sync:
            host = LoopbackPresenceHostAdapter("a" * 32, host_service_url=URL, skill_token="fixture",
                                               http_client=http, place_http_client=sync, account_id=ACCOUNT)
            store = mailbox.store if mailbox else EmailStore(tmp_path)
            client = mailbox.runtime.client if mailbox else FakeClient(FakeIMAP(1800000000))
            yield EmailRuntime(store, client, host, account="google:one" if mailbox else ACCOUNT)


def test_reply_binds_both_roots_and_recipient_once_and_never_rebinds_on_replay(tmp_path, tool, tool_wire):
    emitted = "<source@example.org>"
    original = emitted + " (old spelling)"
    EmailStore(tmp_path).ingest({"uid": 1, "message_id": original, "sender": "reader@example.org"})
    args = dict(account_id=ACCOUNT, reply_to_message_id=original, conversation_id=original, thread_id=original,
                emitted_conversation_id=emitted, to="Reader@example.org", body="Hello", request_id="reply")
    result = tool.send(**args)
    assert result["ok"] and tool.send(**args)["deduplicated"]
    assert tool_wire.probes == 1
    assert tool_wire.places == [("bind", original, original, None), ("bind", emitted, emitted, None),
                                ("bind", "reader@example.org", "", "exact_casefold")]
    assert result["receipt"]["delivery_reporting"]["place_match"] == {
        "place_binding": "scope", "emitted_place_binding": "scope", "recipient_places": "exact_casefold"}


def test_tool_retries_a_failed_lookup_and_does_not_keep_a_legacy_answer(tmp_path, tool, tool_wire):
    tool_wire.answers = iter([503, {}, CAPABLE])
    args = dict(account_id=ACCOUNT, to="reader@example.org", body="Hello")
    with pytest.raises(httpx.HTTPStatusError):
        tool.send(**args, request_id="first")
    assert tool_wire.probes == 1 and EmailStore(tmp_path).receipt("first") is None
    first = tool.send(**args, request_id="first")["receipt"]["delivery_reporting"]
    assert tool_wire.probes == 2 and not tool_wire.places
    assert first["binding_support"] == "unsupported" and "place_match" not in first
    second = tool.send(**args, request_id="second")["receipt"]["delivery_reporting"]
    assert tool_wire.probes == 3 and "recipient_places" in second
    assert first["version"] == second["version"] == -1


def test_poll_and_send_share_one_lazily_opened_client(monkeypatch):
    host = LoopbackPresenceHostAdapter("", host_service_url=URL, skill_token="fixture", sync_only=True)
    opening, polling = Event(), Event()

    def client(**kwargs):
        opening.set()
        assert polling.wait(30)
        return object()

    monkeypatch.setattr(httpx, "Client", client)
    with ThreadPoolExecutor(max_workers=1) as pool:
        sending = pool.submit(host._place_client)
        assert opening.wait(30)
        polling.set()
        assert host._place_client() is sending.result()


@pytest.mark.parametrize("failure,reason", [(httpx.ConnectError("private cause"), "ConnectError"),
                                            (403, "HTTP 403"), (httpx.ReadTimeout("private URL"), "ReadTimeout")])
def test_first_bound_tool_send_recovers_without_intake_and_retries_only_the_report(tmp_path, send, tool_wire, failure, reason):
    async def run():
        wire = Wire(failure, CAPABLE)
        async with companion(tmp_path, wire) as runtime:
            await runtime.discover_support()
            status = runtime.store.status()["delivery_support"]
            assert not runtime.process_outbox() and wire.probes == 1
            receipt = send("first")
            assert tool_wire.probes == wire.probes == 1 and runtime.store.status()["delivery_support"] == status
            root = receipt["provider_message_id"]
            assert tool_wire.places == [("bind", root, root, None), ("bind", "reader@example.org", "", "exact_casefold")]
            assert runtime.process_outbox()
            assert wire.probes == 2 and len(runtime.client.sent) == 1
            assert wire.places == [("check", root, root, None), ("check", "reader@example.org", "", "exact_casefold")] * 2
            assert status == {"version": 0, "status": "unavailable", "last_error": reason,
                              "presence_identity": 0, "presence_continuation_version": 0}
            assert runtime.store.status()["delivery_support"] == SUPPORTED
            wire.lose_ack = True
            assert await runtime.process_delivery_report()
            ready_reports(runtime.store)
            assert await runtime.process_delivery_report()
            assert wire.reports[0] == wire.reports[1] and wire.reports[0]["state"] == "accepted"
            assert not runtime.process_outbox() and len(runtime.client.sent) == 1 and wire.probes == 2
    asyncio.run(run())


def test_still_down_discloses_only_this_send_and_never_backfills_it(tmp_path, send):
    async def run():
        wire = Wire(403, httpx.ReadTimeout("private URL"), CAPABLE)
        async with companion(tmp_path, wire) as runtime:
            await runtime.discover_support()
            send("first")
            assert runtime.process_outbox() and wire.probes == 2
            first = runtime.store.receipt("first")
            assert first["state"] == "completed" and first["delivery_reporting"]["status"] == "unavailable"
            assert runtime.store.status()["delivery_support"]["last_error"] == "ReadTimeout"
            assert not await runtime.process_delivery_report()
            send("second")
            assert runtime.process_outbox() and await runtime.process_delivery_report()
            assert wire.probes == 3 and len(runtime.client.sent) == 2
            assert wire.reports[0]["message"]["message_id"] == runtime.client.sent[1]["Message-ID"]
            assert not await runtime.process_delivery_report() and runtime.store.receipt("first") == first
    asyncio.run(run())


@pytest.mark.parametrize("answer,mode", [({}, 0), (CAPABLE, 1)])
def test_definite_answer_beats_stale_sqlite_without_more_probes(tmp_path, send, answer, mode):
    async def run():
        wire = Wire(answer)
        async with companion(tmp_path, wire) as runtime:
            await runtime.discover_support()
            runtime.store.put("delivery_support", {"version": 1 - mode, "status": "unsupported" if mode else "supported"})
            for rid in ("one", "two"):
                send(rid)
                assert runtime.process_outbox()
                assert runtime.store.receipt(rid)["delivery_reporting"]["version"] == mode
                assert runtime.store.status()["delivery_support"]["version"] == mode
                assert bool(await runtime.process_delivery_report()) == bool(mode)
            assert wire.probes == 1 and len(runtime.client.sent) == 2
    asyncio.run(run())


@pytest.mark.parametrize("hold", [True, False])
def test_released_hold_or_provider_retry_reconsiders_unsent_mode_zero(tmp_path, send, hold):
    async def run():
        def outage():
            wire.paused = hold  # The Place can pause while the optional identity request is in flight.
            return 503

        wire = Wire(403, outage, CAPABLE)
        async with companion(tmp_path, wire) as runtime:
            await runtime.discover_support()
            original = send("waiting")
            runtime.client.fail_connect = not hold
            assert runtime.process_outbox() and not runtime.client.sent and wire.probes == 2
            waiting = runtime.store.receipt("waiting")
            assert waiting["delivery_reporting"]["version"] == 0
            assert waiting["delivery_reporting"]["status"] == "unavailable"
            assert waiting["state"] == ("held" if hold else "retry")
            assert waiting["attempts"] == (0 if hold else 1)
            wire.paused = runtime.client.fail_connect = False
            release_hold(runtime.store)
            assert runtime.process_outbox() and await runtime.process_delivery_report()
            assert wire.probes == 3 and len(runtime.client.sent) == 1
            assert wire.reports[0]["message"]["message_id"] == original["provider_message_id"]
    asyncio.run(run())


def test_a_lease_lost_during_discovery_prevents_submission(tmp_path, send):
    async def run():
        def another_worker_takes_over():
            with runtime.store._connect() as db:
                db.execute("UPDATE outbox SET lease_token='replacement' WHERE state='processing'")
            return CAPABLE

        wire = Wire(503, another_worker_takes_over)
        async with companion(tmp_path, wire) as runtime:
            await runtime.discover_support()
            send("leased")
            assert runtime.process_outbox() and wire.probes == 2
            assert not runtime.client.sent and not await runtime.process_delivery_report()
            assert runtime.store.receipt("leased")["delivery_reporting"]["version"] == -1
    asyncio.run(run())


def test_cancelled_probe_does_not_replace_the_previous_error(tmp_path):
    async def run():
        async with companion(tmp_path, Wire(403, asyncio.CancelledError())) as runtime:
            await runtime.discover_support()
            with pytest.raises(asyncio.CancelledError):
                await runtime.discover_support()
            assert runtime.store.status()["delivery_support"]["last_error"] == "HTTP 403"
    asyncio.run(run())


def test_legacy_place_check_owns_the_only_probe_and_preserves_the_hold(tmp_path):
    async def run():
        wire = Wire(403, 503, CAPABLE)
        async with companion(tmp_path, wire) as runtime:
            await runtime.discover_support()
            enqueue(runtime.store, mode=-1)
            assert runtime.process_outbox() and wire.probes == 2 and not runtime.client.sent
            assert runtime.store.receipt("first")["last_error"] == PLACE_POLICY_UNREAD
            assert runtime.store.status()["delivery_support"]["last_error"] == "HTTP 503"
            release_hold(runtime.store)
            assert runtime.process_outbox() and wire.probes == 3
            assert runtime.store.status()["delivery_support"] == SUPPORTED
            assert await runtime.process_delivery_report()
    asyncio.run(run())


def test_submit_updates_status_and_tool_sends_but_preserves_the_echoed_reply_mode(tmp_path, send):
    async def run():
        wire = Wire(403, 503, CAPABLE)
        async with companion(tmp_path, wire) as runtime:
            await runtime.discover_support()
            runtime.store.ingest({"uid": 4, "message_id": "<incoming>", "sender": "reader@example.org"})
            item = runtime.store.claim_inbox()
            runtime.remember_reply_targets(item)
            await runtime.host.submit(item)
            assert runtime.store.status()["delivery_support"]["last_error"] == "HTTP 503"
            await runtime.host.submit(item)
            assert runtime.store.status()["delivery_support"] == SUPPORTED
            assert wire.turns[-1]["delivery_reporting_version"] == 1
            runtime._reply(item, ("Reply",), "final", mode=0)
            assert runtime.process_outbox() and not await runtime.process_delivery_report()
            send("tool")
            assert runtime.process_outbox() and await runtime.process_delivery_report()
            assert wire.probes == 3 and len(runtime.client.sent) == 2
    asyncio.run(run())


def test_late_startup_error_cannot_undo_a_successful_sync_binding_probe(tmp_path):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(request):
            started.set()
            await release.wait()
            raise httpx.ReadTimeout("private URL")

        async with companion(tmp_path, Wire(403, CAPABLE), async_wire=slow) as runtime:
            pending = asyncio.create_task(runtime.discover_support())
            await started.wait()
            with pytest.raises(httpx.HTTPStatusError):
                runtime.host.capture_binding(ACCOUNT, "reader@example.org")
            status = runtime.store.status()["delivery_support"]
            assert runtime.host.capture_binding(ACCOUNT, "reader@example.org")["allowed"]
            release.set()
            await pending
            assert runtime.store.status()["delivery_support"] == SUPPORTED
            assert status["last_error"] == "HTTP 403"
            assert runtime.host.delivery_reporting_version == 1 and runtime.host.continuation_version == 2
    asyncio.run(run())


def test_draft_reports_the_original_envelope_and_provider_receipt_after_recovery(mail, tool_wire):
    async def run():
        wire = Wire(503, CAPABLE)
        async with companion(mail.tmp_path, wire, mailbox=mail) as runtime:
            await runtime.discover_support()
            mail.service.api.get_skill_token = lambda: "fixture"
            mail.gmail.draft(draft_raw(), "dr1")
            first = mail.service.send(account_id="google:one", draft_id="dr1", request_id="from-draft")
            assert tool_wire.probes == 0
            assert mail.service.send(**first["retry_arguments"])["ok"]
            assert tool_wire.probes == wire.probes == 1
            recipients = ["reader@example.test", "colleague@example.test", "quiet@example.test"]
            root = "<draft-1@example.test>"
            assert tool_wire.places == [("bind", root, root, None)] + [
                ("bind", address, "", "exact_casefold") for address in recipients]
            assert mail.service.send(**first["retry_arguments"])["deduplicated"] and tool_wire.probes == 1
            assert runtime.process_outbox() and wire.probes == 2
            assert mail.gmail.posts("/drafts/send") == [{"id": "dr1"}]
            assert await runtime.process_delivery_report()
            message = wire.reports[0]["message"]
            assert message["recipients"] == recipients
            assert message["provider_receipt"] == mail.store.receipt("from-draft")["provider_receipt"]
    asyncio.run(run())
