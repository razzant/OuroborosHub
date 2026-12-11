"""Pins the companion's copy of the live call protocol to the host's own modules."""
from phone import callproto as ours


def test_constants_match_host(core):
    cp = core
    assert ours.PROTOCOL_VERSION == cp.PROTOCOL_VERSION
    assert ours.HEADER.format == "<2sBBHIIH" and ours.HEADER_SIZE == cp.HEADER_SIZE
    assert (ours.FRAME_AUDIO_IN, ours.FRAME_AUDIO_OUT) == (cp.FRAME_AUDIO_IN, cp.FRAME_AUDIO_OUT)
    assert ours.MAX_FRAME_PAYLOAD == cp.MAX_FRAME_PAYLOAD and ours.MAX_CONTROL_BYTES == cp.MAX_CONTROL_BYTES
    assert ours.PEER_MEETING == cp.PEER_MEETING
    # Compatibility, not the same universe: every control this peer sends is one the host takes, and every server
    # message it acts on is one the host sends. A newer host may add types (``video``); the peer ignores them.
    assert {"hello", "played", "context", "bye"} <= set(ours.PEER_MESSAGE_TYPES) <= set(cp.PEER_MESSAGE_TYPES)
    assert set(ours.HANDLED_SERVER_MESSAGES) <= set(cp.SERVER_MESSAGE_TYPES)
    from ouroboros.call_peers import MIN_RATE, MAX_RATE
    assert (ours.MIN_RATE, ours.MAX_RATE) == (MIN_RATE, MAX_RATE)


def test_frames_cross_decode(core):
    cp = core
    pcm = bytes(range(256)) * 3 + b"\x00\x01"
    mine = ours.encode_frame(ours.AudioFrame(ours.FRAME_AUDIO_IN, 70000, 2**32 + 5, 24000, 0, pcm))
    theirs = cp.decode_frame(mine)
    assert (theirs.kind, theirs.epoch, theirs.seq, theirs.rate, theirs.pcm) == (1, 70000 & 0xFFFF, 5, 24000, pcm)
    back = ours.decode_frame(cp.encode_frame(cp.AudioFrame(cp.FRAME_AUDIO_OUT, 3, 9, 24000, 0, pcm)))
    assert (back.kind, back.epoch, back.seq, back.pcm) == (2, 3, 9, pcm)


def test_controls_pass_the_host_door(host_doors):
    from ouroboros.gateway.call_ws import _control
    from ouroboros.gateway.call_contracts import HostCallOpenRequest, PEER_CONTROLS
    from ouroboros.gateway.schema import validate_ingress
    hello = ours.hello(24000, "Phone +15550001001")
    assert _control(ours.encode_control(hello)) == hello
    for message in ({"type": "played", "item_id": "it", "played_ms": 120},
                    {"type": "context", "text": "[Phone line notice] key 5", "source": "phone_line"},
                    {"type": "bye", "reason": "remote_hangup"}):
        assert _control(ours.encode_control(message)) == message
    report = {"type": "played", "item_id": "it", "played_ms": 120}
    wire = {**report, "played_samples": 0}
    expected = wire if "played_samples" in PEER_CONTROLS["played"].__annotations__ else report
    assert _control(ours.encode_control(wire)) == expected
    body = {"role": "meeting", "mic": True, "speaker": True, "label": "Phone +1555", "call_id": "abc"}
    assert not validate_ingress(body, HostCallOpenRequest)


def _declared_signals():
    """The place contribution's declared connector signals, read from the manifest as the host's registry does."""
    import pathlib
    import yaml
    text = (pathlib.Path(__file__).resolve().parent.parent / "SKILL.md").read_text(encoding="utf-8")
    manifest = yaml.safe_load(text.split("---")[1])
    place = next(row for row in manifest["contributes"] if row.get("provides") == "place")
    return {fact["id"] for fact in place.get("facts", ()) if isinstance(fact, dict) and fact["id"].startswith("signal.")}


def test_presence_event_shape_parses(core, tmp_path):
    # The host's own parser, with the signals the manifest declares vouched as the 7.11+ /call/open vouches them.
    from ouroboros.places import OwnerAccount, OwnerAccounts, owner_author
    from ouroboros.presence_events import parse_presence_event
    from phone.manager import ActiveCall, CallManager
    manager = CallManager(tmp_path, {"outbound": {}}, "", None)
    declared = _declared_signals()
    assert declared == {"signal.outgoing"}
    # Even an account my human confirmed in this place never makes these events theirs.
    confirmed = OwnerAccounts({"p": (OwnerAccount("+15550001001"), OwnerAccount("telephony:line"))})
    parsed = {}
    for direction in ("in", "out"):
        call = ActiveCall(direction=direction, mode="place", number="+15550001001", purpose="SECRET-PURPOSE",
                          brief="SECRET-BRIEF", task_id="task-1", account_id="line")
        event = manager._event(call)
        parsed[direction] = event_ = parse_presence_event(event, vouched_facts=declared)
        assert event_.provider == "phone" and event_.conversation_id == "+15550001001" and event_.account_id == "line"
        assert event_.actor["authenticated"] is False
        assert "SECRET" not in event_.text and "Call rules" not in event_.text
        assert not owner_author(confirmed, "p", event_.actor, event_.account_id, event_.conversation_id, event_.message)
    assert parsed["in"].facts == ("direct_message",) and parsed["in"].actor["platform_actor_id"] == "+15550001001"
    assert parsed["out"].facts == ("signal.outgoing",) and parsed["in"].conversation_key == parsed["out"].conversation_key
    out_actor = parsed["out"].actor
    assert (out_actor["kind"], out_actor["origin"]) == ("connector", "machine") and "is_bot" not in out_actor
    assert "Nothing has been dialled" in parsed["out"].text and "ringing" not in parsed["out"].text


def test_an_outgoing_request_is_refused_where_the_host_vouches_no_signal(core, tmp_path):
    # Ouroboros 7.10's /call/open vouched no connector signal: the request is refused 400 before any hub opens (the
    # line then dials nothing). Incoming calls carry only a core fact and parse there as before.
    import pytest
    from ouroboros.presence_events import PresenceEventInvalid, parse_presence_event
    from phone.manager import ActiveCall, CallManager
    manager = CallManager(tmp_path, {"outbound": {}}, "", None)
    out = manager._event(ActiveCall(direction="out", mode="place", number="+15550001001", account_id="line"))
    with pytest.raises(PresenceEventInvalid) as refused:
        parse_presence_event(out)
    assert refused.value.code == "presence_payload_invalid"
    assert parse_presence_event(manager._event(ActiveCall(direction="in", mode="place", number="+15550001001",
                                                          account_id="line"))).facts == ("direct_message",)


def test_a_caller_without_a_number_gets_a_conversation_of_their_own_call(core, tmp_path):
    from ouroboros.presence_events import parse_presence_event
    from phone.manager import ActiveCall, CallManager
    manager = CallManager(tmp_path, {"outbound": {}}, "", None)
    first, second = (ActiveCall(direction="in", mode="place", number="unknown", account_id="line") for _ in range(2))
    events = [parse_presence_event(manager._event(call)) for call in (first, second)]
    assert [e.conversation_id for e in events] == [f"call:{first.id}", f"call:{second.id}"]
    assert events[0].conversation_key != events[1].conversation_key
    for event in events:
        assert event.actor == {"kind": "anonymous", "display_name": "Caller (no number)", "authenticated": False}
        assert "remote_number" not in event.conversation


def test_the_peer_ignores_server_messages_it_does_not_act_on():
    # A newer hub's ``video`` status and the empty, non-final caption that binds an item's audio change nothing the
    # line plays or reports; an unknown type is no error.
    import json
    from phone.peer import CallPeer, HostClient

    captions = []
    peer = CallPeer(HostClient("http://127.0.0.1:9", "fake-token"), "c", label="Phone", on_caption=captions.append)
    peer._control(json.dumps({"type": "flush", "epoch": 4}))
    peer._control(json.dumps({"type": "video", "status": "paused", "kind": "screen"}))
    peer._control(json.dumps({"type": "something_newer", "x": 1}))
    peer._control(json.dumps({"type": "caption", "speaker": "ouroboros", "text": "", "final": False, "item_id": "i1"}))
    assert peer.epoch == 4 and peer.state == "" and not peer.closed
    assert [c["text"] for c in captions] == [""] and peer.take_line_frame() is None
