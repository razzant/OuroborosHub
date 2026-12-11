"""The control channel between the tools and the companion: its token, requests in flight when it closes,
and a hang-up that answers within its bound."""
import asyncio
import json
import time
import types

import pytest

from conftest import SKILL, import_plugin, run, until
from hubfake import LoopbackHubServer, ScriptedProvider, history, sip_line_config
from phone import config as cfg
from phone import control
from phone import manager as mgr
from phone.control import ControlServer, ControlUnavailable, request
from phone.daemon import Daemon, _handle
from phone.peer import HostClient
from phone.provider import ProviderError
from phone.sip_provider import SipProvider, sip_config
from sipfake import FakeNode, SDP, contact
from owncall import TASK, hangup_own, proof_for  # noqa: E402

# A longest-allowed login and validation-only domain names ending in the reserved .example suffix.
LONG_LOGIN = "u" * 64
LONG_DOMAIN = ".".join(["test-host"] + ["example"] * 16)  # 137 characters
LONGER_DOMAIN = ".".join(["test-host"] + ["example"] * 25)  # 209 characters


def test_control_channel_requires_its_token(tmp_path):
    async def scenario():
        async def handler(op, args):
            return {"ok": True, "op": op}
        server = ControlServer(tmp_path, handler)
        port = await server.start()
        good = await asyncio.to_thread(request, tmp_path, "status", {})
        endpoint = json.loads((tmp_path / "control.json").read_text())
        endpoint["token"] = "wrong"
        forged = tmp_path / "forged"
        forged.mkdir()
        (forged / "control.json").write_text(json.dumps(endpoint))
        bad = await asyncio.to_thread(request, forged, "status", {})
        mode = (tmp_path / "control.json").stat().st_mode & 0o777
        await server.stop()
        return good, bad, mode, port
    good, bad, mode, port = asyncio.run(scenario())
    assert good == {"ok": True, "op": "status"} and bad["code"] == "PHONE_CONTROL_REFUSED" and mode == 0o600
    with pytest.raises(ControlUnavailable):
        request(tmp_path, "status", {})  # the server removed its control file


# -- The control channel waits for no request --------------------------------------------------------------

def test_closing_the_control_channel_answers_requests_in_flight_and_waits_for_none(tmp_path):
    async def scenario():
        release = asyncio.Event()

        async def handler(op, args):
            await release.wait()  # a dial in admission, a hangup waiting for its BYE
            return {"ok": True}

        server = ControlServer(tmp_path, handler)
        await server.start()
        pending = asyncio.ensure_future(asyncio.to_thread(control.request, tmp_path, "dial", {}, timeout_sec=6))
        await asyncio.sleep(0.3)
        started = time.monotonic()
        try:
            try:
                await asyncio.wait_for(server.stop(), 3)
                stopped = time.monotonic() - started
            except asyncio.TimeoutError:
                stopped = None
            try:
                reply = await asyncio.wait_for(asyncio.shield(pending), 3)
            except (asyncio.TimeoutError, control.ControlUnavailable) as exc:
                reply = repr(exc)
        finally:
            release.set()
            try:
                await asyncio.wait_for(pending, 7)
            except Exception:
                pass
        return stopped, reply, (tmp_path / control.CONTROL_FILE).exists()

    stopped, reply, file_left = run(scenario())
    assert stopped is not None and stopped < 1.5, stopped
    assert isinstance(reply, dict) and reply.get("code") == "PHONE_LINE_STOPPING", reply
    assert not file_left


# -- Bounded hang-ups --------------------------------------------------------------------------------------

def test_phone_hangup_answers_ok_when_the_bye_is_never_answered(tmp_path, monkeypatch):
    plugin = import_plugin()
    monkeypatch.setattr(plugin, "_STATE_DIR", tmp_path)

    async def scenario():
        node = await FakeNode.start()
        hub = await LoopbackHubServer().start()
        cfg.save(tmp_path, sip_line_config(node))
        daemon = Daemon(tmp_path, HostClient(hub.url, "tok"), "")
        runner = asyncio.ensure_future(daemon.run())
        facts = {}
        try:
            assert await until(lambda: (tmp_path / control.CONTROL_FILE).exists(), 3)
            m = daemon.manager
            m.policy.limits.dial_cooldown_seconds = 0
            dial = asyncio.ensure_future(m.dial(number="+15550001001", purpose="p", owner_approved=True, task_id=TASK,
                                                live_call_id="live-1"))
            invite, addr = await node.expect("INVITE")
            node.reply(invite, addr, 200, to_tag="r1", extra=contact(node), body=SDP)
            await node.expect("ACK")
            assert (await dial)["ok"] is True
            assert await until(lambda: hub.active_peers, 3)
            started = time.monotonic()
            handle = m.active.handle()  # the tool, named by the handle, from the task that placed the call
            ctx = types.SimpleNamespace(task_id=TASK, task_metadata={})
            text = await asyncio.to_thread(lambda: plugin.phone_hangup(ctx, **handle))  # its own control timeout
            facts["seconds"] = time.monotonic() - started
            facts["text"] = text
            facts["active"] = m.active
            facts["bye_in_flight"] = any(tx.method == "BYE" for tx in m.provider.ua._client_tx.values())
            facts["rows"] = [row["end_reason"] for row in history(tmp_path)]
            facts["left"] = not hub.active_peers
            bye, baddr = await node.expect("BYE")
            node.reply(bye, baddr, 200)  # answered at last: the line stops at once
        finally:
            daemon._stop.set()
            await asyncio.wait_for(runner, 10)
            await hub.stop()
            node.close()
        return facts

    facts = run(scenario())
    assert facts["text"].startswith("{") and json.loads(facts["text"])["ok"] is True, facts["text"][:200]
    assert facts["seconds"] < plugin.CONTROL_TIMEOUT_SEC - 5, facts["seconds"]
    assert facts["active"] is None and facts["rows"] == ["agent_hangup"] and facts["left"]
    assert facts["bye_in_flight"]  # the BYE goes on in the background, to its own timer
    readme = " ".join((SKILL / "README.md").read_text(encoding="utf-8").split())
    assert f"`phone_hangup` waits up to {mgr.HANGUP_WAIT_SECONDS:g} s" in readme


# -- A long handle -----------------------------------------------------------------------------------------

def _prior_handle(args):
    """What the companion's dispatch did to a handle before this release: it cut every field at 200 characters."""
    return {key: str(args.get(key) or "").strip()[:200] for key in ("account_id", "conversation_id", "call_ref")}


def line_config(login=LONG_LOGIN, domain=LONG_DOMAIN):
    return cfg._merge(cfg.DEFAULTS, {"sip": {"registrar": "pbx.example", "domain": domain, "username": login,
                                                     "register": False},
                                        "outbound": {"allowed_prefixes": ["+1555"]}, "inbound": {"policy": "all"}})


def test_the_settings_bound_the_two_parts_of_an_account_id():
    """``<login>@<domain>``: the login may be 64 characters and the domain 200, so an account_id the line can really
    have is longer than 200; a longer login or domain is refused as settings."""
    config = line_config()
    cfg.validate(config)
    sip = sip_config(config, "secret")
    assert (sip.username, sip.aor_domain) == (LONG_LOGIN, LONG_DOMAIN)
    provider = SipProvider(line_config(), "secret", lambda leg: None, lambda status: None)
    account = provider.account_id()
    assert account == f"{LONG_LOGIN}@{LONG_DOMAIN}" and len(account) == 202
    for too_long in (line_config(login=LONG_LOGIN + "u"), line_config(domain=LONGER_DOMAIN)):
        with pytest.raises(ValueError):
            cfg.validate(too_long)  # the settings form refuses either value
        with pytest.raises(ProviderError) as refused:
            sip_config(too_long, "secret")  # and the line does not start with it
        assert refused.value.code == "not_configured"


def test_a_handle_with_a_long_allowed_account_id_reaches_its_call_whole(tmp_path):
    """account_id is ``<login>@<domain>`` (up to 64 and 200 characters), so a permitted handle is longer than 200.
    Through the real control channel and Daemon.handle the manager gets it whole and compares it exactly; the copy
    the earlier truncating dispatch would have made names no call."""

    async def scenario():
        hub = await LoopbackHubServer().start()
        provider = ScriptedProvider()
        line = SipProvider(line_config(), "secret", lambda leg: None, lambda status: None)
        provider.account_id = line.account_id  # what SipProvider.account_id() returns for settings the line accepts
        config = line_config()
        m = mgr.CallManager(tmp_path, config, "tok", HostClient(hub.url, "tok"), provider=provider)
        m.policy.limits.dial_cooldown_seconds = 0
        # The companion's dispatch over this manager, served on the real control channel.
        daemon = Daemon.__new__(Daemon)
        daemon.manager = m
        control_dir = tmp_path / "control"
        server = ControlServer(control_dir, daemon.handle)
        await server.start()
        try:
            result = await m.dial(number="+15550001001", purpose="p", owner_approved=True, task_id=TASK)
            assert result["ok"] is True
            leg = provider.legs[0]
            leg.state = "answered"
            leg.on_event(leg, "answered", {})
            call = m.active
            handle = call.handle()
            assert handle["account_id"] == line.account_id() and len(handle["account_id"]) == 202
            proof = proof_for(call)
            whole = {**handle, "proof": proof}
            cut = _prior_handle(whole)  # the same request, as the truncating dispatch passed it on
            assert len(cut["account_id"]) == 200 and cut["account_id"] != handle["account_id"]
            assert _handle(whole) == handle  # the companion's dispatch now passes the handle on as issued
            refused = await asyncio.to_thread(request, control_dir, "hangup", cut)
            digits = await asyncio.to_thread(request, control_dir, "dtmf", {**whole, "digits": "1"})
            hung_up = await asyncio.to_thread(request, control_dir, "hangup", whole)
            for _ in range(100):
                if m.active is None and not hub.active_peers:
                    break
                await asyncio.sleep(0.02)
            return refused, digits, hung_up, leg, call
        finally:
            await server.stop()
            await m.stop()
            await hub.stop()

    refused, digits, hung_up, leg, call = asyncio.run(scenario())
    assert refused["ok"] is False and refused["code"] == "PHONE_CALL_NOT_FOUND"
    assert digits["ok"] is True, digits
    assert hung_up["ok"] is True, hung_up
    assert leg.hangups == ["agent_hangup"] and call.peer.closed
