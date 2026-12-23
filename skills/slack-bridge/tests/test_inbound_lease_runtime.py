"""Finite inbox lease budgets through the actual companion consumers.

BridgeRuntime's ordinary loops (four intake, four observation and two outbound
workers), the SQLite store, SlackClient and LoopbackPresenceHostAdapter are real.
Only Socket Mode and HTTP providers are synthetic; store time is a logical clock.
The intake claim ends at the durable Host reference; the observation claim that
polls it has its own budget. These schedules do not claim a total HTTP deadline
or protection from arbitrary suspension.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys

import httpx
import pytest

from lib import store as store_module
from lib.events import parse_socket_envelope
from lib.host_adapter import LoopbackPresenceHostAdapter
from lib.runtime import BridgeRuntime, _INBOUND_LEASE_SECONDS
from lib.slack_api import SlackClient
from lib.store import BridgeStore


class _Clock:
    now = 10000.0

    def time(self):
        return self.now


def _envelope(event_id="Ev1", *, file=False):
    event = {"type": "message", "channel_type": "im", "user": "U1", "channel": "D1",
             "ts": "1.1" if event_id == "Ev1" else "2.1", "text": "lease fixture"}
    if file:
        event["files"] = [{"id": "F1", "name": "fixture.txt", "mimetype": "text/plain",
                           "size": 11, "url_private": "https://files.slack.com/fixture"}]
    return {"type": "events_api", "envelope_id": "env-" + event_id,
            "payload": {"event_id": event_id, "team_id": "T1", "event": event}}


async def _until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(wait(), 5)


class _Consumer:
    hold_submit = False  # the Host has the first event and has not answered yet

    def __init__(self, root, monkeypatch, *, clock_step=False, reporting=1):
        self.clock = _Clock()
        monkeypatch.setattr(store_module, "time", self.clock)
        self.store = BridgeStore(root)
        self.clock_step, self.reporting = clock_step, reporting
        self.claims, self.retries, self.submits, self.posts = [], [], [], []
        self.queue_reports, self.delivery_reports = [], []
        # Host requests and inbox claims in the order they happened.
        self.timeline: list[str] = []
        self.polls, self.file_requests = 0, 0
        self.poll_started, self.takeover = asyncio.Event(), asyncio.Event()
        self.release_first, self.release_second = asyncio.Event(), asyncio.Event()
        self.stale_checkpoint = asyncio.Event()
        self.socket_closed = self.socket_cancelled = False
        self.socket_finish = asyncio.Event()
        claim = self.store.claim_inbox
        retry = self.store.retry_inbox
        checkpoint = self.store.set_transport_queue_report

        def observed_claim(*, lease_seconds, submitted=None):
            item = claim(lease_seconds=lease_seconds, submitted=submitted)
            if item is not None:
                role = {None: "any", False: "intake", True: "observe"}[submitted]
                self.claims.append({"event_id": item.event_id, "token": item.lease_token,
                                    "at": self.clock.now, "lease_seconds": lease_seconds, "role": role,
                                    "task": asyncio.current_task().get_name(),
                                    "outbox_rows": len(self.outbox())})
                self.timeline.append(f"claim:{role}:{item.event_id}")
            return item

        def observed_retry(row_id, token, *args, **kwargs):
            self.retries.append(token)
            return retry(row_id, token, *args, **kwargs)

        def observed_checkpoint(row_id, token, snapshot):
            try:
                return checkpoint(row_id, token, snapshot)
            finally:
                observers = [claim for claim in self.claims if claim["role"] == "observe"]
                if (self.clock_step and snapshot is None and len(observers) >= 2
                        and token == observers[0]["token"]):
                    self.stale_checkpoint.set()

        monkeypatch.setattr(self.store, "claim_inbox", observed_claim)
        monkeypatch.setattr(self.store, "retry_inbox", observed_retry)
        monkeypatch.setattr(self.store, "set_transport_queue_report", observed_checkpoint)
        self.host_http = httpx.AsyncClient(transport=httpx.MockTransport(self.host), trust_env=False)
        self.slack_http = httpx.AsyncClient(transport=httpx.MockTransport(self.slack), trust_env=False)
        adapter = LoopbackPresenceHostAdapter(binding_id="b" * 32, host_service_url="http://127.0.0.1:1",
                                              skill_token="synthetic", http_client=self.host_http)
        slack = SlackClient("xoxb-synthetic", "xapp-synthetic", http_client=self.slack_http)
        self.runtime = BridgeRuntime(store=self.store, slack=slack, host=adapter, bot_user_id="BOT")
        self.runtime.socket = self
        self.task = None

    def ingest(self, event_id="Ev1", *, file=False):
        envelope = _envelope(event_id, file=file)
        self.store.ingest_envelope(envelope, parse_socket_envelope(envelope))

    def row(self, event_id="Ev1"):
        with self.store._connect() as db:
            return dict(db.execute("SELECT * FROM inbox WHERE event_id=?", (event_id,)).fetchone())

    def outbox(self):
        with self.store._connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM outbox ORDER BY id")]

    async def run(self):
        try:
            await self.socket_finish.wait()
        except asyncio.CancelledError:
            self.socket_cancelled = True
            raise

    async def close(self):
        self.socket_closed = True

    def start(self):
        self.task = asyncio.create_task(self.runtime.run())

    async def finish(self):
        self.release_first.set()
        self.release_second.set()
        self.runtime._stop.set()
        self.socket_finish.set()
        try:
            if self.task is not None:
                # Cleanup also collects the original runtime error on a red run.
                await asyncio.wait_for(asyncio.gather(self.task, return_exceptions=True), 5)
        finally:
            await self.host_http.aclose()
            await self.slack_http.aclose()

    async def host(self, request):
        path = request.url.path
        if path == "/identity":
            return httpx.Response(200, json={"ok": True, "presence_delivery_version": self.reporting,
                                           "presence_continuation_version": 1})
        if path == "/presence/delivery":
            self.delivery_reports.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "recorded": True})
        if path == "/presence/turn":
            body = json.loads(request.content)
            self.submits.append(body)
            self.timeline.append(f"turn:{body['event']['source_event_id']}")
            if self.hold_submit:
                await asyncio.Event().wait()
            if body["event"]["source_event_id"] == "Ev2":
                return httpx.Response(200, json={"ok": True, "status": "completed", "outcome": "silent",
                                               "turn_ref": "other", "text": "", "work_ref": ""})
            if not self.clock_step:
                self.clock.now += 1790
            return httpx.Response(200, json={"ok": True, "status": "continuing", "outcome": "message",
                                           "text": "Early output", "turn_ref": "author", "work_ref": "",
                                           "continuation_version": 1, "continuation_ref": "author",
                                           "output_ref": "released-output", "delivery_reporting_version": self.reporting})
        assert path == "/presence/work/author"
        if request.method == "POST":
            self.queue_reports.append(json.loads(request.content))
            self.timeline.append("report:author")
            if not self.clock_step:
                self.clock.now += 9
            return httpx.Response(200, json={"ok": True, "status": "recorded"})
        self.polls += 1
        self.timeline.append("poll:author")
        if self.polls == 1:
            self.clock.now += 2101 if self.clock_step else 5
            self.poll_started.set()
            await self.release_first.wait()
        else:
            self.takeover.set()
            await self.release_second.wait()
        return httpx.Response(202, json={"ok": True, "status": "pending", "work_ref": "author",
                                       "continuation_version": 1, "continuation_ref": "author",
                                       "delivery_reporting_version": self.reporting,
                                       "outputs": [{"outcome": "message", "output_ref": "released-output",
                                                    "text": "Early output"}]})

    async def slack(self, request):
        if request.url.host == "files.slack.com":
            self.file_requests += 1
            clock = self.clock

            class FiniteBytes(httpx.AsyncByteStream):
                async def __aiter__(self):
                    for _ in range(11):
                        clock.now += 27
                        yield b"x"
                        await asyncio.sleep(0)

            return httpx.Response(200, stream=FiniteBytes())
        if request.url.path.endswith("conversations.replies"):
            return httpx.Response(200, json={"ok": True, "messages": [
                {"ts": request.url.params["ts"], "text": "Fixture root"}]})
        if request.url.path.endswith("users.info"):
            return httpx.Response(200, json={"ok": True, "user": {"id": "U1"}})
        if request.url.path.endswith("conversations.info"):
            return httpx.Response(200, json={"ok": True, "channel": {"id": "D1"}})
        assert request.url.path.endswith("chat.postMessage")
        self.posts.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "channel": "D1", "ts": "3.1"})


@pytest.mark.parametrize("reporting", [0, 1])
def test_input_claim_ends_at_durable_reference_and_observer_owns_finite_poll(tmp_path, monkeypatch, reporting):
    async def run():
        bridge = _Consumer(tmp_path, monkeypatch, reporting=reporting)
        bridge.ingest(file=True)
        bridge.start()
        try:
            await asyncio.wait_for(bridge.poll_started.wait(), 5)
            # All real idle peers get a normal 250ms worker-loop claim opportunity.
            await asyncio.sleep(0.35)
            intake, observer = bridge.claims
            # Staging and submission fit the input claim's budget. It stores the
            # reference, queues the envelope's speech and releases the row; it
            # never reports the queue or polls. A separate observer polls.
            assert (intake["role"], observer["role"]) == ("intake", "observe"), bridge.claims
            assert intake["task"].startswith("slack-inbound-") and observer["task"].startswith("slack-observe-")
            assert bridge.timeline == ["claim:intake:Ev1", "turn:Ev1", "claim:observe:Ev1",
                                       "report:author", "poll:author"]
            assert observer["outbox_rows"] == 1 and observer["at"] - intake["at"] == 297 + 1790
            assert bridge.clock.now - 10000 == 297 + 1790 + 9 + 5 == 2101
            assert _INBOUND_LEASE_SECONDS == 2100
            assert bridge.row()["lease_until"] == observer["at"] + 2100 == 10000 + 297 + 1790 + 2100
            assert bridge.row()["lease_token"] == observer["token"] != intake["token"]
            assert not bridge.task.done() and not bridge.socket_closed
            await _until(lambda: len(bridge.posts) == 1)
            assert bridge.posts[0]["markdown_text"] == "Early output"
            durable = bridge.row()
            assert durable["host_reference"].startswith("continuing:")
            assert json.loads(durable["staged_files_json"])
            bridge.release_first.set()
            await _until(lambda: bridge.row()["state"] == "pending")
            final = bridge.row()
            assert final["lease_token"] == "" and final["lease_until"] == 0
            assert final["host_reference"] == durable["host_reference"]
            assert final["staged_files_json"] == durable["staged_files_json"]
            assert final["attempts"] == 2 and bridge.polls == 1
            assert bridge.file_requests == len(bridge.submits) == len(bridge.queue_reports) == 1
            assert len(bridge.outbox()) == 1
            assert bridge.outbox()[0]["output_ref"] == "released-output"
            assert bridge.outbox()[0]["state"] == "delivered"
            if reporting:
                await _until(lambda: bool(bridge.delivery_reports))
                assert bridge.delivery_reports[0]["message"]["output_ref"] == "released-output"
            else:
                assert bridge.delivery_reports == []
        finally:
            await bridge.finish()

    asyncio.run(run())


def test_observer_takeover_preserves_new_owner_and_companion_workers(tmp_path, monkeypatch):
    async def run():
        bridge = _Consumer(tmp_path, monkeypatch, clock_step=True)
        bridge.ingest()
        bridge.start()
        try:
            await asyncio.wait_for(bridge.takeover.wait(), 5)
            intake, old, new = bridge.claims
            assert intake["role"] == "intake" and old["role"] == new["role"] == "observe"
            assert new["at"] - old["at"] == 2101
            assert new["token"] != old["token"] and new["task"] != old["task"]
            assert new["task"].startswith("slack-observe-")
            owned = bridge.row()
            assert owned["lease_token"] == new["token"] and owned["attempts"] == 3
            bridge.release_first.set()
            await asyncio.wait_for(bridge.stale_checkpoint.wait(), 5)
            await asyncio.sleep(0)
            assert old["token"] not in bridge.retries
            assert not bridge.task.done() and not bridge.socket_closed and not bridge.runtime._stop.is_set()
            # A real companion input loop must process a new conversation turn
            # while the new owner is still blocked inside its one finite GET.
            bridge.ingest("Ev2")
            await _until(lambda: bridge.row("Ev2")["state"] == "delivered")
            assert bridge.row() == owned
            assert not bridge.task.done() and not bridge.socket_closed
            assert [item["event"]["source_event_id"] for item in bridge.submits] == ["Ev1", "Ev2"]
            assert [claim["role"] for claim in bridge.claims if claim["event_id"] == "Ev2"] == ["intake"]
            assert bridge.polls == 2
            bridge.release_second.set()
            await _until(lambda: bridge.row()["state"] == "pending")
            # The input claim's release of Ev1 and the new owner's pending retry.
            assert bridge.retries == [intake["token"], new["token"]]
            await _until(lambda: len(bridge.posts) == 1)
            assert len(bridge.outbox()) == 1
        finally:
            await bridge.finish()

    asyncio.run(run())


@pytest.mark.parametrize("held", ["submit", "poll"])
def test_next_companion_continues_at_once_what_a_dead_one_held(tmp_path, monkeypatch, held):
    async def run():
        stopped = _Consumer(tmp_path, monkeypatch)
        stopped.hold_submit = held == "submit"
        stopped.ingest()
        stopped.start()
        try:
            await _until(lambda: stopped.submits if held == "submit" else stopped.poll_started.is_set())
            stopped.task.cancel()  # Ouroboros stops the companion in the middle of its request
            await asyncio.gather(stopped.task, return_exceptions=True)
        finally:
            await stopped.finish()
        left = stopped.row()
        assert left["state"] == "leased" and left["lease_until"] > stopped.clock.now + 2000

        successor = _Consumer(tmp_path, monkeypatch)
        successor.clock.now = started = stopped.clock.now
        successor.ingest("Ev2")  # a later message of the same conversation
        successor.start()
        try:
            await asyncio.wait_for(successor.poll_started.wait(), 5)
            await _until(lambda: successor.row("Ev2")["state"] == "delivered")
            first = next(claim for claim in successor.claims if claim["event_id"] == "Ev1")
            assert first["at"] == started  # without waiting for the claim to expire
            if held == "submit":  # the same event, submitted again ahead of the message behind it
                assert [event["event"]["source_event_id"] for event in successor.submits] == ["Ev1", "Ev2"]
                assert successor.submits[0] == stopped.submits[0]
            else:  # the Host already has it: only its answer is read, by its stored reference
                assert first["role"] == "observe" and successor.row()["host_reference"] == left["host_reference"]
                assert [event["event"]["source_event_id"] for event in successor.submits] == ["Ev2"]
        finally:
            await successor.finish()

    asyncio.run(run())


@pytest.mark.parametrize("runs", [False, True], ids=["dead", "still-running"])
def test_start_takes_over_from_a_dead_process_and_never_from_a_running_one(tmp_path, monkeypatch, runs):
    async def run():
        bridge = _Consumer(tmp_path, monkeypatch)
        bridge.ingest("Ev2")  # behind the held event, in its conversation
        held = bridge.row()
        bridge.start()
        try:
            if runs:
                await asyncio.sleep(0.6)  # every idle worker looks for work each 250 ms
                assert bridge.submits == [] and bridge.row() == held and bridge.row("Ev2")["state"] == "pending"
            else:
                await _until(lambda: bridge.row("Ev2")["state"] == "delivered")
                assert [event["event"]["source_event_id"] for event in bridge.submits] == ["Ev1", "Ev2"]
        finally:
            await bridge.finish()

    envelope = _envelope()
    BridgeStore(tmp_path).ingest_envelope(envelope, parse_socket_envelope(envelope))
    # Another process takes the event, then waits for its input: this block's end closes it.
    script = ("import sys; sys.path.insert(0, sys.argv[1]); from lib.store import BridgeStore; "
              "print(BridgeStore(sys.argv[2]).claim_inbox(lease_seconds=2100).event_id, flush=True); sys.stdin.read()")
    with subprocess.Popen([sys.executable, "-c", script, str(Path(__file__).resolve().parents[1]), str(tmp_path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as holder:
        assert holder.stdout.readline().strip() == b"Ev1"
        if not runs:
            holder.communicate(timeout=10)
        asyncio.run(run())
        assert (holder.poll() is None) is runs
