"""Who may see and control a call, what the line tells anyone, and where the Host Service token may go.

Fixtures only: fake tokens, scripted legs and a scripted host in this process; no sockets, no real service."""
import asyncio
import copy
import json
import os
import pickle

import pytest

from conftest import import_plugin
from owncall import TASK, proof_for
from phone import daemon
from phone import manager as mgr
from phone.peer import HostClient, HostToken, PeerRefused, loopback_origin
from test_manager import FakeHost, FakeLeg, FakeProvider, manager, no_peer  # noqa: F401  (no_peer: a fixture)

FAKE = "fake-token-for-tests"


# -- the token -------------------------------------------------------------------------------------------

def test_the_host_token_keeps_the_hosts_skill_token_contract(monkeypatch):
    token = HostToken(FAKE)
    assert token.use_in_request() == FAKE
    for shown in (repr(token), str(token), f"{token}", f"{token!r}", "%s" % token, json.dumps({"t": str(token)})):
        assert FAKE not in shown
    for attempt in (lambda: pickle.dumps(token), lambda: copy.copy(token), lambda: copy.deepcopy(token),
                    lambda: token.__getstate__()):
        with pytest.raises((TypeError, copy.Error)):
            attempt()
    with pytest.raises(AttributeError):
        token._value = "other"
    with pytest.raises(ValueError):
        HostToken("  ")


def test_the_host_token_has_the_surface_of_the_hosts_own_class(core):
    try:
        from ouroboros.skill_token import SkillToken  # Ouroboros 7.11 and newer
    except ImportError:
        pytest.skip("this core has no ouroboros.skill_token")
    host, ours = SkillToken(FAKE), HostToken(FAKE)
    for name in ("use_in_request", "__repr__", "__str__", "__format__", "__reduce__", "__reduce_ex__", "__copy__",
                 "__deepcopy__", "__getstate__"):
        assert callable(getattr(type(host), name)) and name in vars(HostToken), name
    assert host.use_in_request() == ours.use_in_request() and FAKE not in repr(host) + repr(ours)


def test_the_companion_takes_the_token_out_of_its_environment(monkeypatch):
    monkeypatch.setenv("HOST_SERVICE_URL", "http://127.0.0.1:8765")
    monkeypatch.setenv("HOST_SERVICE_TOKEN", FAKE)
    client = daemon.host_from_env()
    assert client is not None and "HOST_SERVICE_TOKEN" not in os.environ
    assert client.auth_headers() == {"x-skill-token": FAKE}
    assert FAKE not in repr(client) and FAKE not in repr(vars(client)) and FAKE not in str(vars(client))
    assert client.ws_url("abc/def") == "ws://127.0.0.1:8765/call/abc%2Fdef/peer"


@pytest.mark.parametrize("url", ["http://example.com:8765", "https://127.0.0.1:8765", "http://127.0.0.1",
                                 "http://user:pw@127.0.0.1:8765", "http://127.0.0.1:8765/api",
                                 "http://127.0.0.1:8765/?next=x", "http://127.0.0.2:8765", "http://localhost:8765",
                                 "http://[::1]:8765", "ws://127.0.0.1:8765", ""])
def test_the_token_goes_to_the_loopback_host_service_only(url, monkeypatch):
    with pytest.raises(ValueError):
        loopback_origin(url)
    with pytest.raises(ValueError):
        HostClient(url, FAKE)
    monkeypatch.setenv("HOST_SERVICE_URL", url)
    monkeypatch.setenv("HOST_SERVICE_TOKEN", FAKE)
    assert daemon.host_from_env() is None  # refused before any request, the token sent nowhere


def test_the_ports_spawned_by_the_host_keep_their_origin():
    assert loopback_origin("http://127.0.0.1:1/") == "http://127.0.0.1:1"
    assert HostClient("http://127.0.0.1:3", FAKE).ws_url("c") == "ws://127.0.0.1:3/call/c/peer"


# -- one physical call, controlled only by its own work ---------------------------------------------------

def _answered_place_call(m, task_id=TASK):
    async def go():
        result = await m.dial(number="+15550001001", purpose="p", owner_approved=True, task_id=task_id)
        leg = m.provider.dialled[-1]
        await leg.accept()
        await asyncio.sleep(0.05)
        return result
    return go()


def test_hangup_and_keys_need_the_exact_handle_and_the_calls_own_work(tmp_path, no_peer):
    async def scenario():
        m = manager(tmp_path, FakeHost())
        result = await _answered_place_call(m)
        call = m.active
        handle, mine = result["handle"], proof_for(call)
        facts = {"handle": handle, "conv": call.conversation_id}
        stranger = {"task_id": "task-2", "owner_call_id": "", "voice_call_id": ""}
        other_voice = {"task_id": "task-3", "owner_call_id": "", "voice_call_id": "another-call"}
        owner_pretend = {"task_id": "task-4", "owner_call_id": call.call_id, "voice_call_id": call.call_id}
        voice = {"task_id": "task-5", "owner_call_id": "", "voice_call_id": call.call_id}
        facts["refused"] = [
            (await m.dtmf("1", **handle, proof=p))["code"] for p in (None, {}, stranger, other_voice, owner_pretend)]
        facts["wrong_handle"] = [
            (await m.dtmf("1", **{**handle, key: value}, proof=mine))["code"]
            for key, value in (("call_ref", "0" * 16), ("account_id", "x@pbx.test"), ("conversation_id", "+1555"))]
        facts["keys"] = [await m.dtmf("1", **handle, proof=p) for p in (mine, voice)]
        facts["status_other"] = m.status(stranger).get("calls")
        facts["status_line"] = m.status()
        facts["status_mine"] = [c["call_ref"] for c in m.status(mine)["calls"]]
        facts["still_on"] = m.active is call and call.leg.hangups == []
        facts["hangup"] = await m.hangup(**handle, proof=voice)
        return facts

    facts = asyncio.run(scenario())
    assert facts["handle"]["account_id"] == "line@pbx.test" and facts["handle"]["conversation_id"] == "+15550001001"
    assert facts["refused"] == ["PHONE_CALL_NOT_YOURS"] * 5, facts["refused"]
    assert facts["wrong_handle"] == ["PHONE_CALL_NOT_FOUND"] * 3
    assert facts["keys"] == [{"ok": True, "accepted": "1", "via": "rfc4733", "delivery_confirmed": False}] * 2
    assert facts["still_on"] and facts["hangup"]["ok"] and facts["hangup"]["ended_locally"]
    assert facts["status_other"] == [] and facts["status_mine"] == [facts["handle"]["call_ref"]]
    line = facts["status_line"]
    assert "calls" not in line and line["on_call"] is True and "+15550001001" not in json.dumps(line)


def test_a_pressed_key_reaches_the_voice_conversation_and_no_record_of_the_call(tmp_path, no_peer):
    async def scenario():
        m = manager(tmp_path, FakeHost())
        result = await _answered_place_call(m)
        call = m.active
        mine = proof_for(call)
        call.leg.on_event(call.leg, "dtmf", {"digit": "#", "via": "rfc4733"})  # nothing else here contains "#"
        during = m.status(mine)["calls"]
        ended = await m.hangup(**result["handle"], proof=mine)
        records = [json.dumps(during), json.dumps(ended["call"]), json.dumps(m.status(mine)["calls"]),
                   (tmp_path / mgr.HISTORY_FILE).read_text(encoding="utf-8")]
        told = [json.loads(message).get("text") for message in call.peer._control_queue]
        return told, records

    told, records = asyncio.run(scenario())
    assert "[Phone line notice] The other party pressed key #." in told
    for record in records:
        assert "key pressed by the other party" in record and "#" not in record, record


def test_a_handle_of_an_ended_call_never_reaches_the_next_one(tmp_path, no_peer):
    async def scenario():
        m = manager(tmp_path, FakeHost(), dial_cooldown_seconds=0)
        first = await _answered_place_call(m)
        await m.hangup(**first["handle"], proof=proof_for(m.active))
        await asyncio.sleep(0.05)
        second = await _answered_place_call(m)  # the same task, the same number: a new physical call
        successor = m.active
        stale = first["handle"]
        same_task = {"task_id": TASK, "owner_call_id": "", "voice_call_id": ""}
        facts = {"codes": [(await m.hangup(**stale, proof=same_task))["code"],
                           (await m.dtmf("1", **stale, proof=same_task))["code"]],
                 "untouched": m.active is successor and successor.leg.hangups == [],
                 "distinct": stale["call_ref"] != second["handle"]["call_ref"],
                 "both_listed": len(m.status(same_task)["calls"])}
        await m.hangup(**second["handle"], proof=same_task)
        return facts

    facts = asyncio.run(scenario())
    assert facts["codes"] == ["PHONE_CALL_NOT_FOUND"] * 2 and facts["untouched"] and facts["distinct"], facts
    assert facts["both_listed"] == 2


def test_the_owners_live_call_controls_the_call_it_joined_and_nothing_else(tmp_path, no_peer):
    async def scenario():
        m = manager(tmp_path, FakeHost())
        result = await m.dial(number="+15550001001", purpose="p", owner_approved=True, task_id="turn-1",
                              live_call_id="owner-live")
        handle = result["handle"]
        later_turn = {"task_id": "turn-2", "owner_call_id": "owner-live", "voice_call_id": "owner-live"}
        presence_turn = {"task_id": "turn-3", "owner_call_id": "", "voice_call_id": "owner-live"}
        facts = {"presence": (await m.hangup(**handle, proof=presence_turn))["code"],
                 "owner": (await m.hangup(**handle, proof=later_turn))["ok"]}
        return facts

    facts = asyncio.run(scenario())
    assert facts == {"presence": "PHONE_CALL_NOT_YOURS", "owner": True}


def test_an_incoming_call_is_controlled_by_its_voice_turn_only(tmp_path, no_peer):
    async def scenario():
        m = manager(tmp_path, FakeHost())
        await m._incoming(FakeLeg("in", number="+15550002002"))
        await asyncio.sleep(0.1)
        call = m.active
        handle = call.handle()
        no_task = {"task_id": "", "owner_call_id": "", "voice_call_id": ""}
        facts = {"nobody": (await m.hangup(**handle, proof=no_task))["code"],
                 "voice": (await m.hangup(**handle, proof=proof_for(call)))["ok"]}
        return facts

    assert asyncio.run(scenario()) == {"nobody": "PHONE_CALL_NOT_YOURS", "voice": True}


# -- mode A outgoing: an honest request, and no dial when it is not taken --------------------------------

@pytest.mark.parametrize("code", ["presence_payload_invalid", "place_no_wake_match", "place_silent"])
def test_a_refused_outgoing_request_dials_nothing(tmp_path, no_peer, code):
    async def scenario():
        host = FakeHost(refuse=code)
        m = manager(tmp_path, host)
        result = await m.dial(number="+15550001001", purpose="SECRET-PURPOSE", brief="SECRET-BRIEF",
                              owner_approved=True, task_id=TASK)
        return host, m, result

    host, m, result = asyncio.run(scenario())
    assert result["ok"] is False and result["code"] == f"PHONE_CALL_{code.upper()}"
    assert m.provider.dialled == [] and m.active is None and no_peer == []
    event = host.opened[0]["event"]
    assert event["facts"] == [mgr.FACT_OUTGOING] and event["message"]["event_kind"] == "outgoing_call_request"
    assert event["actor"]["kind"] == "connector" and event["actor"]["origin"] == "machine"
    assert event["actor"]["authenticated"] is False and "is_bot" not in event["actor"]
    assert "SECRET" not in json.dumps(event) and "Nothing has been dialled" in event["text"]
    if code == "presence_payload_invalid":
        assert "7.11" in result["message"]


# -- the status route: exactly the asked account ----------------------------------------------------------

class _Request:
    def __init__(self, account=None):
        self.method = "GET"
        self.query_params = {} if account is None else {"account_id": account}


def _route(monkeypatch, tmp_path, live, config=None, config_error=None):
    plugin = import_plugin()
    monkeypatch.setattr(plugin, "_STATE_DIR", tmp_path)
    monkeypatch.setattr(plugin, "apply_saved_password", lambda api, ask=None: "unsupported")
    monkeypatch.setattr(plugin, "_ask", lambda op, args, timeout: live)

    def load(state_dir):
        if config_error:
            raise plugin.line_config.ConfigUnavailable(config_error)
        return config or {}
    monkeypatch.setattr(plugin.line_config, "load", load)

    def read(account=None):
        return json.loads(asyncio.run(plugin._status_route(_Request(account))).body)
    return read


RUNNING = {"ok": True, "on_call": False, "line_busy": False,
           "line": {"account": "alice@pbx.test", "registration": "registered"}}
SAVED_BOB = {"sip": {"username": "bob", "domain": "pbx.test"}}


def test_the_status_route_answers_for_the_asked_account_only(monkeypatch, tmp_path):
    read = _route(monkeypatch, tmp_path, RUNNING, config={"sip": {"username": "alice", "domain": "pbx.test"}})
    mine = read("alice@pbx.test")
    assert mine["account_id"] == "alice@pbx.test" and mine["text"] == "Registered" and mine["tone"] == "ok"
    other = read("mallory@pbx.test")
    assert other["account_id"] == "mallory@pbx.test" and other["text"] == "Not this line's account"
    assert other["line"] == {} and "alice" not in json.dumps(other)
    legacy = read()
    assert "account_id" not in legacy and legacy["connect"][0]["account_id"] == "alice@pbx.test"


def test_a_saved_account_the_line_has_not_taken_up_yet_reads_as_pending(monkeypatch, tmp_path):
    read = _route(monkeypatch, tmp_path, RUNNING, config=SAVED_BOB)
    pending = read("bob@pbx.test")
    assert pending["account_id"] == "bob@pbx.test" and pending["text"] == "Restarting with new settings"
    assert pending["line"] == {} and pending["tone"] == "warn"
    running = read("alice@pbx.test")  # the line still is alice until it restarts between calls
    assert running["account_id"] == "alice@pbx.test" and running["text"] == "Registered"
    assert running["connect"] == [] and "bob@pbx.test" not in json.dumps(running)
    assert read()["connect"][0]["account_id"] == "bob@pbx.test"


def test_unreadable_settings_do_not_hide_the_running_line(monkeypatch, tmp_path):
    read = _route(monkeypatch, tmp_path, RUNNING, config_error="settings file unreadable")
    running = read("alice@pbx.test")
    assert running["account_id"] == "alice@pbx.test" and running["line"]["registration"] == "registered"
    assert running["settings_error"]["message"] == "settings file unreadable" and running["tone"] == "warn"
    assert read()["connect"] == []
    unknown = read("bob@pbx.test")
    assert unknown["account_id"] == "bob@pbx.test" and unknown["text"] == "Settings unavailable"
    assert unknown["line"] == {}


def test_a_stopped_companion_still_names_the_saved_account(monkeypatch, tmp_path):
    read = _route(monkeypatch, tmp_path, {"ok": False, "code": "PHONE_COMPANION_UNAVAILABLE"}, config=SAVED_BOB)
    saved = read("bob@pbx.test")
    assert saved["account_id"] == "bob@pbx.test" and saved["text"] == "Line not running"
