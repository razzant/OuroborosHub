"""The line's media report seam, with legs kept in memory: what counts as played, and when silence ends a call.

A line reports from ``Leg.write_frame(pcm)`` whether it handed that frame to its transport (True) or not (False), and
from ``Leg.inbound_media_since()`` since when it expects media from the other side (None: none expected now; 0.0:
since the answer). The legs here are fakes: no socket, no provider."""
import asyncio
import json
import time

import pytest

from phone import manager as mgr, peer as peer_module
from phone.jitter import SILENCE_FRAME
from phone.peer import CallPeer, HostClient
from test_manager import FakeHost, FakeLeg, manager

FRAME = b"\x01\x00" * 160  # 20 ms at 8 kHz


class ReportingLeg(FakeLeg):
    """A line that reports each send, and when it expects incoming media."""

    def __init__(self, sends=(), since=None):
        super().__init__("out")
        self.state = "answered"
        self.sends = list(sends)
        self.written = []
        self.since = since

    def write_frame(self, pcm):
        self.written.append(pcm)
        return self.sends.pop(0) if self.sends else True

    def inbound_media_since(self):
        return self.since


def _peer(item_id="item-1", frames=6):
    peer = CallPeer(HostClient("http://127.0.0.1:9", "fake-token"), "c", label="Phone", rate=24000)
    _bind(peer, item_id)
    for _ in range(frames):
        peer._enqueue(FRAME, 160)
    return peer


def _bind(peer, item_id):
    peer._control(json.dumps({"type": "caption", "speaker": "ouroboros", "text": "", "final": False,
                              "item_id": item_id}))


def _send_next(peer):
    assert peer.take_line_frame() is not None
    peer.line_frame_sent(True)


def _played(peer):
    return [json.loads(m)["played_ms"] for m in peer._control_queue if json.loads(m).get("type") == "played"]


def _answered_call(m, leg, peer):
    call = mgr.ActiveCall(direction="out", mode="place", number="+15550001001", task_id="t", account_id="a")
    call.state, call.leg, call.peer = "answered", leg, peer
    call.answered_mono = time.monotonic()
    m.active = call
    return call


def test_played_is_the_items_sent_prefix_and_stops_at_its_first_unsent_frame(tmp_path):
    async def scenario():
        m = manager(tmp_path, FakeHost())
        peer = _peer(frames=6)
        leg = ReportingLeg(sends=[True, True, False, True, True, True])
        _answered_call(m, leg, peer)
        for _ in range(8):  # six frames of speech, then two ticks of idle silence
            await m._tick()
        return peer, leg

    peer, leg = asyncio.run(scenario())
    assert len(leg.written) == 8 and leg.written[6:] == [SILENCE_FRAME] * 2
    assert max(_played(peer)) == 40 and peer.stats["out_unsent"] == 1  # 2 frames sent before the gap, nothing after


def test_only_an_explicit_positive_report_counts_and_a_failed_write_counts_nothing(tmp_path):
    class FailingLeg(ReportingLeg):
        def write_frame(self, pcm):
            raise OSError("socket gone")

    async def scenario():
        m = manager(tmp_path, FakeHost())
        unconfirmed_peer = _peer(frames=3)
        _answered_call(m, ReportingLeg(sends=[None, 1, True]), unconfirmed_peer)
        for _ in range(3):
            await m._tick()
        failing_peer = _peer("item-2", frames=3)
        _answered_call(m, FailingLeg(), failing_peer)
        with pytest.raises(OSError):
            await m._tick()
        return unconfirmed_peer, failing_peer

    unconfirmed_peer, failing_peer = asyncio.run(scenario())
    assert _played(unconfirmed_peer) == [] and unconfirmed_peer.stats["out_unsent"] == 1
    assert _played(failing_peer) == [] and failing_peer.stats["out_unsent"] == 1


def test_taking_a_new_frame_ends_the_prefix_if_the_previous_one_was_never_confirmed():
    peer = _peer(frames=2)
    assert peer.take_line_frame() is not None
    _send_next(peer)  # the next tick: the first frame was never reported
    peer.line_frame_sent(True)  # nothing pending any more
    assert _played(peer) == []


def test_queue_eviction_stops_the_prefix_of_the_item_that_lost_a_frame(monkeypatch):
    monkeypatch.setattr(peer_module, "OUTPUT_LIMIT_FRAMES", 2)
    peer = _peer(frames=1)
    _send_next(peer)
    for _ in range(3):
        peer._enqueue(FRAME, 160)  # the second frame of the same item is evicted
    _send_next(peer)
    _send_next(peer)
    assert _played(peer) == [20] and peer.stats["out_dropped"] == 1
    _bind(peer, "item-2")
    peer._enqueue(FRAME, 160)
    _send_next(peer)
    assert [(m["item_id"], m["played_ms"]) for m in map(json.loads, peer._control_queue)
            if m.get("type") == "played"] == [("item-1", 20), ("item-2", 20)]


def test_every_played_report_keeps_its_milliseconds_and_confirms_zero_samples():
    peer = _peer(frames=5)
    for _ in range(3):
        _send_next(peer)
    peer._flush()  # an interruption: the cut answer's last report
    _bind(peer, "item-2")
    peer._enqueue(FRAME, 160)
    _send_next(peer)
    reports = [m for m in map(json.loads, peer._control_queue) if m.get("type") == "played"]
    assert {r["item_id"]: r["played_ms"] for r in reports} == {"item-1": 60, "item-2": 20}
    assert all(r["played_ms"] > 0 and r.get("played_samples") == 0 for r in reports), reports


@pytest.mark.parametrize("residual_only", [False, True])
def test_discarded_ringing_audio_cannot_be_counted_from_the_items_later_frames(residual_only):
    peer = _peer(frames=0 if residual_only else 1)
    if residual_only:
        peer._residual.extend(FRAME[:40])
    peer.discard_output()
    peer._enqueue(FRAME, 160)
    _send_next(peer)
    assert _played(peer) == []


def _watch_reasons(tmp_path, monkeypatch, leg, *, answered_ago, timeout, wait):
    monkeypatch.setattr(mgr, "MEDIA_TIMEOUT_SECONDS", timeout)

    async def scenario():
        m = manager(tmp_path, FakeHost(), max_call_seconds=1800)
        reasons = []

        def spawn(coro, call=None, label=""):
            reasons.append(label)
            coro.close()
        m._spawn = spawn
        call = _answered_call(m, leg, None)
        call.answered_mono = time.monotonic() - answered_ago
        if leg.since == "now":
            leg.since = time.monotonic()
        watch = asyncio.ensure_future(m._watch(call))
        await asyncio.sleep(wait)
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)
        return reasons
    return asyncio.run(scenario())


def test_no_media_expected_never_times_out(tmp_path, monkeypatch):
    assert _watch_reasons(tmp_path, monkeypatch, ReportingLeg(since=None), answered_ago=30, timeout=0.2,
                          wait=0.6) == []


def test_expected_since_the_answer_times_out_without_media(tmp_path, monkeypatch):
    assert _watch_reasons(tmp_path, monkeypatch, ReportingLeg(since=0.0), answered_ago=30, timeout=0.2,
                          wait=0.6) == ["media_timeout"]


def test_a_newly_expected_interval_restarts_the_count(tmp_path, monkeypatch):
    # Answered long ago, but incoming media became expected just now (the other side resumed sending).
    assert _watch_reasons(tmp_path, monkeypatch, ReportingLeg(since="now"), answered_ago=30, timeout=2.0,
                          wait=0.6) == []


def test_inbound_expected_not_the_legacy_hold_label_controls_timeout(tmp_path, monkeypatch):
    class HeldLeg(ReportingLeg):
        @property
        def on_hold(self):
            return True

    assert _watch_reasons(tmp_path, monkeypatch, HeldLeg(since=None), answered_ago=30, timeout=0.2, wait=0.6) == []
    assert _watch_reasons(tmp_path, monkeypatch, HeldLeg(since=0.0), answered_ago=30, timeout=0.2,
                          wait=0.6) == ["media_timeout"]
