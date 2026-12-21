import asyncio
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from telegram_bot import host, owner_feed, senders
from telegram_bot.api import CallWithheld, TelegramClient


_HOST = "http://127.0.0.1:1"
_BINDING = {
    "version": 1, "connector": "telegram-bot", "provider": "telegram", "account_id": "101",
    "conversation_id": "-201", "thread_id": "3", "place_id": "fixture-place", "connected_revision": 4,
}


async def _while_queued(monkeypatch, call, change, *, dispatch=1):
    """Occupy the real executor's only thread until the selected job has been submitted and the policy is saved."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    submit = loop.run_in_executor
    queued, release = asyncio.Event(), threading.Event()
    count = 0

    def observe(executor, fn, *args):
        nonlocal count
        count += 1
        if count != dispatch:
            return submit(executor, fn, *args)
        submit(executor, release.wait, 5)
        future = submit(executor, fn, *args)
        queued.set()
        return future

    monkeypatch.setattr(loop, "run_in_executor", observe)
    task = asyncio.create_task(call())
    try:
        await asyncio.wait_for(queued.wait(), timeout=3)
        change()
    finally:
        release.set()
    return await task


@pytest.fixture
def policy(tmp_path):
    settings = tmp_path / "settings.json"

    def save(*ids):
        settings.write_text(json.dumps(senders.normalize_policy("allowlist", list(ids))), encoding="utf-8")

    def current():
        allowed = senders.read_policy(tmp_path)
        if "41" not in allowed:
            raise senders.SenderNotAllowed(senders.SENDER_FILTERED)
        return allowed

    save("41", "42")
    return save, current


def _raw(data):
    response = io.BytesIO(data)
    response.headers = {"Content-Length": str(len(data))}
    return response


def _reaction():
    return {
        "source_event_id": "telegram:101:1", "provider": "telegram", "account_id": "101",
        "conversation_id": "-201", "thread_id": "3", "conversation_key": "telegram:101:-201:3",
        "actor": {"platform_actor_id": "41", "is_bot": False}, "conversation": {"chat_type": "supergroup"},
        "message": {
            "event_kind": "message_reaction", "message_id": 5, "target_lookup": {"topic_id": 3},
            "reaction": {"target": {"author": {"platform_actor_id": "42"}, "excerpt": "fixture", "topic_id": 3}},
        },
        "text": "", "facts": ["signal.words", "signal.reaction"],
    }


@pytest.mark.parametrize("allowed", [("42",), ("41",), ("41", "42")], ids=["revoked", "redacted", "unchanged"])
def test_presence_turn_prepares_current_event_after_worker_wait(tmp_path, monkeypatch, policy, allowed):
    save, current = policy
    requests = []
    event = _reaction()
    client = host.PresenceHostClient(state_dir=tmp_path, token_provider=lambda: "fixture-token", host_base=_HOST)
    client.capabilities = host.HostCapabilities(status="supported", places_version=1, delivery_version=1)

    def open_turn(request, timeout):
        assert request.full_url == f"{_HOST}/presence/turn"
        requests.append(json.loads(request.data))
        return _raw(b'{"status":"completed","outcome":"silent","turn_ref":"fixture-turn"}')

    monkeypatch.setattr(host, "_open_host", open_turn)
    run = _while_queued(monkeypatch, lambda: client.submit(
        event, [tmp_path / "fixture.txt"], binding_id="fixture-place", connected_revision=4,
        admit=lambda: senders.host_event(event, current())), lambda: save(*allowed))
    if "41" not in allowed:
        with pytest.raises(senders.SenderNotAllowed):
            asyncio.run(run)
        assert not requests
    else:
        result = asyncio.run(run)
        assert (result.binding_id, result.turn_ref, result.outcome) == ("fixture-place", "fixture-turn", "silent")
        expected = senders.host_event(event, frozenset(allowed))
        assert requests == [{
            "binding_id": "fixture-place", "connected_revision": 4, "delivery_reporting_version": 1,
            "staged_files": [str(tmp_path / "fixture.txt")], "event": {**expected, "facts": ["signal.reaction"]},
        }]
        target = requests[0]["event"]["message"]["reaction"]["target"]
        assert ("excerpt" in target, "author" in target) == ("42" in allowed,) * 2
    assert event == _reaction()  # no edits to the frozen input


def _relay(tmp_path, **kwargs):
    return owner_feed.RelayTelegramTransport(
        account_id="101", host_base=_HOST, token_provider=lambda: "fixture-token", allowed_files_root=tmp_path,
        binding=_BINDING, **kwargs,
    )


@pytest.mark.parametrize("media", [False, True], ids=["text", "upload"])
@pytest.mark.parametrize("allowed", [False, True], ids=["revoked", "unchanged"])
def test_relay_post_checks_after_host_worker_wait(tmp_path, monkeypatch, policy, media, allowed):
    save, current = policy
    client = TelegramClient("fixture", transport=_relay(tmp_path), api_server=owner_feed.RELAY_API_SERVER)
    requests = []
    fixture = tmp_path / "fixture.txt"
    fixture.write_text("fixture bytes", encoding="utf-8")

    def open_relay(request, timeout):
        assert request.full_url == f"{_HOST}/telegram/feed/{'upload' if media else 'call'}"
        requests.append(json.loads(request.data))
        return _raw(b'{"ok":true,"result":{"message_id":6}}')

    async def send():
        if media:
            return await client.send_media("document", "-201", fixture, topic_id=3, gate=current,
                                           prepared_caption={"text": "fixture", "parse_mode": ""})
        return await client.send_text_chunk("-201", "fixture", topic_id=3, gate=current)

    monkeypatch.setattr(host, "_open_host", open_relay)
    # Media hashes its local file in an earlier worker; wait at the HTTP worker, not at hashing.
    run = _while_queued(monkeypatch, send, lambda: save("41" if allowed else "42"), dispatch=2 if media else 1)
    if not allowed:
        with pytest.raises(CallWithheld) as error:
            asyncio.run(run)
        assert isinstance(error.value.__cause__, senders.SenderNotAllowed)
        assert not requests
    else:
        assert asyncio.run(run)["message_id"] == 6
        [request] = requests
        assert request["method"] == ("sendDocument" if media else "sendMessage")
        assert request["params"] == {"chat_id": "-201", "message_thread_id": 3,
                                     "caption" if media else "text": "fixture"}
        assert {key: request[key] for key in ("account_id", "place_id", "connected_revision", "thread_id")} == {
            key: _BINDING[key] for key in ("account_id", "place_id", "connected_revision", "thread_id")}
        if media:
            assert request["files"][0]["size"] == len(b"fixture bytes")


@pytest.mark.parametrize("turn", [False, True], ids=["relay", "presence"])
def test_injected_host_kwargs_do_not_stand_in_for_admission(tmp_path, policy, turn):
    save, current = policy
    save("42")
    calls = []

    class Injected:
        async def request_json(self, method, url, **kwargs):
            calls.append((method, url, kwargs))  # deliberately does not run any keyword callback

    if turn:
        client = host.PresenceHostClient(state_dir=tmp_path, token_provider=lambda: "fixture-token", host_base=_HOST,
                                         transport=Injected())
        client.capabilities = host.HostCapabilities(status="supported", places_version=1)
        with pytest.raises(senders.SenderNotAllowed):
            asyncio.run(client.submit(_reaction(), [], admit=lambda: senders.host_event(_reaction(), current())))
    else:
        relay = _relay(tmp_path, host_transport=Injected())
        with pytest.raises(CallWithheld) as error:
            asyncio.run(relay.post_json(f"{owner_feed.RELAY_API_SERVER}/botfixture/sendMessage",
                                       {"chat_id": "-201", "message_thread_id": 3, "text": "fixture"}, 5,
                                       gate=current))
        assert isinstance(error.value.__cause__, senders.SenderNotAllowed)
    assert not calls


@pytest.mark.parametrize("injected", [False, True], ids=["worker", "injected"])
@pytest.mark.parametrize("reason", [senders.PolicyUnreadable, senders.SenderNotAllowed])
def test_relay_download_admission_propagates_without_request(tmp_path, monkeypatch, injected, reason):
    requests, withheld = [], reason("fixture")

    def open_file(*args, **kwargs):
        requests.append(args)
        return b"fixture" if injected else _raw(b"fixture")

    def admit():
        if disabled:
            raise withheld

    def change():
        nonlocal disabled
        disabled = True

    disabled = injected
    relay = _relay(tmp_path, bytes_transport=open_file if injected else None)
    monkeypatch.setattr(owner_feed, "_open_host", open_file)

    async def read():
        return await relay.get_bytes(f"{owner_feed.RELAY_API_SERVER}/file/botfixture/fixture.txt", 5, 100,
                                     before_download=admit)

    with pytest.raises(reason) as error:
        asyncio.run(read() if injected else _while_queued(monkeypatch, read, change))
    assert error.value is withheld
    assert not requests
