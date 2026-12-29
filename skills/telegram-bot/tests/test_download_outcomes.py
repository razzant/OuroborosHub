"""No download failure holds a chat: typed Telegram answers decide, a bounded retry ends the rest (0.12.0).

Synthetic updates only. The real TelegramClient classifies Telegram's scripted JSON answers (fake_bot_api); file
bytes also come through the real urllib reader from a local server.
"""
import asyncio
import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from telegram_bot.api import (TelegramApiError, TelegramClient, TelegramFileTooLarge, TelegramRequestNotSent,
                              UrllibTelegramTransport)
from telegram_bot.custody import OWNER_BOT_CHANGED, CustodyStore
from telegram_bot.events import parse_telegram_update
from telegram_bot.host import PresenceHostError, PresenceHostHTTPError
from telegram_bot.owner_feed import RELAY_API_SERVER, SOURCE_OWNER_BOT, RelayTelegramTransport
from telegram_bot.runtime import TelegramTransportRuntime
from telegram_bot.senders import PolicyUnreadable, SenderNotAllowed, normalize_policy

from fake_bot_api import Clock, FakeBotApi, use_clock
from test_runtime import AcceptingSubmitter, Logger

CHAT = -1001234567890
GENERIC_400 = "Bad Request: wrong file_id or the file is temporarily unavailable"


class SizingSubmitter(AcceptingSubmitter):
    """Records the staged files' sizes and digests at submission, before the runtime removes them."""

    def __init__(self):
        super().__init__()
        self.sizes = []
        self.digests = []

    async def submit(self, event, staged_files, **_binding):
        self.sizes.append([path.stat().st_size for path in staged_files])
        self.digests.append([hashlib.sha256(path.read_bytes()).hexdigest() for path in staged_files])
        return await super().submit(event, staged_files)


def _update(update_id, **message):
    return {"update_id": update_id, "message": {
        "message_id": 100 + update_id, "date": 1_700_000_000 + update_id,
        "from": {"id": 3, "is_bot": False, "first_name": "Ann"},
        "chat": {"id": CHAT, "type": "supergroup", "title": "Test group"}, **message}}


def _document(file_id, size, name="archive.zip"):
    return {"file_id": file_id, "file_unique_id": f"u-{file_id}", "file_name": name, "mime_type": "application/zip",
            "file_size": size}


def _setup(tmp_path, monkeypatch, submitter=None, api=None):
    clock = Clock()
    use_clock(monkeypatch, clock)
    api = api or FakeBotApi()
    submitter = submitter or SizingSubmitter()
    runtime = TelegramTransportRuntime(state_dir=tmp_path, token_provider=lambda: "token", logger=Logger(),
                                       submitter=submitter, client_factory=api.client)
    return clock, api, runtime, submitter


def _commit(runtime, update_id, **message):
    event = parse_telegram_update(_update(update_id, **message), bot_account_id="9", places=True,
                                  bot_username="presence_bot")
    assert event is not None
    runtime.store.commit_update(update_id, event)
    return event


def _next_due(tmp_path, now=0.0):
    """The next time a waiting row becomes due; a later message already due may still wait behind its chat's first."""
    with sqlite3.connect(tmp_path / "custody.sqlite3") as conn:
        return conn.execute("SELECT MIN(available_at) FROM inbox WHERE state='pending' AND available_at>?",
                            (now,)).fetchone()[0]


def _due(tmp_path, update_id):
    with sqlite3.connect(tmp_path / "custody.sqlite3") as conn:
        return conn.execute("SELECT available_at FROM inbox WHERE update_id=?", (update_id,)).fetchone()[0]


def _own_failures(tmp_path):
    with sqlite3.connect(tmp_path / "custody.sqlite3") as conn:
        return [row[0] for row in conn.execute("SELECT own_failures FROM download_failures")]


def _step(runtime, clock, tmp_path):
    """One inbox attempt; when nothing is due yet, the clock moves to the next due row."""
    if not asyncio.run(runtime.process_one_inbox()):
        due = _next_due(tmp_path, clock.now)
        assert due is not None, "nothing left to wait for in the inbox"
        clock.now = due


def test_generic_getfile_400_stays_transient_then_fails_after_the_bound_and_the_chat_moves_on(tmp_path, monkeypatch):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    api.refuse("zip", GENERIC_400)
    _commit(runtime, 7, document=_document("zip", 4_000_000))
    _commit(runtime, 8, text="later words of the same chat")
    start = clock.now
    while not submitter.calls:
        _step(runtime, clock, tmp_path)
        tried = len(api.methods("getFile"))
        if clock.now - start < 1800 or tried < 6:
            assert submitter.calls == [], (clock.now - start, tried)  # still transient: the event waits first
        assert clock.now - start < 3600
    event, staged = submitter.calls[0]
    record = event["message"]["attachments"][0]
    assert staged == () and record["status"] == "failed" and record["file_id"] == "zip"
    assert record["note"].startswith("not received after ") and GENERIC_400 in record["note"]
    assert clock.now - start >= 1800 and len(api.methods("getFile")) >= 6
    _step(runtime, clock, tmp_path)
    assert [sent["text"] for sent, _ in submitter.calls] == ["", "later words of the same chat"]


def test_file_is_too_big_is_terminal_at_once_and_the_next_message_flows(tmp_path, monkeypatch):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    api.refuse("big", "Bad Request: file is too big")
    _commit(runtime, 7, document=_document("big", 0))  # Telegram did not size it in the update
    _commit(runtime, 8, text="next")
    assert asyncio.run(runtime.process_one_inbox()) and asyncio.run(runtime.process_one_inbox())
    record = submitter.calls[0][0]["message"]["attachments"][0]
    assert (record["status"], record["file_id"]) == ("too_large", "big")
    assert record["note"] == ('Telegram answered "Bad Request: file is too big"; '
                              "the cloud Bot API gives bots files only up to 20 MB")
    assert len(api.methods("getFile")) == 1 and submitter.calls[1][0]["text"] == "next"


def test_an_unreadable_file_id_is_terminal_at_once_and_keeps_its_reference(tmp_path, monkeypatch):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    api.refuse("garbled", "Bad Request: invalid file_id")
    _commit(runtime, 7, document=_document("garbled", 900))
    _commit(runtime, 8, text="next")
    assert asyncio.run(runtime.process_one_inbox()) and asyncio.run(runtime.process_one_inbox())
    record = submitter.calls[0][0]["message"]["attachments"][0]
    assert record == {**_document("garbled", 900), "kind": "document", "file_unique_id": "u-garbled",
                      "status": "failed", "note": 'Telegram answered "Bad Request: invalid file_id"'}
    assert submitter.calls[1][0]["text"] == "next"


def test_no_answer_while_telegram_is_unreachable_never_counts_against_the_file(tmp_path, monkeypatch):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    api.files["zip"] = b"PK" + bytes(100)
    _commit(runtime, 7, document=_document("zip", 102))
    _commit(runtime, 8, text="next")
    asyncio.run(runtime._ready_client())  # getMe answered before the Mac slept
    api.answers["getFile"] = [ConnectionError("network is down")] * 200
    start = clock.now
    while clock.now - start < 4 * 3600:  # hours of sleep and late Wi-Fi: no poll has answered since
        _step(runtime, clock, tmp_path)
    assert submitter.calls == [] and _own_failures(tmp_path) == [0] and len(api.methods("getFile")) > 50
    api.answers["getFile"] = []  # the network is back
    runtime._provider_ok_at = clock.now
    _step(runtime, clock, tmp_path)
    _step(runtime, clock, tmp_path)
    assert submitter.calls[0][0]["message"]["attachments"][0]["status"] == "staged"
    assert submitter.sizes[0] == [102] and _own_failures(tmp_path) == []  # settled: its failure row is gone


@pytest.mark.parametrize("failure,said", [
    (TimeoutError("read timed out"), "TimeoutError"),
    (TelegramRequestNotSent("request", "URLError (ConnectionResetError)"), "URLError (ConnectionResetError)"),
])
def test_no_answer_while_polls_succeed_counts_and_ends_failed_after_the_bound(tmp_path, monkeypatch, failure, said):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    _commit(runtime, 7, document=_document("slow", 19_000_000))
    _commit(runtime, 8, text="next")
    asyncio.run(runtime._ready_client())
    api.answers["getFile"] = [failure] * 100  # a ~20 MB file on a link that keeps stalling
    start = clock.now
    while not submitter.calls:
        runtime._provider_ok_at = clock.now  # getUpdates keeps answering meanwhile
        _step(runtime, clock, tmp_path)
        assert clock.now - start < 3600
    record = submitter.calls[0][0]["message"]["attachments"][0]
    assert record["status"] == "failed" and f"no answer ({said})" in record["note"]
    assert clock.now - start >= 1800
    _step(runtime, clock, tmp_path)
    assert submitter.calls[1][0]["text"] == "next"


def test_a_flood_wait_is_honoured_and_counts_nothing(tmp_path, monkeypatch):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    api.files["zip"] = b"PK" + bytes(10)
    api.refuse("zip", "Too Many Requests: retry after 40", 429, times=1, retry_after=40)
    _commit(runtime, 7, document=_document("zip", 12))
    before = clock.now
    assert asyncio.run(runtime.process_one_inbox())
    assert submitter.calls == [] and _own_failures(tmp_path) == [0]
    assert _next_due(tmp_path) >= before + 40
    _step(runtime, clock, tmp_path)
    _step(runtime, clock, tmp_path)
    assert submitter.calls[0][0]["message"]["attachments"][0]["status"] == "staged"


def test_a_flood_wait_met_ahead_of_the_turn_holds_for_the_turns_own_request(tmp_path, monkeypatch):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    submitter.presence_stop_after = 1
    api.files["zip"] = b"PK" + bytes(10)
    api.refuse("zip", "Too Many Requests: retry after 40", 429, times=1, retry_after=40)
    _commit(runtime, 7, document=_document("zip", 12))
    before, runtime._line_opens_at = clock.now, clock.now + 60  # no room for a turn: it is sent ahead
    assert asyncio.run(runtime.process_one_inbox()) and runtime._ahead_again
    runtime._line_opens_at = None
    assert _due(tmp_path, 7) >= before + 40 and not asyncio.run(runtime.process_one_inbox())
    assert submitter.calls == [] and len(api.methods("getFile")) == 1


def test_a_short_outage_retries_then_stages_the_file(tmp_path, monkeypatch):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    api.files["zip"] = b"PK" + bytes(20)
    api.refuse("zip", "Internal Server Error", 500, times=2)
    _commit(runtime, 7, document=_document("zip", 22), caption="the archive")
    while not submitter.calls:
        _step(runtime, clock, tmp_path)
    event, _ = submitter.calls[0]
    assert event["text"] == "the archive" and event["message"]["attachments"][0]["status"] == "staged"
    assert submitter.sizes == [[22]] and len(api.methods("getFile")) == 3


def test_a_settled_record_is_stored_so_a_host_retry_submits_the_same_event(tmp_path, monkeypatch):
    class FlakyHost(SizingSubmitter):
        async def submit(self, event, staged_files):
            if not self.calls and not getattr(self, "failed_once", False):
                self.failed_once = True
                raise PresenceHostError("presence Host request failed: ConnectionRefusedError")
            return await super().submit(event, staged_files)

    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch, FlakyHost())
    api.refuse("garbled", "Bad Request: invalid file_id")
    _commit(runtime, 7, document=_document("garbled", 900))
    while not submitter.calls:
        _step(runtime, clock, tmp_path)
    assert len(api.methods("getFile")) == 1  # the retry did not ask Telegram again
    assert submitter.calls[0][0]["message"]["attachments"][0]["status"] == "failed"


def test_an_album_with_an_oversized_archive_reports_it_stages_the_small_one_and_the_chat_flows(tmp_path, monkeypatch):
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    album = "13981234567890123"
    api.files["zip-small"] = bytes(4_000_000)
    _commit(runtime, 7, media_group_id=album, document=_document("zip-big", 600_000_000, "archive-full.zip"))
    _commit(runtime, 8, media_group_id=album, caption="исходники", document=_document("zip-small", 4_000_000,
                                                                                          "archive-part.zip"))
    _commit(runtime, 9, text="@presence_bot видишь архивы?", entities=[{"type": "mention", "offset": 0, "length": 13}])
    for _ in range(3):
        assert asyncio.run(runtime.process_one_inbox())
    (large, large_files), (small, small_files), (later, later_files) = submitter.calls
    record = large["message"]["attachments"][0]
    assert large["text"] == "" and large_files == ()
    assert (record["status"], record["file_id"], record["file_size"]) == ("too_large", "zip-big", 600_000_000)
    assert record["note"] == "600 MB; the cloud Bot API gives bots files only up to 20 MB"
    assert small["text"] == "исходники" and small["message"]["attachments"][0]["status"] == "staged"
    assert submitter.sizes[1] == [4_000_000]
    assert [event["message"]["media_group_id"] for event in (large, small)] == [album, album]
    assert [event["message"]["media_group_position"] for event in (large, small)] == [1, 2]
    assert later["text"] == "@presence_bot видишь архивы?" and "mention" in later["facts"]
    assert [fields["file_id"] for fields in api.methods("getFile")] == ["zip-small"]  # never the oversized one
    assert runtime.store.status_snapshot()["inbox_submitted"] == 3


def _paid_photo(file_id, size):
    return {"type": "photo", "photo": [{"file_id": file_id, "file_unique_id": f"u-{file_id}", "width": 90,
                                        "height": 90, "file_size": size}]}


def test_a_flood_wait_mid_message_stops_its_downloads_keeps_the_wait_and_what_was_decided(tmp_path, monkeypatch):
    """Paid media of five files: one fetched, one too big, a 500, then Telegram's 429 asking for 600 s. The fifth file
    is not asked for until the wait has passed, the event waits all 600 s rather than the 500's 2 s backoff, and the
    fetched bytes and the settled record are kept, so no file is fetched or asked about twice."""
    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    for file_id, size in (("got", 30), ("flaky", 40), ("flood", 50), ("fifth", 60)):
        api.files[file_id] = bytes([len(file_id)]) * size
    api.refuse("big", "Bad Request: file is too big")
    api.refuse("flaky", "Internal Server Error", 500, times=1)
    api.refuse("flood", "Too Many Requests: retry after 600", 429, times=1, retry_after=600)
    paid = {"star_count": 5, "paid_media": [_paid_photo("got", 30), _paid_photo("big", 0), _paid_photo("flaky", 40),
                                            _paid_photo("flood", 50), _paid_photo("fifth", 60)]}
    _commit(runtime, 7, paid_media=paid, caption="for subscribers")
    _commit(runtime, 8, text="later words of the same chat")
    start = clock.now
    assert asyncio.run(runtime.process_one_inbox())
    assert [fields["file_id"] for fields in api.methods("getFile")] == ["got", "big", "flaky", "flood"]
    assert submitter.calls == [] and _due(tmp_path, 7) >= start + 600  # Telegram's wait, not the 500's backoff
    with sqlite3.connect(tmp_path / "custody.sqlite3") as conn:
        kept = json.loads(conn.execute("SELECT payload_json FROM inbox WHERE update_id=7").fetchone()[0])
    assert [record.get("status") for record in kept["message"]["attachments"]] == [
        "staged", "too_large", None, None, None]
    assert sorted(_own_failures(tmp_path)) == [0, 1]  # the 500 counts; the flood wait counts nothing
    clock.now = start + 599
    assert not asyncio.run(runtime.process_one_inbox())  # still waiting, and the chat's later message behind it
    clock.now = start + 600
    assert asyncio.run(runtime.process_one_inbox())
    event, _ = submitter.calls[0]
    assert event["text"] == "for subscribers"
    assert [record["status"] for record in event["message"]["attachments"]] == [
        "staged", "too_large", "staged", "staged", "staged"]
    assert submitter.sizes == [[30, 40, 50, 60]]
    assert [fields["file_id"] for fields in api.methods("getFile")][4:] == ["flaky", "flood", "fifth"]
    assert [fields["file_id"] for fields in api.methods("download")] == ["got", "flaky", "flood", "fifth"]
    assert _own_failures(tmp_path) == []
    assert asyncio.run(runtime.process_one_inbox())
    assert submitter.calls[1][0]["text"] == "later words of the same chat"


@pytest.mark.parametrize("photos,metadata_sec,bytes_sec,host_sec,interruption", [
    (5, 0, 24, 1750, None),    # the files and Host each fit, but their sum exceeds the original 1860 s
    (50, 24, 24, 0, None),     # the two requests per photo already exceed it before Host is called
    (1, 1870, 0, 0, "metadata"),  # system sleep lets a replacement claim the row while getFile is pending
    (1, 0, 1870, 0, "bytes"),     # the same takeover, but after the byte request has started
    (1, 0, 0, 0, "replaced-during-metadata"),
    (1, 0, 0, 0, "replaced-during-bytes"),
    (1, 0, 0, 0, "replaced-download-error"),
    (1, 0, 0, 0, "sender"),      # the saved sender list changes before the byte response returns
], ids=["host-wait", "batch", "lost-claim", "lost-during-bytes", "replaced-during-metadata",
        "replaced-during-bytes", "replaced-download-error", "sender-removed-during-bytes"])
def test_rich_message_keeps_its_inbox_lease_through_downloads_and_host(
        tmp_path, monkeypatch, photos, metadata_sec, bytes_sec, host_sec, interruption):
    reclaims = []
    replacement_files = []

    def check_same_conversation_still_waits():
        if (taken := rival.claim_inbox()) is not None:
            reclaims.append((taken.event_id, taken.attempts, clock.now - started))
            raise AssertionError("a second worker claimed the conversation's head")

    def stage_replacement():
        if interruption.startswith("replaced-"):
            assert clock.now < started + 1860
            assert rival.release_own_leases()["inbox"] == 1
        taken = rival.claim_inbox(lease_sec=3600)
        assert taken is not None and taken.event_id == first.source_event_id and taken.attempts == 2
        path, = runtime._staged_paths(taken)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"rival")  # same size as the original reply; only the final lease check can distinguish it
        replacement_files.append(path)

    class SlowFiles(FakeBotApi):
        async def post_json(self, url, payload, timeout_sec):
            answer = await super().post_json(url, payload, timeout_sec)
            if url.endswith("/getFile"):
                clock.advance(metadata_sec)
                if interruption in ("metadata", "replaced-during-metadata"):
                    stage_replacement()
                else:
                    check_same_conversation_still_waits()
            return answer

        async def get_bytes(self, url, timeout_sec, max_bytes):
            answer = await super().get_bytes(url, timeout_sec, max_bytes)
            clock.advance(bytes_sec)
            if interruption in ("bytes", "replaced-during-bytes", "replaced-download-error"):
                stage_replacement()
                if interruption == "replaced-download-error":
                    raise TelegramApiError("download", "temporary failure", error_code=500)
            elif interruption == "sender":
                (tmp_path / "settings.json").write_text(json.dumps(normalize_policy("allowlist", ["4"])))
            else:
                check_same_conversation_still_waits()
            return answer

    class SlowHost(SizingSubmitter):
        async def submit(self, event, staged_files):
            other = _commit(runtime, 9, text="a different conversation",
                            chat={"id": CHAT - 1, "type": "supergroup"})
            independent = rival.claim_inbox(lease_sec=3600)
            assert independent is not None and independent.event_id == other.source_event_id
            clock.advance(host_sec)
            check_same_conversation_still_waits()
            return await super().submit(event, staged_files)

    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch, SlowHost(), SlowFiles())
    blocks = []
    for index in range(photos):
        file_id = f"photo-{index}"
        api.files[file_id] = b"photo"
        blocks.append({"type": "photo", "photo": _paid_photo(file_id, len(api.files[file_id]))["photo"]})
    first = _commit(runtime, 7, rich_message={"blocks": blocks})
    _commit(runtime, 8, text="later words of the same chat")
    rival = CustodyStore(runtime.store.path)
    started = clock.now
    try:
        assert asyncio.run(runtime.process_one_inbox())
        assert reclaims == []
        if interruption in ("metadata", "bytes") or (interruption or "").startswith("replaced-"):
            path, = replacement_files
            assert path.read_bytes() == b"rival"
            assert len(api.methods("download")) == (0 if "metadata" in interruption else 1)
            assert not submitter.calls
            assert _own_failures(tmp_path) == []
            with sqlite3.connect(runtime.store.path) as conn:
                assert conn.execute("SELECT state, attempts FROM inbox WHERE update_id=7").fetchone() == ("leased", 2)
            return
        if interruption == "sender":
            assert len(api.methods("download")) == 1 and not submitter.calls
            assert runtime.store.status_snapshot()["senders_filtered"] == 1
            assert not (tmp_path / "staging").exists()  # no write, even if a later policy check would clean up the file
            return
        assert submitter.sizes == [[5] * photos]  # exactly one complete handoff
        assert len(api.methods("getFile")) == len(api.methods("download")) == photos
        with sqlite3.connect(runtime.store.path) as conn:
            assert conn.execute("SELECT state, attempts FROM inbox WHERE update_id=7").fetchone() == ("submitted", 1)
        next_in_chat = rival.claim_inbox()
        assert next_in_chat is not None and next_in_chat.payload["text"] == "later words of the same chat"
    finally:
        rival.close()
        runtime.store.close()


@pytest.mark.parametrize("answer", ["pre-post", "submitted", "retained", "rejected", "busy", "retry", "cancelled",
                                   "sender-filtered", "policy-unreadable"])
def test_displaced_inbox_claim_cannot_settle_the_new_claim_after_submit(tmp_path, monkeypatch, answer):
    replacement_files = []

    class ReplacedHost(SizingSubmitter):
        submit_admits = True

        async def submit(self, event, staged_files, *, admit):
            if answer != "pre-post":
                result = await super().submit(admit(), staged_files)
            assert len(staged_files) == 1 and clock.now < started + 1860
            assert rival.release_own_leases()["inbox"] == 1
            taken = rival.claim_inbox(lease_sec=3600)
            assert (taken.event_id, taken.attempts) == (first.source_event_id, 2)
            staged_files[0].write_bytes(b"rival")
            replacement_files.extend(staged_files)
            if answer == "pre-post":
                return await super().submit(admit(), staged_files)
            if answer == "cancelled":
                raise asyncio.CancelledError
            if answer == "retry":
                raise PresenceHostError("lost reply")
            if answer == "sender-filtered":
                raise SenderNotAllowed("sender filtered")
            if answer == "policy-unreadable":
                raise PolicyUnreadable("policy unavailable")
            if answer == "busy":
                raise PresenceHostHTTPError(429, "busy", {"ok": False, "disposition": "retry",
                    "code": "presence_capacity_full", "field": "capacity", "retry_after": 60})
            if answer in ("retained", "rejected"):
                raise PresenceHostHTTPError(409, answer, {"ok": False, "disposition": answer, "turn_ref": "old"})
            return result

    clock, api, runtime, submitter = _setup(tmp_path, monkeypatch, ReplacedHost())
    api.files["photo"] = b"photo"
    first = _commit(runtime, 7, rich_message={"blocks": [_paid_photo("photo", 5)]})
    rival = CustodyStore(runtime.store.path)
    started = clock.now
    try:
        if answer == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(runtime.process_one_inbox())
        else:
            assert asyncio.run(runtime.process_one_inbox())
        assert len(submitter.calls) == (0 if answer == "pre-post" else 1)
        path, = replacement_files
        assert path.read_bytes() == b"rival"
        with sqlite3.connect(runtime.store.path) as conn:
            assert conn.execute("SELECT state, attempts, last_error FROM inbox").fetchone() == ("leased", 2, "")
            assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
            assert conn.execute("SELECT COUNT(*) FROM presence_work").fetchone() == (0,)
    finally:
        rival.close()
        runtime.store.close()


class RelayFiles(FakeBotApi):
    """Synthetic HTTP replies below the real bound relay, sharing the Bot API fixture's file bodies."""

    async def request_json(self, method, url, *, headers, payload, timeout_sec):
        assert method == "POST" and url.endswith("/telegram/feed/call")
        assert (payload["account_id"], payload["place_id"], payload["method"]) == ("9", "article", "getFile")
        return await self.post_json("/getFile", payload["params"], timeout_sec)

    async def relay_bytes(self, url, headers, timeout_sec, max_bytes):
        target = urlsplit(url)
        assert target.path == "/telegram/feed/file"
        query = parse_qs(target.query)
        assert (query["account_id"], query["place_id"]) == (["9"], ["article"])
        return await self.get_bytes(query["file_path"][0], timeout_sec, max_bytes)

    def runtime(self, tmp_path, submitter):
        runtime = TelegramTransportRuntime(state_dir=tmp_path, token_provider=lambda: "", logger=Logger(),
                                           submitter=submitter, source_mode=SOURCE_OWNER_BOT)
        relay = RelayTelegramTransport(account_id="9", host_base="http://host.invalid", token_provider=lambda: "test",
                                       allowed_files_root=tmp_path, host_transport=self, bytes_transport=self.relay_bytes)
        runtime._client = TelegramClient("relay", transport=relay, api_server=RELAY_API_SERVER)
        runtime._bot_id, runtime._feed_enabled = "9", True
        return runtime


def _queue_article(runtime):
    fields = {"rich_message": {"blocks": [_paid_photo("photo", 5)]}}
    if runtime.is_owner_bot:
        runtime._commit_feed_item({"feed_id": 7, "update": _update(7, **fields),
                                   "place": {"place_id": "article", "connected_revision": 1, "thread_id": ""}},
                                  account="9", username="", download_limit=20 * 1024 * 1024)
    else:
        _commit(runtime, 7, **fields)


@pytest.mark.parametrize("owner_relay", [False, True], ids=["standalone", "owner-relay"])
@pytest.mark.parametrize("step", ["getFile", "bytes", "host", "claim-lost", "cancelled", "fast"])
def test_one_inflight_request_keeps_the_inbox_claim(tmp_path, monkeypatch, owner_relay, step):
    clock = Clock()
    use_clock(monkeypatch, clock)
    renewals = []

    async def exchange(name):
        if step == name or (name == "bytes" and step in {"claim-lost", "cancelled"}):
            entered.set()
            await finish_reply.wait()

    class SlowFiles(RelayFiles):
        async def post_json(self, url, payload, timeout_sec):
            if url.endswith("/getFile"):
                await exchange("getFile")
            return await super().post_json(url, payload, timeout_sec)

        async def get_bytes(self, url, timeout_sec, max_bytes):
            await exchange("bytes")
            return await super().get_bytes(url, timeout_sec, max_bytes)

    class SlowHost(SizingSubmitter):
        async def submit(self, event, staged_files, **binding):
            await exchange("host")
            return await super().submit(event, staged_files, **binding)

    api, submitter = SlowFiles(), SlowHost()
    api.files["photo"] = b"photo"
    runtime = (api.runtime(tmp_path, submitter) if owner_relay else
               TelegramTransportRuntime(state_dir=tmp_path, token_provider=lambda: "test", logger=Logger(),
                                        submitter=submitter, client_factory=api.client))
    _queue_article(runtime)
    rival = CustodyStore(runtime.store.path, owner_bot=owner_relay)
    renew = runtime.store.renew_inbox

    def record_renewal(*args, **kwargs):
        renewed = renew(*args, **kwargs)
        renewals.append(renewed)
        return renewed

    monkeypatch.setattr(runtime.store, "renew_inbox", record_renewal)

    async def case():
        nonlocal entered, finish_reply
        entered, finish_reply = asyncio.Event(), asyncio.Event()
        monkeypatch.setattr(asyncio.get_running_loop(), "time", clock)
        worker = asyncio.create_task(runtime.process_one_inbox())
        if step != "fast":
            while not entered.is_set() and not worker.done():
                await asyncio.sleep(0)
            assert entered.is_set(), worker.result() if worker.done() else None
        if step == "cancelled":
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
            assert rival.claim_inbox().attempts == 2
            assert renewals == []
        elif step == "claim-lost":
            assert rival.release_own_leases()["inbox"] == 1
            replacement = rival.claim_inbox(lease_sec=3600)
            assert replacement.attempts == 2
            [path] = runtime._staged_paths(replacement)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"rival")
            clock.advance(1700)
            assert await worker  # renewal rejects the old attempt while its reply is still waiting
            assert renewals == [None] and path.read_bytes() == b"rival" and not submitter.calls
        else:
            if step != "fast":
                elapsed = 0
                for delta in (1700, 161, 1600, 150):
                    clock.advance(delta)
                    elapsed += delta
                    for _ in range(4):
                        await asyncio.sleep(0)  # give the virtual clock's deadline a turn without real sleeping
                    assert not worker.done()
                    assert rival.claim_inbox() is None, f"replacement allowed after {elapsed}s in the same {step}"
                assert len(renewals) == 2 and all(renewals)
                finish_reply.set()
            assert await worker
            assert submitter.sizes == [[5]] and len(api.methods("getFile")) == len(api.methods("download")) == 1
            with sqlite3.connect(runtime.store.path) as conn:
                assert conn.execute("SELECT state, attempts FROM inbox").fetchone() == ("submitted", 1)
            if step == "fast":
                assert renewals == []
        assert asyncio.all_tasks() == {asyncio.current_task()}

    entered = finish_reply = None
    try:
        asyncio.run(case())
    finally:
        rival.close()
        runtime.store.close()


def test_final_staging_guard_fences_claim_replaced_after_the_byte_request(tmp_path, monkeypatch):
    _, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    api.files["photo"] = b"photo"
    _queue_article(runtime)
    rival = CustodyStore(runtime.store.path)
    guard = runtime.store.guarded_inbox_write
    files = []

    @contextmanager
    def replace_before_lock(event_id, attempts):
        assert rival.release_own_leases()["inbox"] == 1
        taken = rival.claim_inbox()
        assert (taken.event_id, taken.attempts) == (event_id, attempts + 1)
        [path] = runtime._staged_paths(taken)
        assert not path.exists(), "the retired attempt already wrote the final staging path"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"rival")
        files.append(path)
        with guard(event_id, attempts) as conn:
            yield conn

    monkeypatch.setattr(runtime.store, "guarded_inbox_write", replace_before_lock)
    try:
        assert asyncio.run(runtime.process_one_inbox())
        [path] = files
        assert path.read_bytes() == b"rival" and list(path.parent.iterdir()) == [path]
        assert len(api.methods("download")) == 1 and not submitter.calls
    finally:
        rival.close()
        runtime.store.close()


@pytest.mark.parametrize("new_bot", [False, True], ids=["temporarily-off", "changed-bot"])
def test_owner_busy_staging_is_kept_until_the_bot_returns_or_is_replaced(tmp_path, monkeypatch, new_bot):
    class BusyOnce(SizingSubmitter):
        async def submit(self, event, staged_files, **binding):
            answer = await super().submit(event, staged_files, **binding)
            if len(self.calls) == 1:
                raise PresenceHostHTTPError(429, "busy", {"ok": False, "disposition": "retry",
                    "code": "presence_capacity_full", "field": "capacity", "retry_after": 60})
            return answer

    clock = Clock()
    use_clock(monkeypatch, clock)
    api, submitter = RelayFiles(), BusyOnce()
    api.files["photo"] = b"photo"
    runtime = api.runtime(tmp_path, submitter)
    _queue_article(runtime)
    try:
        assert asyncio.run(runtime.process_one_inbox())
        [path] = submitter.calls[0][1]
        unrelated = path.parent.parent / "another-event" / path.name
        unrelated.parent.mkdir()
        unrelated.write_bytes(b"unrelated")
        assert path.read_bytes() == b"photo"
        clock.advance(60)
        runtime._feed_enabled = False
        assert asyncio.run(runtime.process_one_inbox())  # disabled: same event and staged bytes wait
        assert path.read_bytes() == b"photo" and len(submitter.calls) == 1

        clock.advance(5)
        runtime._bot_id, runtime._feed_enabled = ("10" if new_bot else "9"), True
        assert asyncio.run(runtime.process_one_inbox())
        with sqlite3.connect(runtime.store.path) as conn:
            expected = ("failed", OWNER_BOT_CHANGED) if new_bot else ("submitted", "")
            assert conn.execute("SELECT state, last_error FROM inbox").fetchone() == expected
        assert not path.exists() and unrelated.read_bytes() == b"unrelated"
        assert len(api.methods("getFile")) == len(api.methods("download")) == 1
        assert len(submitter.calls) == (1 if new_bot else 2)
    finally:
        runtime.store.close()


@pytest.mark.parametrize("owner_relay", [False, True], ids=["sender-filtered", "changed-bot"])
def test_retiring_an_article_removes_only_its_known_staging_leftovers(tmp_path, monkeypatch, owner_relay):
    if owner_relay:
        clock, api, submitter = Clock(), RelayFiles(), SizingSubmitter()
        use_clock(monkeypatch, clock)
        runtime = api.runtime(tmp_path, submitter)
    else:
        clock, api, runtime, submitter = _setup(tmp_path, monkeypatch)
    _queue_article(runtime)
    try:
        lease = runtime.store.claim_inbox()
        [destination] = runtime._staged_paths(lease)
        destination.parent.mkdir(parents=True)
        temporary = destination.with_name(f".{destination.name}.tmp")
        unknown = temporary.with_name(".unlisted.tmp")
        other_event = temporary.parent.with_name("other-event") / temporary.name
        other_event.parent.mkdir()
        for path in (destination, temporary, unknown, other_event):
            path.write_bytes(b"retained")
        assert runtime.store.release_inbox(lease.event_id, reason="interrupted", retry_after_sec=0,
                                           attempts=lease.attempts)

        settings = tmp_path / "settings.json"
        if owner_relay:
            runtime._feed_enabled = False
        else:
            settings.write_text("{")  # an unreadable policy does not retire the event
        assert asyncio.run(runtime.process_one_inbox())
        assert all(path.read_bytes() == b"retained" for path in (destination, temporary, unknown, other_event))

        if owner_relay:
            runtime._bot_id, runtime._feed_enabled = "10", True
        else:
            settings.write_text(json.dumps(normalize_policy("allowlist", ["4"])))
        clock.now = _due(runtime.store.path.parent, 7)
        assert asyncio.run(runtime.process_one_inbox())
        with sqlite3.connect(runtime.store.path) as conn:
            assert conn.execute("SELECT state FROM inbox").fetchone() == ("failed",)
        assert not destination.exists() and not temporary.exists()
        assert unknown.read_bytes() == other_event.read_bytes() == b"retained"
        assert not submitter.calls and not api.methods("getFile") and not api.methods("download")
    finally:
        runtime.store.close()


def test_failed_replace_removes_only_the_current_download_temporary(tmp_path, monkeypatch):
    api = FakeBotApi()
    api.files["photo"] = b"photo"
    destination = tmp_path / "photo.jpg"
    destination.write_bytes(b"previous")
    unrelated = tmp_path / ".unrelated.tmp"
    unrelated.write_bytes(b"unrelated")
    temporary = tmp_path / ".photo.jpg.tmp"
    failure = OSError("synthetic staging replace failure")

    def fail_replace(source, target):
        assert (source, target) == (temporary, destination)
        assert source.read_bytes() == b"photo"
        raise failure

    monkeypatch.setattr(type(destination), "replace", fail_replace)
    with pytest.raises(OSError) as caught:
        asyncio.run(api.client().download_file("photo", destination))
    assert caught.value is failure and not temporary.exists()
    assert destination.read_bytes() == b"previous" and unrelated.read_bytes() == b"unrelated"


# -- The real urllib reader ---------------------------------------------------------------------------------------

class FileServer:
    """A Bot API server on 127.0.0.1: each name's bytes served whole or cut short by a closed connection, with a
    Content-Length or chunked, to a GET (a file) or a POST (a JSON answer). Synthetic bytes only."""

    def __init__(self):
        served = self.served = {}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                self._serve()

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self._serve()

            def _serve(self):
                body, mode = served[self.path.rsplit("/", 1)[-1]]
                sent = body[: len(body) // 2] if mode.endswith("_cut") else body
                self.send_response(200)
                if mode.startswith("chunked"):  # one chunk, cut in its middle when the connection ends early
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    end = b"" if mode.endswith("_cut") else b"\r\n0\r\n\r\n"
                    self.wfile.write(b"%x\r\n" % len(body) + sent + end)
                else:
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(sent)
                self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def serve(self, name, body, mode):
        self.served[name] = (body, mode)
        return f"{self.base}/file/bottoken/documents/{name}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


@pytest.fixture
def file_server():
    server = FileServer()
    yield server
    server.close()


class UrllibFiles(FakeBotApi):
    """Scripted JSON answers as everywhere here; each file's bytes come through the real urllib reader."""

    def __init__(self, server):
        super().__init__()
        self.server = server

    def client(self, token="token"):
        return TelegramClient(token, transport=self, api_server=self.server.base)

    async def get_bytes(self, url, timeout_sec, max_bytes):
        self.calls.append(("download", {"file_id": url.rsplit("/", 1)[-1]}))
        return await UrllibTelegramTransport().get_bytes(url, timeout_sec, max_bytes)


def test_the_urllib_reader_turns_a_body_cut_short_into_a_lost_answer_and_keeps_whole_bodies_exact(file_server):
    """Python's reader raises IncompleteRead, which is no OSError, for a cut chunked body, and returns a body cut below
    its Content-Length without complaint. Each is a lost answer: no code, never an escaped exception or a short file."""
    reader, data = UrllibTelegramTransport(), bytes(range(256)) * 64
    answer = json.dumps({"ok": True, "result": {"file_id": "x", "file_path": "documents/x"}}).encode()
    for mode in ("chunked_cut", "length_cut"):
        with pytest.raises(TelegramApiError) as caught:
            asyncio.run(reader.get_bytes(file_server.serve(f"file-{mode}", data, mode), 5.0, 2 * len(data)))
        assert (type(caught.value), caught.value.error_code, caught.value.description) == (
            TelegramApiError, 0, "IncompleteRead")
        with pytest.raises(TelegramApiError) as caught:
            asyncio.run(reader.post_json(file_server.serve(f"json-{mode}", answer, mode), {}, 5.0))
        assert (type(caught.value), caught.value.error_code) == (TelegramApiError, 0)
    for mode in ("length", "chunked"):  # whole bodies stay exact, up to and including the limit
        assert asyncio.run(reader.get_bytes(file_server.serve(f"file-{mode}", data, mode), 5.0, len(data))) == data
        assert asyncio.run(reader.post_json(file_server.serve(f"json-{mode}", answer, mode), {}, 5.0))["ok"] is True
        with pytest.raises(TelegramFileTooLarge):
            asyncio.run(reader.get_bytes(file_server.serve(f"file-{mode}", data, mode), 5.0, len(data) - 1))


def test_a_file_served_at_another_size_than_getfile_declared_is_a_lost_answer_and_nothing_is_written(tmp_path):
    """getFile's file_size is the file: fewer or more bytes, even in a whole HTTP answer, are no answer with no code,
    before anything is written. An exact size, and a missing, zero, negative or unreadable one, download as before."""
    api, served = FakeBotApi(), bytes(range(200)) * 2
    client = api.client()
    sizes = {"short": 1000, "long": 300, "exact": 400, "missing": None, "zero": 0, "negative": -5, "unreadable": "many"}
    for file_id, size in sizes.items():
        api.files[file_id], api.declared_sizes[file_id] = served, size
    for file_id in ("short", "long"):
        destination = tmp_path / file_id / "file.bin"
        with pytest.raises(TelegramApiError) as caught:
            asyncio.run(client.download_file(file_id, destination))
        assert (type(caught.value), caught.value.error_code, caught.value.description) == (
            TelegramApiError, 0, f"received 400 bytes, getFile said {sizes[file_id]}")
        assert not destination.parent.exists()  # neither the file nor its .tmp, not even the folder
    for file_id in ("exact", "missing", "zero", "negative", "unreadable"):
        destination = tmp_path / file_id / "file.bin"
        assert asyncio.run(client.download_file(file_id, destination)) == destination
        assert destination.read_bytes() == served and sorted(destination.parent.iterdir()) == [destination]


@pytest.mark.parametrize("mode,declared,last", [
    ("chunked_cut", None, "IncompleteRead"), ("length_cut", None, "IncompleteRead"),
    # A whole HTTP answer, fewer bytes than getFile declared: only that size says the file is short.
    ("length", 4698, "received 4098 bytes, getFile said 4698")])
def test_a_download_cut_short_counts_only_while_polls_answer_then_ends_failed_and_the_chat_moves_on(
        tmp_path, monkeypatch, file_server, mode, declared, last):
    api = UrllibFiles(file_server)
    clock, _, runtime, submitter = _setup(tmp_path, monkeypatch, api=api)
    body = b"PK" + bytes(range(256)) * 16
    api.files["cut"] = body
    if declared is not None:
        api.declared_sizes["cut"] = declared
    file_server.serve("cut", body, mode)
    _commit(runtime, 7, document=_document("cut", declared or len(body)))
    _commit(runtime, 8, text="next")
    asyncio.run(runtime._ready_client())
    start = clock.now
    while clock.now - start < 2 * 3600:  # no poll has answered since: a cut read says nothing about the file
        _step(runtime, clock, tmp_path)
    assert submitter.calls == [] and _own_failures(tmp_path) == [0] and len(api.methods("download")) > 20
    start = clock.now
    while not submitter.calls:  # getUpdates answers again, so each cut read now counts against the file
        runtime._provider_ok_at = clock.now
        _step(runtime, clock, tmp_path)
        assert clock.now - start < 3600
    event, staged = submitter.calls[0]
    record = event["message"]["attachments"][0]
    assert staged == () and record["status"] == "failed" and record["file_id"] == "cut"
    assert record["note"].endswith(f"last: no answer ({last})") and clock.now - start >= 1800
    _step(runtime, clock, tmp_path)
    assert [sent["text"] for sent, _ in submitter.calls] == ["", "next"]


@pytest.mark.parametrize("mode", ["length", "chunked"])
def test_the_real_reader_stages_a_whole_file_unchanged_at_once(tmp_path, monkeypatch, file_server, mode):
    api = UrllibFiles(file_server)
    clock, _, runtime, submitter = _setup(tmp_path, monkeypatch, api=api)
    body = bytes(range(256)) * 300
    api.files["whole"] = body
    file_server.serve("whole", body, mode)
    _commit(runtime, 7, document=_document("whole", len(body)))
    assert asyncio.run(runtime.process_one_inbox())
    assert submitter.calls[0][0]["message"]["attachments"][0]["status"] == "staged"
    assert submitter.digests == [[hashlib.sha256(body).hexdigest()]] and len(api.methods("download")) == 1
