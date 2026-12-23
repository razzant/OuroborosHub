"""Completion outcomes through the real SlackClient, OutboundWorker and BridgeStore.

Slack traffic is MockTransport following the External Upload API. Byte transport,
backpressure and lease competition belong to test_upload_recovery; this module owns
known-unsent completion, explicit refusal, lost-response invariants and the
``missing_scope`` facts a slot or completion refusal leaves in the receipt.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import httpx
import pytest
from test_workers_plugin import _Api, _load_plugin

from lib.runtime import (
    _SCOPE_HINT_NAMED, _SCOPE_HINT_UNNAMED, OutboundWorker, _missing_scope_facts, _scope_list, _UploadAttempt,
)
from lib.slack_api import SlackApiError, SlackClient
from lib.store import BridgeStore

UPLOAD_URL = "https://files.slack.com/upload/v1"
COMPLETE = "files.completeUploadExternal"


class _Slack:
    """Fresh slot per upload; queued slot and completion answers are consumed in order."""

    def __init__(self, *complete, slot=()) -> None:
        self.complete = list(complete)
        self.slot = list(slot)  # once spent, allocation succeeds
        self.calls: list[str] = []
        self.completed_ids: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        phase = request.url.path.rsplit("/", 1)[-1] if request.url.host == "slack.com" else "bytes"
        self.calls.append(phase)
        if phase == "files.getUploadURLExternal":
            if self.slot:
                return self.slot.pop(0)
            slot = f"F_UP_{self.uploads()}"
            return httpx.Response(200, json={"ok": True, "upload_url": f"{UPLOAD_URL}/{slot}", "file_id": slot})
        if phase == "bytes":
            assert request.content == b"bytes"
            return httpx.Response(200, text="OK - 5")
        self.completed_ids.append(json.loads(request.content)["files"][0]["id"])
        answer = self.complete.pop(0)
        return answer(request) if callable(answer) else answer

    def uploads(self) -> int:
        return self.calls.count("files.getUploadURLExternal")


def _accepted_then_lost(error: type[httpx.TransportError]):
    def answer(request: httpx.Request) -> httpx.Response:
        # The completion may have applied; the transport cannot prove otherwise.
        raise error("completion response lost", request=request)
    return answer


def _shared():
    def answer(request: httpx.Request) -> httpx.Response:
        slot = json.loads(request.content)["files"][0]["id"]
        return httpx.Response(200, json={"ok": True, "files": [{"id": slot, "title": "report.txt"}]})
    return answer


def _enqueue(store: BridgeStore, tmp_path, request_id: str):
    artifact = tmp_path / f"{request_id}.txt"
    artifact.write_bytes(b"bytes")
    store.enqueue_mutation(request_id=request_id, operation="upload_file", account_id="T1", payload={
        "path": str(artifact), "filename": "report.txt", "channel": "C1", "thread_ts": "1.0"})
    return artifact


def _release(store: BridgeStore) -> None:
    """Let every lease and retry backoff elapse."""
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE outbox SET available_at=0, lease_until=0")


async def _drain(store: BridgeStore, provider: _Slack, rounds: int = 3, observations=None) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        slack = SlackClient("xoxb-test", "xapp-test", http_client=http)
        for _ in range(rounds):
            worker = OutboundWorker(store, slack, workspace_id="T1")  # fresh worker, as after restart
            await worker.process_once()
            await worker.aclose()
            if observations is not None:
                with sqlite3.connect(store.path) as db:
                    db.row_factory = sqlite3.Row
                    observations.append(dict(db.execute("SELECT * FROM outbox").fetchone()))
            _release(store)


@pytest.mark.parametrize("error", [
    httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteTimeout, httpx.WriteError,
])
def test_lost_completion_response_is_uncertain_and_never_uploads_again(tmp_path, error):
    store = BridgeStore(tmp_path)
    artifact = _enqueue(store, tmp_path, "upload-lost")
    provider = _Slack(_accepted_then_lost(error))
    asyncio.run(_drain(store, provider))

    assert provider.calls == ["files.getUploadURLExternal", "bytes", COMPLETE]
    [part] = store.delivery_receipt("upload-lost")["parts"]
    assert part["state"] == "uncertain" and part["attempts"] == 1
    assert part["provider_result"] == {"uncertain": True} and part["error"] == error.__name__
    [attempt] = part["upload_attempts"]
    assert (attempt["file_id"], attempt["bytes"], attempt["completion"], attempt["outcome"]) == (
        "F_UP_1", "accepted", "unknown", "uncertain")
    assert attempt["failure"] == {"phase": "completion", "class": "unknown", "error": error.__name__}
    status = store.status()
    assert status["mutations_uncertain"] == 1 and status["mutations_pending"] == 0
    assert not artifact.exists()


def test_completion_that_never_left_the_worker_retries_the_whole_upload(tmp_path):
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    store = BridgeStore(tmp_path)
    artifact = _enqueue(store, tmp_path, "upload-unsent")
    provider = _Slack(refused, _shared())
    asyncio.run(_drain(store, provider))

    assert provider.calls == ["files.getUploadURLExternal", "bytes", COMPLETE] * 2
    assert provider.completed_ids == ["F_UP_1", "F_UP_2"]
    [part] = store.delivery_receipt("upload-unsent")["parts"]
    assert part["state"] == "delivered" and part["attempts"] == 2
    first, final = part["upload_attempts"]
    assert (first["file_id"], first["bytes"], first["completion"], first["outcome"]) == (
        "F_UP_1", "accepted", "not_applied", "retry")
    assert first["failure"]["class"] == "not_sent"
    assert (final["file_id"], final["completion"], final["outcome"]) == ("F_UP_2", "completed", "delivered")
    assert not artifact.exists()


def test_explicit_completion_answers_keep_their_outcomes(tmp_path):
    rejected = httpx.Response(200, json={"ok": False, "error": "channel_not_found"})
    limited = httpx.Response(429, headers={"Retry-After": "1"}, json={"ok": False, "error": "ratelimited"})
    discarded = httpx.Response(200, json={"ok": False, "error": "file_not_found"})
    cases = {
        "upload-shared": ([_shared()], "delivered", 1, False),
        "upload-rejected": ([rejected], "failed", 1, False),
        "upload-limited": ([limited, _shared()], "delivered", 2, False),
        "upload-discarded": ([discarded, _shared()], "delivered", 2, False),
        "upload-unavailable": ([httpx.Response(503)], "uncertain", 1, True),
    }
    for request_id, (answers, state, uploads, uncertain) in cases.items():
        store = BridgeStore(tmp_path / request_id)
        artifact = _enqueue(store, tmp_path, request_id)
        provider = _Slack(*answers)
        observations = []
        asyncio.run(_drain(store, provider, observations=observations))

        [part] = store.delivery_receipt(request_id)["parts"]
        assert (part["state"], provider.uploads()) == (state, uploads), request_id
        assert provider.completed_ids == [f"F_UP_{i}" for i in range(1, uploads + 1)]
        attempts = part["upload_attempts"]
        assert [a["file_id"] for a in attempts] == provider.completed_ids
        assert all(a["bytes"] == "accepted" for a in attempts)
        if state == "delivered":
            assert part["provider_result"]["files"] == [{"id": f"F_UP_{uploads}", "title": "report.txt"}]
            assert (attempts[-1]["completion"], attempts[-1]["outcome"]) == ("completed", "delivered")
        else:
            assert part["provider_result"] == {"uncertain": uncertain}, request_id
            assert attempts[0]["completion"] == ("unknown" if uncertain else "refused")
            assert attempts[0]["outcome"] == state
        if request_id == "upload-limited":
            assert attempts[0]["completion"] == "not_applied" and attempts[0]["failure"]["class"] == "rate_limited"
            first = observations[0]
            assert first["state"] == "pending" and first["send_started"] == 0
            assert first["available_at"] - first["updated_at"] == pytest.approx(1.0, abs=0.5)
        if request_id == "upload-discarded":
            assert attempts[0]["completion"] == "not_applied" and attempts[0]["failure"]["class"] == "upload_missing"
        assert not artifact.exists()


# Other things a refusal body might carry; the scope diagnostic takes none of them.
_BODY_EXTRAS = {
    "warning": "body-warning-marker",
    "response_metadata": {"messages": ["body-metadata-marker"]},
    "token": "xoxb-0000-bodytokenmarker",
    "upload_url": "https://files.slack.com/upload/body-url-marker?sig=abc",
    "headers": {"Authorization": "Bearer body-header-marker"},
}
_PRIVATE_MARKERS = ("body-warning-marker", "body-metadata-marker", "bodytokenmarker", "body-url-marker",
                    "body-header-marker", UPLOAD_URL, "xoxb-test")


def _missing_scope(status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"ok": False, "error": "missing_scope", **_BODY_EXTRAS,
                                        "needed": "files:write", "provided": "chat:write, users:read.email"})


def _registered_upload(root, tool_json):
    """Queue through the registered ``slack_file_upload``; return the store and a ``slack_receipt`` reader."""
    api, plugin = _Api(root), _load_plugin()
    plugin.bind_place = lambda *address: None  # a Host without place bindings
    plugin.register(api)
    BridgeStore(root).set_runtime(workspace_id="T1")
    source = root / "report.txt"
    source.write_bytes(b"bytes")
    queued = tool_json(api.tools["slack_file_upload"][0](
        None, file_path=str(source), channel_id="C1", request_id="upload-scope"))
    assert queued["state"] == "queued"

    def receipt() -> dict:
        [part] = tool_json(api.tools["slack_receipt"][0](request_id="upload-scope"))["parts"]
        return part

    return BridgeStore(root), receipt


@pytest.mark.parametrize("phase,status,state,completion,failure_class", [
    ("slot", 200, "failed", "not_sent", "refused"),
    ("completion", 403, "failed", "refused", "refused"),
    ("completion", 500, "uncertain", "unknown", "unknown"),  # Naming a scope does not settle the outcome.
])
def test_missing_scope_reaches_the_receipt(tmp_path, tool_json, phase, status, state, completion, failure_class):
    store, receipt = _registered_upload(tmp_path, tool_json)
    refusal = _missing_scope(status)
    provider = _Slack(slot=[refusal]) if phase == "slot" else _Slack(refusal)
    rows = []
    asyncio.run(_drain(store, provider, observations=rows))

    calls = ["files.getUploadURLExternal", "bytes", COMPLETE]
    assert provider.calls == (calls[:1] if phase == "slot" else calls)  # never uploaded again
    part = receipt()
    assert (part["state"], part["error"], part["attempts"]) == (state, "missing_scope", 1)
    assert part["provider_result"] == {"uncertain": state == "uncertain"}
    [attempt] = part["upload_attempts"]
    assert attempt["failure"] == {
        "phase": phase, "class": failure_class, "error": "missing_scope",
        "http_status": status, "needed": "files:write", "provided": "chat:write,users:read.email",
        "hint": _SCOPE_HINT_NAMED}
    assert (attempt["completion"], attempt["outcome"]) == (completion, state)
    kept = json.dumps([rows, part])
    assert not [marker for marker in _PRIVATE_MARKERS if marker in kept]
    assert not list((tmp_path / "outbound" / "files").iterdir())


def test_attempt_stored_before_scope_facts_reads_and_extends_unchanged(tmp_path, tool_json):
    # An upload attempt as 1.13.0 stored it, on a row still waiting for its next claim.
    old = {"attempt": 1, "phase": "slot", "declared_length": 5, "file_id": "", "bytes": "not_sent",
           "bytes_sent": 0, "completion": "not_sent", "outcome": "retry",
           "failure": {"phase": "slot", "class": "provider_unavailable", "error": "missing_scope",
                       "http_status": 503},
           "started_at": "2026-01-01T00:00:00+00:00", "recorded_at": "2026-01-01T00:00:00+00:00"}
    store, receipt = _registered_upload(tmp_path, tool_json)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE outbox SET attempts=1,last_error='missing_scope',upload_attempts_json=?",
                   (json.dumps([old]),))
    assert receipt()["upload_attempts"] == [old]

    asyncio.run(_drain(store, _Slack(slot=[_missing_scope()])))
    first, final = receipt()["upload_attempts"]
    assert first == old
    assert (final["attempt"], final["failure"]["needed"]) == (2, "files:write")


@pytest.mark.parametrize("value,kept", [
    ("files:write", "files:write"),
    ("chat:write, commands,users:read.email", "chat:write,commands,users:read.email"),
    (None, ""), ("", ""), (7, ""), (["files:write"], ""), ({"scope": "files:write"}, ""),
    ("Ask an admin to approve files:write", ""),
    ("https://files.slack.com/upload/v1/leak?sig=leak", ""),
    ("xoxb-1111-leaktoken", ""), ("xapp-1-leaktoken", ""),
    ("files:write,Bearer leaktoken", ""), ("files:write\nleak: header", ""),
    ("a" * 81, ""), (",".join(["files:write"] * 1000), ""),
])
def test_scope_list_is_kept_whole_or_dropped(value, kept):
    assert _scope_list(value) == kept


@pytest.mark.parametrize("details,facts", [
    ({}, {"hint": _SCOPE_HINT_UNNAMED}),
    ({"provided": "chat:write"}, {"provided": "chat:write", "hint": _SCOPE_HINT_UNNAMED}),
    ({"needed": "xoxb-1111-leaktoken", "provided": "chat:write"},
     {"provided": "chat:write", "hint": _SCOPE_HINT_UNNAMED}),
    ({"needed": "files:write"}, {"needed": "files:write", "hint": _SCOPE_HINT_NAMED}),
])
def test_scope_names_slack_did_not_give_are_not_inferred(details, facts):
    assert _missing_scope_facts(SlackApiError("missing_scope", details=details)) == facts


def test_another_refusal_gains_no_scope_facts():
    attempt = _UploadAttempt(number=1, phase="completion")
    attempt.fail(SlackApiError("invalid_auth", status_code=200,
                               details={"needed": "files:write", "provided": "chat:write"}), "refused")
    assert attempt.failure == {"phase": "completion", "class": "refused", "error": "invalid_auth", "http_status": 200}
