"""Slack's ``missing_scope`` facts from a failed upload to ``slack_receipt``.

The registered ``slack_file_upload`` and ``slack_receipt`` tools, the real
BridgeStore, OutboundWorker and SlackClient, against a MockTransport provider.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import httpx
import pytest
from test_workers_plugin import _Api, _load_plugin

from lib.runtime import OutboundWorker
from lib.slack_api import SlackClient
from lib.store import BridgeStore

UPLOAD_URL = "https://files.slack.com/upload/v1/signed-capability"
PHASES = {"files.getUploadURLExternal": "slot", "files.completeUploadExternal": "completion"}
ALL_CALLS = ["slot", "bytes", "completion"]
# Everything else a refusal body might carry; none of it belongs in a receipt.
EXTRA = {
    "warning": "body-warning-marker",
    "response_metadata": {"messages": ["body-metadata-marker"]},
    "token": "xoxb-0000-bodytokenmarker",
    "upload_url": "https://files.slack.com/upload/v1/body-url-marker?sig=abc",
    "headers": {"Authorization": "Bearer body-header-marker"},
}
EXTRA_MARKERS = ("body-warning-marker", "body-metadata-marker", "bodytokenmarker", "body-url-marker",
                 "body-header-marker", "signed-capability", "xoxb-test")


def _refusal(error: str = "missing_scope", status: int = 200, **fields) -> httpx.Response:
    return httpx.Response(status, json={"ok": False, "error": error, **EXTRA, **fields})


class _Provider:
    """The three upload phases; a phase's queued answers go first, then it succeeds."""

    def __init__(self, **answers) -> None:
        self.answers = {phase: list(queued) for phase, queued in answers.items()}
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        phase = PHASES[request.url.path.rsplit("/", 1)[-1]] if request.url.host == "slack.com" else "bytes"
        self.calls.append(phase)
        if self.answers.get(phase):
            return self.answers[phase].pop(0)
        slot = f"F_UP_{self.calls.count('slot')}"
        if phase == "slot":
            return httpx.Response(200, json={"ok": True, "upload_url": UPLOAD_URL, "file_id": slot})
        if phase == "bytes":
            return httpx.Response(200, text="OK - 5")
        return httpx.Response(200, json={"ok": True, "files": [{"id": slot}]})


class _Bridge:
    def __init__(self, root, tool_json) -> None:
        self.root, self.decode = root, tool_json
        self.api = _Api(root)
        _load_plugin().register(self.api)
        self.store = BridgeStore(root)

    def upload(self, request_id: str = "upload-1") -> None:
        source = self.root / "report.txt"
        source.write_bytes(b"bytes")
        queued = self.decode(self.api.tools["slack_file_upload"][0](
            None, file_path=str(source), channel_id="C1", request_id=request_id))
        assert queued["state"] == "queued"

    def drain(self, provider: _Provider, rounds: int = 3) -> None:
        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
                slack = SlackClient("xoxb-test", "xapp-test", http_client=http)
                for _ in range(rounds):
                    worker = OutboundWorker(self.store, slack)
                    await worker.process_once()
                    await worker.aclose()
                    with sqlite3.connect(self.store.path) as db:  # Let leases and backoffs elapse.
                        db.execute("UPDATE outbox SET available_at=0, lease_until=0")

        asyncio.run(run())

    def receipt(self, request_id: str = "upload-1") -> dict:
        [part] = self.decode(self.api.tools["slack_receipt"][0](request_id=request_id))["parts"]
        return part

    def stored_outcome(self) -> str:
        with sqlite3.connect(self.store.path) as db:
            return json.dumps(db.execute(
                "SELECT upload_attempts_json,result_json,last_error,report_payload_json FROM outbox").fetchall())

    def staged(self) -> list:
        return list((self.root / "outbound" / "files").iterdir())


@pytest.fixture
def bridge(tmp_path, tool_json):
    return _Bridge(tmp_path, tool_json)


@pytest.mark.parametrize("status", [200, 403])
@pytest.mark.parametrize("phase", ["slot", "completion"])
def test_missing_scope_keeps_only_the_names_slack_gave(bridge, phase, status):
    bridge.upload()
    provider = _Provider(**{phase: [_refusal(status=status, needed="files:write",
                                             provided="chat:write, commands,users:read.email")]})
    bridge.drain(provider)

    assert provider.calls == ALL_CALLS[:ALL_CALLS.index(phase) + 1]  # Refused once, never retried.
    part = bridge.receipt()
    assert (part["state"], part["error"], part["attempts"]) == ("failed", "missing_scope", 1)
    assert part["provider_result"] == {"uncertain": False}
    [attempt] = part["upload_attempts"]
    failure = attempt["failure"]
    hint = failure.pop("hint")
    assert failure == {"phase": phase, "class": "refused", "error": "missing_scope", "http_status": status,
                       "needed": "files:write", "provided": "chat:write,commands,users:read.email"}
    assert "named the missing permission in needed" in hint and "manifest entry alone grants nothing" in hint
    assert attempt["outcome"] == "failed"
    assert (attempt["bytes"], attempt["completion"]) == (
        ("not_sent", "not_sent") if phase == "slot" else ("accepted", "refused"))
    kept = bridge.stored_outcome() + json.dumps(part)
    assert not [marker for marker in EXTRA_MARKERS if marker in kept]
    assert not bridge.staged()


@pytest.mark.parametrize("fields", [{}, {"needed": ""}, {"needed": None}, {"provided": "chat:write"}])
def test_absent_scope_names_are_not_inferred(bridge, fields):
    bridge.upload()
    bridge.drain(_Provider(slot=[_refusal(**fields)]))

    part = bridge.receipt()
    assert (part["state"], part["error"]) == ("failed", "missing_scope")
    failure = part["upload_attempts"][0]["failure"]
    assert "needed" not in failure and failure.get("provided") == fields.get("provided")
    assert "do not assume which one is missing" in failure["hint"]
    assert "files:" not in json.dumps(failure)


@pytest.mark.parametrize("value", [
    ["files:write"], {"scope": "files:write"}, 7, "Ask an admin to approve files:write",
    "https://files.slack.com/upload/v1/leak?sig=leak", "xoxb-1111-leaktoken", "xapp-1-leaktoken",
    "files:write,Bearer leaktoken", "files:write\nleak: header", "a" * 81, ",".join(["files:write"] * 1000),
])
def test_a_value_that_is_not_a_scope_list_is_dropped_whole(bridge, value):
    bridge.upload()
    bridge.drain(_Provider(completion=[_refusal(needed=value, provided="chat:write")]))

    part = bridge.receipt()
    failure = part["upload_attempts"][0]["failure"]
    assert "needed" not in failure and failure["provided"] == "chat:write"
    assert "holds no needed scope name" in failure["hint"]
    assert "leak" not in bridge.stored_outcome() + json.dumps(part)
    assert (part["state"], part["error"]) == ("failed", "missing_scope")


def test_the_byte_host_answer_is_not_read_as_a_scope_refusal(bridge):
    bridge.upload()
    provider = _Provider(bytes=[_refusal(status=403, needed="files:write", provided="chat:write")])
    bridge.drain(provider)

    assert provider.calls == ["slot", "bytes"]
    part = bridge.receipt()
    assert (part["state"], part["error"]) == ("failed", "upload_bytes_http_403")
    assert part["upload_attempts"][0]["failure"] == {
        "phase": "bytes", "class": "refused", "error": "upload_bytes_http_403", "http_status": 403}


@pytest.mark.parametrize("phase", ["slot", "completion"])
def test_other_refusals_gain_no_scope_facts(bridge, phase):
    bridge.upload()
    bridge.drain(_Provider(**{phase: [_refusal("invalid_auth", needed="files:write", provided="chat:write")]}))

    part = bridge.receipt()
    assert (part["state"], part["error"], part["attempts"]) == ("failed", "invalid_auth", 1)
    assert part["upload_attempts"][0]["failure"] == {
        "phase": phase, "class": "refused", "error": "invalid_auth", "http_status": 200}


def test_success_and_a_retried_rate_limit_are_unchanged_before_a_scope_refusal(bridge):
    bridge.upload("upload-shared")
    bridge.drain(_Provider())
    shared = bridge.receipt("upload-shared")
    assert (shared["state"], shared["error"], shared["attempts"]) == ("delivered", "", 1)
    assert "failure" not in shared["upload_attempts"][0]

    bridge.upload()
    limited = httpx.Response(429, headers={"Retry-After": "1"}, json={"ok": False, "error": "ratelimited"})
    provider = _Provider(slot=[limited, _refusal(needed="files:write")])
    bridge.drain(provider)
    assert provider.calls == ["slot", "slot"]
    part = bridge.receipt()
    assert (part["state"], part["error"], part["attempts"]) == ("failed", "missing_scope", 2)
    first, final = part["upload_attempts"]
    assert (first["outcome"], first["failure"]) == ("retry", {
        "phase": "slot", "class": "rate_limited", "error": "ratelimited", "http_status": 429})
    assert final["failure"]["needed"] == "files:write" and "provided" not in final["failure"]


def test_missing_scope_does_not_settle_an_unknown_completion(bridge):
    bridge.upload()
    provider = _Provider(completion=[_refusal(status=500, needed="files:write")])
    bridge.drain(provider)

    assert provider.calls == ALL_CALLS
    part = bridge.receipt()
    assert (part["state"], part["error"]) == ("uncertain", "missing_scope")
    assert part["provider_result"] == {"uncertain": True}
    [attempt] = part["upload_attempts"]
    assert (attempt["completion"], attempt["failure"]["class"], attempt["failure"]["needed"]) == (
        "unknown", "unknown", "files:write")


def test_rows_recorded_before_scope_facts_read_and_extend_unchanged(bridge):
    # An upload attempt as 1.13.0 stored it, on a row still waiting for its next claim.
    old = {"attempt": 1, "phase": "slot", "declared_length": 5, "file_id": "", "bytes": "not_sent",
           "bytes_sent": 0, "completion": "not_sent", "outcome": "retry",
           "failure": {"phase": "slot", "class": "provider_unavailable", "error": "missing_scope",
                       "http_status": 503},
           "started_at": "2026-01-01T00:00:00+00:00", "recorded_at": "2026-01-01T00:00:00+00:00"}
    bridge.upload()
    with sqlite3.connect(bridge.store.path) as db:
        db.execute("UPDATE outbox SET attempts=1,last_error='missing_scope',upload_attempts_json=?",
                   (json.dumps([old]),))
    assert bridge.receipt()["upload_attempts"] == [old]

    bridge.drain(_Provider(slot=[_refusal(needed="files:write")]))
    first, final = bridge.receipt()["upload_attempts"]
    assert first == old
    assert (final["attempt"], final["failure"]["needed"]) == (2, "files:write")
