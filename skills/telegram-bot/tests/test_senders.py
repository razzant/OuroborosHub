"""Sender policy through the registered connector, with only Telegram and Host faked."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit

import pytest

from telegram_bot.events import parse_telegram_update

from test_owner_group_feed import _FakeTelegramTransport, _ScriptedHostTransport, _v2_identity
from test_plugin import FakeApi, FakeRequest


GROUP = {"id": -100500, "type": "supergroup", "title": "Fixture Room"}
ALLOWED, OTHER = 41, 42
MODE, IDS = "sender_filter_mode", "allowed_sender_ids"
ALLOW = {MODE: "allowlist", IDS: [str(ALLOWED)]}
ACCOUNT = {"standalone": "2002", "owner": "1001"}
PLACE = {"place_id": "fixture-place", "connected_revision": 1}
BOT_NAME = "fixture_bot"
SKILL = Path(__file__).resolve().parents[1]
PHOTO = {"caption": "Fixture photo", "photo": [
    {"file_id": "fixture-photo", "file_unique_id": "fixture-unique", "width": 10, "height": 10, "file_size": 5},
]}
THUMB = {"type": "emoji", "emoji": "👍"}


def person(user_id):
    return {"id": user_id, "is_bot": False, "first_name": "Fixture Sender"}


def message(n, *, user=ALLOWED, chat=GROUP, kind="message", **fields):
    return {"update_id": n, kind: {
        "message_id": n, "date": 1_700_000_000, "chat": chat,
        "from": person(user), "text": f"Fixture message {n}", **fields,
    }}


def reaction(n, target, *, user=ALLOWED, **fields):
    return {"update_id": n, "message_reaction": {
        "chat": GROUP, "message_id": target, "date": 1_700_000_000,
        "user": person(user), "old_reaction": [], "new_reaction": [THUMB], **fields,
    }}


class Provider(_FakeTelegramTransport):
    def __init__(self):
        super().__init__(bot_id=int(ACCOUNT["standalone"]), username=BOT_NAME)
        self.files = []
        self.byte_calls = []
        self.reported_file_size = 5

    async def post_json(self, url, payload, timeout_sec):
        if url.endswith("/getFile"):
            self.files.append(payload["file_id"])
            return {"ok": True, "result": {"file_path": "photos/fixture.jpg", "file_size": self.reported_file_size}}
        return await super().post_json(url, payload, timeout_sec)

    async def get_bytes(self, url, *_args):
        self.byte_calls.append(urlsplit(url).path)
        return b"photo"


class Host(_ScriptedHostTransport):
    def __init__(self, error_type):
        super().__init__(
            identity_caps={"places_version": 1, "telegram_group_feed": 1,
                           "presence_delivery_version": 1, "presence_reaction_context": 1,
                           "presence_continuation_versions": [1, 2]},
            feed_identity=_v2_identity(ACCOUNT["owner"], label=f"@{BOT_NAME}"),
            owner_places={(ACCOUNT["owner"], str(GROUP["id"])): {**PLACE, "state": "active"}},
            call_handler=self.relay_call, turn_handler=self.turn,
        )
        self.error_type = error_type
        self.busy_once = set()
        self.before_file = None

    async def request_json(self, method, url, **kwargs):
        if urlsplit(url).path == "/telegram/feed/call" and self.before_file:
            await self.before_file()
        return await super().request_json(method, url, **kwargs)

    @staticmethod
    def relay_call(body):
        assert body["method"] == "getFile"
        return {"ok": True, "result": {"file_path": "photos/fixture.jpg", "file_size": 5}}

    def turn(self, body):
        n = body["event"]["message"]["message_id"]
        if n in self.busy_once:
            self.busy_once.remove(n)
            raise self.error_type(429, "conversation busy", {
                "ok": False, "disposition": "retry", "code": "presence_capacity_full",
                "field": "conversation", "retry_after": 30,
            })
        return {"status": "completed", "outcome": "silent", "turn_ref": f"fixture-{n}",
                "delivery_reporting_version": 1}

    @property
    def events(self):
        return [turn["event"] for turn in self.turns]


class Connector:
    def __init__(self, plugin, api, state_dir, client_type, error_type):
        self.path = state_dir / "settings.json"
        self.runtimes = {"standalone": plugin._RUNTIME, "owner": plugin._OWNER_RUNTIME}
        self.settings = dict(api.settings)["transport"]["schema"]
        self.routes = {name: (handler, methods) for name, handler, methods in api.routes}
        self.provider = Provider()
        self.host = Host(error_type)
        for runtime in self.runtimes.values():
            runtime.submitter.transport = self.host
        self.runtimes["standalone"].client_factory = lambda token: client_type(token, transport=self.provider)
        self.relay_byte_calls = []
        self.runtimes["owner"].owner_feed._bytes_transport = self.relay_bytes

    def relay_bytes(self, url, *_args):
        self.relay_byte_calls.append(urlsplit(url).path)
        return b"photo"

    def policy(self, value=ALLOW):
        # The installed connector reads this file even if an older settings form did not have the fields.
        self.path.write_text(json.dumps(value), encoding="utf-8")

    async def request(self, path, method="GET", body=None):
        assert path in self.routes, f"The registered plugin has no {path!r} route"
        handler, methods = self.routes[path]
        assert method in methods
        return await handler(FakeRequest(body, method=method))

    async def ready(self, lane):
        runtime = self.runtimes[lane]
        await runtime.submitter.discover_delivery_support()
        if lane == "owner":
            runtime._activate_owner_client(await runtime.owner_feed.identity())
        else:
            assert await runtime._ready_client() is not None
        return runtime

    def receive(self, lane, *updates):
        """Commit real update envelopes, stopping before the background workers are scheduled."""
        runtime = self.runtimes[lane]
        for update in updates:
            if lane == "owner":
                runtime._commit_feed_item({"feed_id": update["update_id"], "update": update,
                                           "place": {**PLACE, "thread_id": ""}}, account=ACCOUNT[lane],
                                          username=BOT_NAME, download_limit=20 * 1024**2)
            else:
                runtime._commit_raw_update(update, account=ACCOUNT[lane], username=BOT_NAME,
                                           download_limit=20 * 1024**2, group_only=False)

    def downloaded(self, lane):
        if lane == "owner":
            return [call["params"]["file_id"] for call in self.host.feed_calls if call["method"] == "getFile"]
        return self.provider.files

    def byte_calls(self, lane):
        return self.relay_byte_calls if lane == "owner" else self.provider.byte_calls


@pytest.fixture
def connector(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("telegram_sender_filter_test", SKILL / "plugin.py",
                                                  submodule_search_locations=[str(SKILL)])
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    # Load doubles' exception/client types from the same plugin package as the runtime.
    error_type = sys.modules[f"{spec.name}.telegram_bot.host"].PresenceHostHTTPError
    client_type = sys.modules[f"{spec.name}.telegram_bot.api"].TelegramClient
    api = FakeApi(tmp_path)
    api.get_settings = lambda _keys: {"TELEGRAM_PUBLIC_BOT_TOKEN": "2002:synthetic"}
    plugin.register(api)
    world = Connector(plugin, api, tmp_path, client_type, error_type)
    try:
        yield world
    finally:
        api.unload()
        for runtime in world.runtimes.values():
            if runtime.store_exists:
                runtime.store.close()


def source(lane, n):
    return f"telegram:{ACCOUNT[lane]}:{n}"


def event_ids(world):
    return [event["source_event_id"] for event in world.host.events]


async def work_inbox(runtime, limit):
    for _ in range(limit):
        if not await runtime.process_one_inbox():
            return
    assert not await runtime.process_one_inbox(), "the fixture's bounded queue did not drain"


def test_sender_settings_round_trip_and_legacy_writers_are_independent(connector):
    async def run():
        # Fresh default must not require manually creating a policy.
        initial = await connector.request("settings/senders")
        assert initial.status_code == 200
        assert json.loads(initial.body) == {MODE: "all", IDS: ""}
        assert not connector.path.exists()
        forms = {form.get("route"): form for form in connector.settings["components"] if form["type"] == "form"}
        original = forms["settings/save"]
        form = forms["settings/senders"]
        assert form["method"] == "POST"
        assert {MODE, IDS} <= {field["name"] for field in form["fields"]}
        assert next(field for field in form["fields"] if field["name"] == IDS)["type"] == "textarea"
        assert not ({MODE, IDS} & {field["name"] for field in original["fields"]})

        # The ID above JavaScript's exact integer range must round trip as text.
        other_id = "9007199254740993"
        binding = "a" * 32
        assert (await connector.request("settings/save", "POST", {"binding_id": binding,
                         "management_group_id": "-100500", "words": "old"})).status_code == 200
        assert (await connector.request("settings/senders", "POST", {MODE: "allowlist",
                         IDS: f"{ALLOWED}\n{other_id}"})).status_code == 200
        assert (await connector.request("settings/save", "POST", {"words": "fresh"})).status_code == 200
        assert (await connector.request("settings/save", "POST", {"management_group_id": "-100501"})).status_code == 200
        current = await connector.request("settings/senders")
        assert json.loads(current.body) == {MODE: "allowlist", IDS: f"{ALLOWED}\n{other_id}"}
        saved = json.loads(connector.path.read_text(encoding="utf-8"))
        assert saved == {MODE: "allowlist", IDS: [str(ALLOWED), other_id], "binding_id": binding,
                         "management_group_id": "-100501", "words": ["fresh"]}
        # Turning off the allowlist makes it possible to switch back intentionally.
        assert (await connector.request("settings/senders", "POST", {MODE: "all", IDS: ""})).status_code == 200
        assert json.loads((await connector.request("settings/senders")).body) == {MODE: "all", IDS: ""}

    asyncio.run(run())


@pytest.mark.parametrize("body", [
    {MODE: "allowlist"}, {IDS: str(ALLOWED)}, {MODE: "bogus", IDS: str(ALLOWED)},
    {MODE: "all", IDS: str(ALLOWED)}, {MODE: "allowlist", IDS: ""},
    {MODE: "allowlist", IDS: [ALLOWED]}, {MODE: "allowlist", IDS: "0"},
    {MODE: "allowlist", IDS: "041"}, {MODE: "allowlist", IDS: "-41"},
    {MODE: "allowlist", IDS: "４１"}, {MODE: "allowlist", IDS: "41.0"},
])
def test_bad_policy_save_writes_nothing(connector, body):
    connector.policy({**ALLOW, "words": ["keep"]})
    before = connector.path.read_bytes()
    response = asyncio.run(connector.request("settings/senders", "POST", body))
    assert response.status_code == 400
    assert connector.path.read_bytes() == before


def test_invalid_saved_fields_are_visible_before_traffic_and_repairable(connector):
    connector.policy({MODE: "allowlist", IDS: [str(ALLOWED), "not-an-id"]})
    status = json.loads(asyncio.run(connector.request("status")).body)
    assert status["sender_filter"] == "invalid_list"
    form = json.loads(asyncio.run(connector.request("settings/senders")).body)
    assert form[MODE] == "allowlist" and form[IDS].startswith("Invalid saved list")
    assert "not-an-id" not in form[IDS]
    assert asyncio.run(connector.request("settings/senders", "POST", form)).status_code == 400
    assert asyncio.run(connector.request("settings/senders", "POST", ALLOW)).status_code == 200
    assert json.loads(asyncio.run(connector.request("status")).body)["sender_filter"] == "allowlist"


def test_settings_routes_cannot_erase_an_unreadable_existing_file(connector):
    connector.path.write_bytes(b'{"sender_filter_mode":"allowlist",')
    before = connector.path.read_bytes()
    for path, body in [("settings/save", {"words": "fresh"}), ("settings/save", {"management_group_id": ""}),
                       ("settings/senders", {MODE: "all", IDS: ""})]:
        assert asyncio.run(connector.request(path, "POST", body)).status_code == 409
        assert connector.path.read_bytes() == before
    for path in ("settings/save", "settings/senders"):
        assert asyncio.run(connector.request(path)).status_code == 409
    status = asyncio.run(connector.request("status"))
    facts = json.loads(status.body)
    assert status.status_code == 200 and facts["sender_filter"] == "unreadable_file"
    assert facts["management_group_id"] is None and facts["outbox_failed"] == 0
    assert "management_group_invalid" not in facts


def test_both_routes_distinguish_an_unknown_group_from_no_group(connector):
    def check(expected):
        for path in ("status", "settings/save"):
            response = asyncio.run(connector.request(path))
            assert response.status_code == 200
            facts = json.loads(response.body)
            assert facts["management_group_id"] == expected
            assert facts.get("management_group_invalid", False) is (expected is None)
            assert b"private-field" not in response.body

    check("")  # before the first save
    for invalid in (None, False, [], "private-field"):
        connector.policy({**ALLOW, "management_group_id": invalid})
        check(None)
        response = asyncio.run(connector.request("settings/save", "POST", {"management_group_id": invalid}))
        assert response.status_code == 400
    assert asyncio.run(connector.request("settings/save", "POST", {"management_group_id": " -42 "})).status_code == 200
    assert json.loads(connector.path.read_text()) == {**ALLOW, "management_group_id": "-42"}
    connector.policy({**ALLOW, "management_group_id": "\t -42 \n"})
    check("-42")
    assert asyncio.run(connector.request("settings/save", "POST", {"management_group_id": ""})).status_code == 200
    check("")
    assert json.loads(connector.path.read_text()) == {**ALLOW, "management_group_id": ""}


@pytest.mark.parametrize("lane", ACCOUNT)
@pytest.mark.parametrize("state", [None, {MODE: "all", IDS: []}], ids=["absent", "explicit-all"])
def test_default_keeps_existing_intake(connector, lane, state):
    async def run():
        runtime = await connector.ready(lane)
        if state is not None:
            connector.policy(state)
        connector.receive(lane, message(1, user=OTHER), reaction(2, 1, user=OTHER))
        await work_inbox(runtime, 2)
        assert event_ids(connector) == [source(lane, n) for n in (1, 2)]
        assert connector.host.events[1]["message"]["reaction"]["target"]["excerpt"]["text"] == "Fixture message 1"

    asyncio.run(run())


@pytest.mark.parametrize("lane", ACCOUNT)
def test_allowlist_filters_before_inbox_and_cache_but_keeps_progress_and_group_discovery(connector, lane):
    async def run():
        runtime = await connector.ready(lane)
        connector.policy({**ALLOW, "words": ["Fixture"]})
        rejected = [
            message(10, user=OTHER, text=f"@{BOT_NAME} Fixture", entities=[
                {"type": "mention", "offset": 0, "length": len(BOT_NAME) + 1},
            ]),
            message(11, user=OTHER, text=None, **PHOTO),
            message(12, user=OTHER, kind="edited_message"),
            message(13, user=OTHER, text=None, location={"latitude": 2.5, "longitude": 3.5}),
            message(14, user=OTHER, reply_to_message=message(2)["message"],
                    forward_origin={"type": "user", "date": 1_700_000_000, "sender_user": person(ALLOWED)}),
            message(15, **{"from": {**person(ALLOWED), "is_bot": True}}),
            message(16, sender_chat={"id": -900, "type": "channel", "title": "Fixture Broadcast"}),
            message(17, is_automatic_forward=True),
            message(18, user=float(ALLOWED)),
            message(19, user=str(ALLOWED)),
            reaction(20, 10, user=OTHER),
            reaction(21, 10, user=ALLOWED, actor_chat={"id": -900, "type": "channel"}),
            {"update_id": 22, "message_reaction_count": {"chat": GROUP, "message_id": 10,
                 "date": 1_700_000_000, "reactions": [{"type": THUMB, "total_count": 2}]}},
        ]
        if lane == "standalone":
            rejected.extend([
                message(23, chat={"id": OTHER, "type": "private"}, user=OTHER),
                message(24, chat={"id": -900, "type": "channel"}, kind="channel_post"),
            ])
        connector.receive(lane, *rejected)
        endpoint_offset = (runtime.store.owner_feed_offset(ACCOUNT[lane]) if lane == "owner"
                           else runtime.store.telegram_offset())
        assert endpoint_offset == rejected[-1]["update_id"] + 1
        assert str(GROUP["id"]) in {item["conversation_id"] for item in runtime.store.offered_groups(ACCOUNT[lane])}
        # No inbox or retained message record for discarded content, even if followed by a real reply.
        assert not any(runtime.store.inbox_event(source(lane, item["update_id"])) for item in rejected)
        assert not runtime.store.reaction_target(ACCOUNT[lane], str(GROUP["id"]), 11)["retained"]
        assert not await runtime.process_one_inbox()
        assert connector.host.events == [] and connector.downloaded(lane) == []

        supported = [message(30, text=None, **PHOTO), reaction(31, 30)]
        if lane == "standalone":
            supported.append(message(32, chat={"id": ALLOWED, "type": "private"}))
        connector.receive(lane, *supported)
        await work_inbox(runtime, len(supported))
        assert connector.downloaded(lane) == ["fixture-photo"]
        assert event_ids(connector) == [source(lane, item["update_id"]) for item in supported]
        assert connector.host.events[0]["message"]["attachments"][0]["status"] == "staged"

    asyncio.run(run())


@pytest.mark.parametrize("lane", ACCOUNT)
@pytest.mark.parametrize("contents", ["{", '{"sender_filter_mode":"allowlist"}',
                                       '{"allowed_sender_ids":["41"]}',
                                       '{"sender_filter_mode":"allowlist","allowed_sender_ids":[41]}'],
                         ids=["unreadable-json", "missing-ids", "missing-mode", "numeric-id"])
def test_damaged_policy_never_becomes_permissive(connector, lane, contents):
    async def run():
        runtime = await connector.ready(lane)
        connector.path.write_text(contents, encoding="utf-8")
        with pytest.raises(RuntimeError, match=r"settings\.json"):
            connector.receive(lane, message(1))
        assert runtime.store.inbox_event(source(lane, 1)) is None
        offset = (runtime.store.owner_feed_offset(ACCOUNT[lane]) if lane == "owner"
                  else runtime.store.telegram_offset())
        assert offset == 0 and not await runtime.process_one_inbox()
        # A correct save lets the still-unacknowledged update be consumed.
        connector.policy()
        connector.receive(lane, message(1))
        await work_inbox(runtime, 1)
        assert event_ids(connector) == [source(lane, 1)]

    asyncio.run(run())


def test_a_channel_reaction_is_filtered_even_if_telegram_names_a_listed_person(connector):
    async def run():
        lane = "standalone"
        runtime = await connector.ready(lane)
        connector.policy()
        channel = {"id": -900, "type": "channel", "title": "Fixture Broadcast"}
        connector.receive(lane, reaction(1, 7, chat=channel), message(2))
        assert runtime.store.telegram_offset() == 3
        assert runtime.store.inbox_event(source(lane, 2)) is not None
        assert runtime.store.inbox_event(source(lane, 1)) is None
        await work_inbox(runtime, 1)
        assert event_ids(connector) == [source(lane, 2)]

    asyncio.run(run())


@pytest.mark.parametrize("lane", ACCOUNT)
def test_deliberate_context_keeps_outer_actor_and_does_not_create_another_event(connector, lane):
    async def run():
        runtime = await connector.ready(lane)
        connector.policy()
        quoted = message(1, user=OTHER, text="Synthetic source text")["message"]
        origin = {"type": "user", "date": quoted["date"], "sender_user": quoted["from"]}
        connector.receive(lane, message(2, reply_to_message=quoted, quote={"text": "source", "position": 10}),
                          message(3, forward_origin=origin))
        await work_inbox(runtime, 2)
        reply, forwarded = connector.host.events
        assert [event["actor"]["platform_actor_id"] for event in (reply, forwarded)] == [str(ALLOWED)] * 2
        assert reply["message"]["reply_to_message"]["from"]["id"] == OTHER
        assert reply["message"]["reply_to_message"]["text"] == "Synthetic source text"
        assert reply["message"]["quote"]["text"] == "source"
        assert forwarded["message"]["forward_origin"] == origin
        assert runtime.store.inbox_event(source(lane, 1)) is None

    asyncio.run(run())


@pytest.mark.parametrize("lane", ACCOUNT)
@pytest.mark.parametrize("other_is_bot", [False, True], ids=["unlisted-person", "listed-bot"])
def test_allowed_reaction_cannot_carry_retained_text_from_a_now_excluded_sender(connector, lane, other_is_bot):
    async def run():
        runtime = await connector.ready(lane)
        excluded = message(1, user=OTHER, text="older excluded text")
        excluded["message"]["from"]["is_bot"] = other_is_bot
        connector.receive(lane, excluded, message(2, text="older allowed text"))
        await work_inbox(runtime, 2)
        assert runtime.store.reaction_target(ACCOUNT[lane], str(GROUP["id"]), 1)["retained"]
        # A reaction can already be queued with enrichment when the policy is tightened.
        connector.receive(lane, reaction(3, 1))
        queued_target = inbox_payload(runtime, source(lane, 3))["message"]["reaction"]["target"]
        assert queued_target["excerpt"]["text"] == "older excluded text"
        connector.policy({**ALLOW, IDS: [str(ALLOWED), str(OTHER)]} if other_is_bot else ALLOW)
        connector.receive(lane, reaction(4, 1), reaction(5, 2))
        await work_inbox(runtime, 3)
        queued, fresh, allowed = connector.host.events[-3:]
        assert [item["source_event_id"] for item in (queued, fresh, allowed)] == [source(lane, n) for n in (3, 4, 5)]
        for item in (queued, fresh):
            target = item["message"]["reaction"]["target"]
            assert target["message_id"] == "1"
            assert not ({"author", "excerpt"} & target.keys())
            assert "older excluded text" not in json.dumps(item)
        assert "older excluded text" not in json.dumps(runtime.store.inbox_event(source(lane, 4)))
        target = allowed["message"]["reaction"]["target"]
        assert target["author"]["platform_actor_id"] == str(ALLOWED)
        assert target["excerpt"]["text"] == "older allowed text"

    asyncio.run(run())


@pytest.mark.parametrize("lane", ACCOUNT)
@pytest.mark.parametrize("old_state", ["pending", "expired-lease", "busy"])
def test_restricted_backlog_ends_before_download_or_host_even_when_old_rows_retry(connector, lane, old_state):
    async def run():
        runtime = await connector.ready(lane)
        first = message(1, user=OTHER, **({"text": None, **PHOTO} if old_state != "busy" else {}))
        connector.receive(lane, first, message(2))
        if old_state == "expired-lease":
            lease = runtime.store.claim_inbox()
            assert lease is not None and lease.event_id == source(lane, 1)
            with sqlite3.connect(runtime.store.path) as db:
                db.execute("UPDATE inbox SET lease_until=1 WHERE event_id=?", (lease.event_id,))
        if old_state == "busy":
            connector.host.busy_once.add(1)
            assert await runtime.process_one_inbox()
            assert event_ids(connector) == [source(lane, 1)]
            with sqlite3.connect(runtime.store.path) as db:
                assert db.execute("SELECT state,attempts FROM inbox WHERE event_id=?",
                                  (source(lane, 1),)).fetchone() == ("pending", 0)
                db.execute("UPDATE inbox SET available_at=0 WHERE event_id=?", (source(lane, 1),))
            connector.host.turns.clear()
        connector.policy()
        await work_inbox(runtime, 2)
        assert connector.downloaded(lane) == []
        assert event_ids(connector) == [source(lane, 2)]
        assert runtime.store.status_snapshot()["inbox_waiting"] == 0
        connector.policy({MODE: "all", IDS: []})
        assert not await runtime.process_one_inbox(), "an already skipped source must not replay"

    asyncio.run(run())


def test_filtered_download_retry_removes_only_its_own_failure_record(connector, monkeypatch):
    async def run():
        lane = "standalone"
        runtime = await connector.ready(lane)
        post = connector.provider.post_json
        requests = []

        async def fail_download(url, payload, timeout_sec):
            if url.endswith("/getFile"):
                requests.append(payload["file_id"])
                return {"ok": False, "error_code": 500, "description": "Temporary file service error",
                        "parameters": {"retry_after": 3600}}
            return await post(url, payload, timeout_sec)

        monkeypatch.setattr(connector.provider, "post_json", fail_download)
        connector.receive(lane, message(1, user=OTHER, text=None, **PHOTO),
                          message(2, chat={"id": ALLOWED, "type": "private"}, text=None, **PHOTO))
        first, next_event = source(lane, 1), source(lane, 2)
        assert await runtime.process_one_inbox()
        assert await runtime.process_one_inbox()
        assert runtime.store.download_failure(first, 0)["own_failures"] == 1
        other_failure = runtime.store.download_failure(next_event, 0)
        assert other_failure["own_failures"] == 1

        connector.policy()
        with sqlite3.connect(runtime.store.path) as db:
            db.execute("UPDATE inbox SET available_at=0 WHERE event_id=?", (first,))
        assert await runtime.process_one_inbox()
        assert requests == ["fixture-photo", "fixture-photo"]
        assert connector.byte_calls(lane) == [] and connector.host.events == []
        assert runtime.store.download_failure(first, 0) is None
        assert runtime.store.download_failure(next_event, 0) == other_failure
        status = runtime.store.status_snapshot()
        assert (status["senders_filtered"], status["inbox_waiting"]) == (1, 1)
        connector.policy({MODE: "all", IDS: []})
        assert not await runtime.process_one_inbox(), "the filtered retry is terminal"

    asyncio.run(run())


def test_owner_feed_filtered_edit_clears_retained_group_words_without_waking_host(connector):
    async def run():
        lane = "owner"
        account, group = ACCOUNT[lane], str(GROUP["id"])
        runtime = await connector.ready(lane)
        original = message(1, user=OTHER, text="Previously retained words")
        connector.receive(lane, original)
        await work_inbox(runtime, 1)
        assert runtime.store.message_author(account, group, 1) == (str(OTHER), False)

        def retained_text():
            with sqlite3.connect(runtime.store.path) as db:
                return db.execute("SELECT text FROM telegram_messages WHERE account_id=? AND chat_id=? AND message_id=1",
                                  (account, group)).fetchone()

        assert retained_text() == ("Previously retained words",)
        connector.policy()
        connector.receive(lane, {"update_id": 2, "edited_message": {
            **original["message"], "edit_date": 1_700_000_100, "text": "Excluded new words"}})
        assert runtime.store.owner_feed_offset(account) == 3
        assert runtime.store.inbox_event(source(lane, 2)) is None
        assert not await runtime.process_one_inbox()
        assert event_ids(connector) == [source(lane, 1)]
        assert runtime.store.message_author(account, group, 1) == (str(OTHER), False)
        assert retained_text() == ("",)

    asyncio.run(run())


def inbox_payload(runtime, event_id):
    with sqlite3.connect(runtime.store.path) as db:
        (payload,) = db.execute("SELECT payload_json FROM inbox WHERE event_id=?", (event_id,)).fetchone()
    return json.loads(payload)


def test_upgrade_of_legacy_inbox_uses_only_sender_facts_it_actually_stored(connector):
    async def run():
        lane = "standalone"
        runtime = await connector.ready(lane)
        # Write with the pre-filter parser/commit_update contract, not the new raw-update path.
        cases = [
            (message(1), True),
            (message(2, user=OTHER, text=None, **PHOTO), True),
            (message(3, text=None, **PHOTO), False),
            (message(4, text=None, sender_chat=GROUP, **PHOTO), False),
            (message(5, chat={"id": ALLOWED, "type": "private"}), False),
        ]
        for update, places in cases:
            n = update["update_id"]
            event = parse_telegram_update(update, bot_account_id=ACCOUNT[lane], places=places)
            assert event is not None
            assert runtime.store.commit_update(n, event)
            stored = inbox_payload(runtime, source(lane, n))
            assert stored == event.to_dict() and "_sender" not in stored
            assert ("facts" in stored) == places
            assert stored["actor"]["platform_actor_id"] == str(OTHER if n == 2 else ALLOWED)
            assert "sender_chat" not in stored["actor"]  # the old parser did not preserve it without Places

        connector.policy()
        await work_inbox(runtime, len(cases))
        assert event_ids(connector) == [source(lane, n) for n in (1, 5)]
        assert connector.downloaded(lane) == [] and connector.byte_calls(lane) == []
        connector.policy({MODE: "all", IDS: []})
        assert not await runtime.process_one_inbox()

    asyncio.run(run())


def test_v030_untyped_message_only_proves_a_matching_direct_chat(connector):
    async def run():
        lane = "standalone"
        runtime = await connector.ready(lane)
        connector.policy()
        # 0.3.0 stored no event_kind, facts or is_bot. Its parser accepted only non-bot messages.
        for n, chat_id in enumerate((ALLOWED, OTHER, GROUP["id"], ALLOWED), 1):
            chat_type = "private" if chat_id > 0 else "supergroup"
            update = message(n, chat={"id": chat_id, "type": chat_type})
            event = parse_telegram_update(update, bot_account_id=ACCOUNT[lane], places=False)
            assert runtime.store.commit_update(n, event)
            stored = event.to_dict()
            stored["actor"] = {"platform": "telegram", "platform_actor_id": str(ALLOWED), "username": "",
                               "first_name": "Reader", "last_name": "", "language_code": ""}
            stored["conversation"] = {"platform": "telegram", "bot_account_id": ACCOUNT[lane],
                                      "chat_id": str(chat_id), "chat_type": chat_type, "title": "",
                                      "username": "", "topic_id": None}
            stored["message"] = {"message_id": n, "sent_at_epoch": 1_700_000_000,
                                 "reply_to_message_id": None, "attachments": []}
            with sqlite3.connect(runtime.store.path) as db:
                db.execute("UPDATE inbox SET payload_json=? WHERE event_id=?",
                           (json.dumps(stored), event.source_event_id))
            assert runtime._answers_allowed("presence:" + event.source_event_id, {
                "chat_id": str(chat_id), "reply_to_message_id": n,
            }) is (chat_id == ALLOWED)
        # A reply anchored to another of those rows must not depend on a newer message cache.
        with sqlite3.connect(runtime.store.path) as db:
            db.execute("DELETE FROM telegram_messages")
        assert runtime._answers_allowed("presence:" + source(lane, 1), {
            "chat_id": str(ALLOWED), "reply_to_message_id": 4, "_anchor_event": source(lane, 4),
        })
        await work_inbox(runtime, 4)
        assert event_ids(connector) == [source(lane, 1), source(lane, 4)]

    asyncio.run(run())


def test_new_non_places_group_proof_keeps_inbox_payload_readable_on_rollback(connector):
    async def run():
        lane = "standalone"
        connector.host.identity_caps["places_version"] = 0
        runtime = await connector.ready(lane)
        assert not runtime.submitter.places_version
        binding = {"binding_id": "a" * 32}
        connector.policy(binding)
        update = message(1, text=None, **PHOTO)
        legacy_shape = parse_telegram_update(update, bot_account_id=ACCOUNT[lane], places=False).to_dict()
        connector.receive(lane, update)  # record proof even while the filter is off
        stored_initially = inbox_payload(runtime, source(lane, 1))
        connector.policy({**binding, **ALLOW})
        # getFile discovers an oversized download, so the attachment status is checkpointed before submission.
        connector.provider.reported_file_size = 21 * 1024**2
        await work_inbox(runtime, 1)
        assert event_ids(connector) == [source(lane, 1)]
        assert connector.downloaded(lane) == ["fixture-photo"] and connector.byte_calls(lane) == []
        stored_after_checkpoint = inbox_payload(runtime, source(lane, 1))
        assert stored_after_checkpoint["message"]["attachments"][0]["status"] == "too_large"
        assert stored_initially == legacy_shape
        assert stored_after_checkpoint.keys() == legacy_shape.keys()

    asyncio.run(run())


@pytest.mark.parametrize("lane", ACCOUNT)
@pytest.mark.parametrize("tighten", [False, True], ids=["default", "denied"])
def test_getfile_in_flight_does_not_start_bytes_after_sender_removal(connector, lane, tighten):
    async def run():
        runtime = await connector.ready(lane)
        started, release = asyncio.Event(), asyncio.Event()

        async def wait_to_finish():
            started.set()
            await release.wait()

        if lane == "owner":
            connector.host.before_file = wait_to_finish
        else:
            provider_get = connector.provider.post_json

            async def post_json(url, payload, timeout_sec):
                if url.endswith("/getFile"):
                    await wait_to_finish()
                return await provider_get(url, payload, timeout_sec)

            connector.provider.post_json = post_json
        connector.receive(lane, message(1, user=OTHER, text=None, **PHOTO), message(2))
        attempt = asyncio.create_task(runtime.process_one_inbox())
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            if tighten:
                connector.policy()
            release.set()
            assert await asyncio.wait_for(attempt, timeout=3)
        finally:
            if not attempt.done():
                attempt.cancel()
                await asyncio.gather(attempt, return_exceptions=True)
        await work_inbox(runtime, 1)
        assert event_ids(connector) == [source(lane, n) for n in ((2,) if tighten else (1, 2))]
        assert connector.downloaded(lane) == ["fixture-photo"]  # metadata call happened even when bytes must not
        calls = connector.byte_calls(lane)
        assert len(calls) == (0 if tighten else 1), calls
        if not tighten:
            assert connector.host.events[0]["message"]["attachments"][0]["status"] == "staged"
        assert runtime.store.status_snapshot()["inbox_waiting"] == 0
        assert not any(path.is_file() for path in (runtime.state_dir / "staging").rglob("*"))

    asyncio.run(run())


@pytest.mark.parametrize("step", ["metadata", "bytes"])
def test_no_download_starts_after_removal_while_waiting_for_a_worker(tmp_path, monkeypatch, step):
    from telegram_bot import api
    from telegram_bot.senders import SenderNotAllowed

    client = api.TelegramClient("synthetic", api_server="http://telegram.invalid")
    opened = []
    permitted = True
    original = asyncio.to_thread

    async def delayed(call, *args, **kwargs):
        nonlocal permitted
        if call.__name__ == {"metadata": "_post_json", "bytes": "_get_bytes"}[step]:
            permitted = False
        return await original(call, *args, **kwargs)

    def admit():
        if not permitted:
            raise SenderNotAllowed()

    def metadata(*args, **kwargs):
        opened.append("metadata")
        return {"ok": True, "result": {"file_path": "fixture"}}

    def unexpected(*args, **kwargs):
        pytest.fail("A download reached the file server after the sender was removed")

    monkeypatch.setattr(asyncio, "to_thread", delayed)
    monkeypatch.setattr(api, "_open_json", metadata)
    monkeypatch.setattr(api.urllib.request, "urlopen", unexpected)
    with pytest.raises(SenderNotAllowed):
        asyncio.run(client.download_file("fixture", tmp_path / "photo", before_download=admit))
    assert opened == ([] if step == "metadata" else ["metadata"])


def test_sender_removal_during_host_discovery_withholds_staged_input(connector, monkeypatch):
    async def run():
        lane = "standalone"
        runtime = await connector.ready(lane)
        discover = runtime.submitter.discover_delivery_support
        staging = runtime.state_dir / "staging"
        staged_at_discovery = []

        async def discover_while_policy_changes():
            staged_at_discovery.extend(path.read_bytes() for path in staging.rglob("*") if path.is_file())
            await asyncio.sleep(0)
            connector.policy()
            return await discover()

        connector.receive(lane, message(1, user=OTHER, text=None, **PHOTO), message(2))
        # Keep PresenceHostClient.submit real. Only its awaited capability lookup induces the policy change.
        with monkeypatch.context() as patch:
            patch.setattr(runtime.submitter, "discover_delivery_support", discover_while_policy_changes)
            assert await runtime.process_one_inbox()
        assert staged_at_discovery == [b"photo"]
        assert connector.host.events == []
        assert not any(path.is_file() for path in staging.rglob("*"))
        await work_inbox(runtime, 1)
        assert event_ids(connector) == [source(lane, 2)]
        assert runtime.store.status_snapshot()["inbox_waiting"] == 0

    asyncio.run(run())
