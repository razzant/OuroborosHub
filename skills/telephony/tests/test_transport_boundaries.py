"""Protocol boundaries of the line, checked in process: no socket is opened, no name is looked up and nothing leaves
the process.

The user agent is built without ``start()``; its UDP transport is a recorder, an RTP endpoint has no socket, and the
resolver is a stub answering a documentation address. Messages are ordinary SIP and SDP of a UDP/IPv4/G.711 line:
credentials are made and copied only for the exact registrar or proxy endpoint, what needs TLS, SRTP or another
transport is refused instead of sent as plain UDP/RTP, an offer's other media sections are rejected in place, a media
host name is resolved to one IPv4 address, dialogs and early answers belong to their own dialog, and an ended call's
guard expires."""
import asyncio
import time

import pytest

from phone import digest, sdp, sip_ua
from phone.provider import ProviderError
from phone.rtp import RtpEndpoint, parse_packet
from phone.sip_provider import SipLeg
from phone.sip_message import SipMessage, SipParseError, parse as parse_sip, response_to

REGISTRAR = "198.51.100.10"
REGISTRAR_2 = "198.51.100.11"   # a second DNS answer of the registrar's name
FAR_END = "203.0.113.7"
MEDIA_IP = "192.0.2.80"

AUDIO = ("v=0\r\no=- 1 1 IN IP4 198.51.100.20\r\ns=-\r\nc=IN IP4 198.51.100.20\r\nt=0 0\r\n"
         "m=audio 40000 RTP/AVP 0 101\r\na=rtpmap:0 PCMU/8000\r\na=rtpmap:101 telephone-event/8000\r\n"
         "a=sendrecv\r\n")


def audio(*, address="198.51.100.20", port=40000) -> bytes:
    return AUDIO.replace("c=IN IP4 198.51.100.20", f"c=IN IP4 {address}").replace("40000", str(port)).encode()


class _Recorder:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((parse_sip(data), addr))

    def is_closing(self):
        return False


def _ua(**config) -> sip_ua.SipUA:
    ua = sip_ua.SipUA(sip_ua.SipConfig(registrar=REGISTRAR, username="line", password="secret", **config))
    ua.registrar_addr = (REGISTRAR, 5060)
    ua.local_host, ua.local_port = "192.0.2.5", 5070
    ua._trusted_ips = {REGISTRAR}
    ua._udp = type("Udp", (), {"transport": _Recorder()})()
    return ua


def _stub_resolver(ua, table, calls=None):
    async def resolve_all(host, port):
        if calls is not None:
            calls.append(host)
        if host in table:
            return list(table[host])
        raise sip_ua.SipError("dns_failed", f"cannot resolve {host}")
    ua._resolve_all = resolve_all


def _sent(ua):
    return ua._udp.transport.sent


def _challenge(nonce="n1") -> digest.Challenge:
    return digest.Challenge(realm="line", nonce=nonce, qop=("auth",))


def _call(ua, *, direction="out", remote_tag="far1") -> sip_ua.SipCall:
    call = sip_ua.SipCall(ua, direction, "100")
    call.dialog = sip_ua.Dialog("cid-1@192.0.2.5", "ours1", remote_tag=remote_tag, local_uri="<sip:line@line>",
                                remote_uri="<sip:100@line>", remote_target=f"sip:100@{FAR_END}:5060")
    ua._calls[call.id] = call
    return call


def _dialling(ua) -> sip_ua.SipCall:
    """An outgoing call whose INVITE went to the registrar and rings, with a socketless RTP endpoint."""
    call = sip_ua.SipCall(ua, "out", "100")
    call.dialog = sip_ua.Dialog("cid-2@192.0.2.5", "ours2", local_uri="<sip:line@line>",
                                remote_uri="<sip:100@line>")
    call.invite = SipMessage(method="INVITE", uri="sip:100@line", headers=[
        ("Via", "SIP/2.0/UDP 192.0.2.5:5070;branch=z9hG4bKinv2"), ("From", "<sip:line@line>;tag=ours2"),
        ("To", "<sip:100@line>"), ("Call-ID", "cid-2@192.0.2.5"), ("CSeq", "1 INVITE")])
    call.invite_dest = (REGISTRAR, 5060)
    call._sent_invites[1] = (call.invite, call.invite_dest)
    call.rtp = RtpEndpoint(lambda packet: None)
    call.state = "ringing"
    ua._calls[call.id] = call
    return call


def _reply(call, status, tag, body=b""):
    return response_to(call.invite, status, to_tag=tag, body=body,
                       extra=[("Contact", f"<sip:100@{REGISTRAR}:5060>")])


def run(coro):
    return asyncio.run(coro)


# -- SDP: plain RTP, IP literals or an IPv4 host name, other sections rejected in place ------------------------------

def test_the_ordinary_g711_offer_is_answered_with_one_stream():
    media = sdp.parse(AUDIO)
    assert (media.address, media.port, media.index, len(media.sections)) == ("198.51.100.20", 40000, 0, 1)
    answer = sdp.SessionDescription("192.0.2.5", 20000).answer(sdp.negotiate(media))
    assert [line for line in answer.split("\r\n") if line.startswith("m=")] == ["m=audio 20000 RTP/AVP 0 101"]


def test_a_video_section_before_the_audio_is_rejected_in_place_and_lends_it_nothing():
    offer = AUDIO.replace("m=audio", "m=video 41000 RTP/AVP 96\r\nc=IN IP4 198.51.100.99\r\na=sendonly\r\n"
                                     "a=rtpmap:96 H264/90000\r\nm=audio")
    media = sdp.parse(offer)
    assert (media.address, media.direction, media.index) == ("198.51.100.20", "sendrecv", 1)
    answer = sdp.SessionDescription("192.0.2.5", 20000).answer(sdp.negotiate(media))
    m_lines = [line for line in answer.split("\r\n") if line.startswith("m=")]
    assert m_lines == ["m=video 0 RTP/AVP 96", "m=audio 20000 RTP/AVP 0 101"]


def test_a_secure_audio_profile_is_never_taken_as_plain_rtp():
    with pytest.raises(sdp.SdpError):
        sdp.parse(AUDIO.replace("RTP/AVP", "RTP/SAVP"))
    both = AUDIO.replace("m=audio 40000 RTP/AVP", "m=audio 40002 RTP/SAVP 0\r\nm=audio 40000 RTP/AVP")
    media = sdp.parse(both)
    assert (media.port, media.index) == (40000, 1)
    answer = sdp.SessionDescription("192.0.2.5", 20000).answer(sdp.negotiate(media))
    assert [line for line in answer.split("\r\n") if line.startswith("m=")] == [
        "m=audio 0 RTP/SAVP 0", "m=audio 20000 RTP/AVP 0 101"]


def test_an_ipv4_media_host_name_still_parses_and_is_left_for_resolution():
    media = sdp.parse(audio(address="Media.Example.NET.").decode())
    assert media.address == "media.example.net" and not sdp.is_ip_literal(media.address)
    assert sdp.is_ip_literal(sdp.parse(AUDIO).address)


@pytest.mark.parametrize("connection", ["IN IP4 239.1.2.3", "IN IP4 2001:db8::1", "IN IP6 198.51.100.20",
                                        "IN IP6 media.example.net"])
def test_a_media_address_of_another_kind_is_refused(connection):
    with pytest.raises(sdp.SdpError):
        sdp.parse(AUDIO.replace("c=IN IP4 198.51.100.20", f"c={connection}"))


# -- SIP: credentials only for the exact registrar or proxy endpoint ---------------------------------------------

def test_the_authentication_endpoints_are_the_registrar_answers_with_its_port():
    async def scenario():
        ua = _ua(trusted_sources=("198.51.100.50",))
        ua.config.registrar = "pbx.example.net"
        _stub_resolver(ua, {"pbx.example.net": [REGISTRAR, REGISTRAR_2], "198.51.100.50": ["198.51.100.50"]})
        await ua.refresh_trust()
        assert ua._is_authority((REGISTRAR, 5060)) and ua._is_authority((REGISTRAR_2, 5060))
        assert not ua._is_authority((REGISTRAR, 5070))            # another port of the same host
        assert not ua._is_authority(("198.51.100.50", 5060))      # a trusted source is no authority
        assert ua._trusted_source(("198.51.100.50", 5060))
        assert not ua._is_authority((FAR_END, 5060)) and not ua._is_authority(None)
    run(scenario())


def test_provider_dns_refresh_changes_new_routes_but_not_existing_transactions():
    async def scenario():
        ua = _ua(outbound_proxy="proxy.example.net:5080", trusted_sources=("peer.example.net", "10.0.0.0/8"))
        ua.config.registrar = "pbx.example.net"
        table = {"pbx.example.net": [REGISTRAR], "proxy.example.net": [MEDIA_IP], "peer.example.net": [FAR_END]}
        _stub_resolver(ua, table)
        await ua.refresh_trust()
        tx = sip_ua.ClientTransaction(ua, ua._register_request(300), ua._out_dest())
        assert tx.dest == (MEDIA_IP, 5080)
        table.clear()
        await ua.refresh_trust()
        assert ua._out_dest() == tx.dest  # last good answers of the same names survive a temporary DNS failure
        assert ua._trusted_source((REGISTRAR, 5060)) and ua._trusted_source(("10.0.0.1", 5060))
        table.update({"pbx.example.net": [REGISTRAR_2], "proxy.example.net": ["192.0.2.81"],
                      "peer.example.net": [FAR_END]})
        await ua.refresh_trust()
        assert ua._out_dest() == ("192.0.2.81", 5080) and ua.registrar_addr == (REGISTRAR_2, 5060)
        assert tx.dest == (MEDIA_IP, 5080) and not ua._is_authority(tx.dest)
        assert not ua._trusted_source((REGISTRAR, 5060)) and ua._trusted_source((REGISTRAR_2, 5060))
        assert ua._trusted_source((FAR_END, 5060)) and not ua._is_authority((FAR_END, 5060))
    run(scenario())


def test_a_challenge_from_the_registrar_is_answered_for_the_registrar():
    async def scenario():
        ua = _ua()
        ua._authority_endpoints = {(REGISTRAR, 5060)}
        request = SipMessage(method="REGISTER", uri="sip:line", headers=[
            ("Via", "SIP/2.0/UDP 192.0.2.5:5070;branch=z9hG4bKreg1"), ("CSeq", "1 REGISTER")])
        tx = sip_ua.ClientTransaction(ua, request, (REGISTRAR, 5060))
        tx.final_source = (REGISTRAR, 5060)
        assert ua._challenge_usable(tx)
        tx.final_source = (REGISTRAR, 5099)   # not one of the registrar's endpoints
        assert not ua._challenge_usable(tx)
        challenges = {"Authorization": _challenge()}
        assert ua._authorize(request, challenges, (REGISTRAR, 5060))
        assert request.get("Authorization").startswith("Digest ")
        ua._release_nonces(challenges)
        assert not ua._nc_holds
    run(scenario())


def test_an_ack_copies_the_invite_credentials_only_to_the_endpoint_that_invite_went_to():
    async def scenario():
        ua = _ua()
        ua._authority_endpoints = {(REGISTRAR, 5060), (REGISTRAR_2, 5060)}
        call = _call(ua)
        invite = SipMessage(method="INVITE", uri="sip:100@line", headers=[("Proxy-Authorization", "Digest x")])
        call._sent_invites[1] = (invite, (REGISTRAR, 5060))
        assert ua._build_2xx_ack(call, 1, (REGISTRAR, 5060)).get("Proxy-Authorization") == "Digest x"
        assert ua._build_2xx_ack(call, 1, (REGISTRAR_2, 5060)).get("Proxy-Authorization") == ""
        assert ua._build_2xx_ack(call, 1, (FAR_END, 5060)).get("Proxy-Authorization") == ""
    run(scenario())


def test_in_dialog_auth_retry_keeps_the_request_route_during_a_target_refresh():
    async def scenario():
        ua = _ua(outbound_proxy="proxy.example.net:5060")
        ua.proxy_addr = (REGISTRAR, 5060)
        call = _call(ua)
        call.dialog.route_set = [f"<sip:{REGISTRAR};lr>"]
        seen = []

        def send(request, dest):
            seen.append((request, dest))
            tx = ua._client_tx[(request.top_via.branch, "INFO")]
            if len(seen) == 1:
                call.dialog.remote_target = "sip:100@203.0.113.8:5060"  # the dialog received a target refresh
                reply = response_to(request, 407, extra=[("Proxy-Authenticate", 'Digest realm="line", nonce="n1"')])
            else:
                reply = response_to(request, 200)
            tx.receive(reply, dest)

        ua._send = send
        reply = await ua._in_dialog_request(call, "INFO")
        assert reply.status == 200 and len(seen) == 2
        (first, first_dest), (retry, retry_dest) = seen
        assert first.uri == retry.uri and first.get_all("Route") == retry.get_all("Route")
        assert first_dest == retry_dest == (REGISTRAR, 5060)
        assert first.cseq[0] + 1 == retry.cseq[0] and first.top_via.branch != retry.top_via.branch
    run(scenario())


def test_nonce_counts_stay_bounded_and_keep_those_of_a_running_exchange():
    async def scenario():
        ua = _ua()
        dest = (REGISTRAR, 5060)
        running = {"Authorization": _challenge("held")}
        ua._authorize(SipMessage(method="REGISTER", uri="sip:line"), running, dest)
        for index in range(sip_ua.MAX_NONCE_COUNTS + 8):
            challenges = {"Authorization": _challenge(f"n{index}")}
            ua._authorize(SipMessage(method="REGISTER", uri="sip:line"), challenges, dest)
            ua._release_nonces(challenges)
        held = (dest, "Authorization", "line", "held")
        assert len(ua._nc) == sip_ua.MAX_NONCE_COUNTS and ua._nc[held] == 1
        assert (dest, "Authorization", "line", f"n{sip_ua.MAX_NONCE_COUNTS + 7}") in ua._nc
        request = SipMessage(method="REGISTER", uri="sip:line")
        ua._authorize(request, running, dest)
        assert ua._nc[held] == 2 and "nc=00000002" in request.get("Authorization")
        ua._release_nonces(running)
    run(scenario())


# -- SIP: transport that cannot be given is refused ---------------------------------------------------------------

def test_routing_that_needs_another_transport_is_refused():
    ua = _ua()
    ua._check_routing(f"sip:100@{FAR_END}", [])
    ua._check_routing(f"sip:100@{FAR_END};transport=udp", [])
    with pytest.raises(SipParseError):
        ua._check_routing(f"sips:100@{FAR_END}", [])
    with pytest.raises(SipParseError):
        ua._check_routing(f"sip:100@{FAR_END};transport=tcp", [])
    with pytest.raises(SipParseError):
        ua._check_routing(f"sip:100@{FAR_END}", ["<sips:proxy.example.net;lr>"])
    # Only the next hop's transport is ours to use: a later route, or a target behind a route, is the proxy's.
    ua._check_routing(f"sip:100@{FAR_END};transport=tcp", ["<sip:198.51.100.11;lr>", "<sip:x.example.net;lr;transport=tcp>"])
    with pytest.raises(SipParseError):
        ua._check_routing(f"sip:100@{FAR_END}", ["<sip:198.51.100.11;lr;transport=tls>"])


def test_an_incoming_invite_for_sips_is_answered_416_and_starts_no_call():
    async def scenario():
        ua = _ua()
        invite = parse_sip((
            "INVITE sips:line@192.0.2.5:5070 SIP/2.0\r\nVia: SIP/2.0/UDP 198.51.100.10:5060;branch=z9hG4bKa1\r\n"
            "From: <sip:100@line>;tag=f1\r\nTo: <sips:line@192.0.2.5>\r\nCall-ID: in-1\r\nCSeq: 1 INVITE\r\n"
            "Contact: <sip:100@198.51.100.10:5060>\r\nContent-Length: 0\r\n\r\n").encode())
        ua._incoming_invite(invite, (REGISTRAR, 5060))
        assert [m.status for m, _ in _sent(ua)] == [416] and not ua._calls
    run(scenario())


# -- dialogs: requests and early answers belong to their own dialog -----------------------------------------------

def _in_dialog(method, *, from_tag, to_tag="ours1"):
    from_header = "<sip:100@line>" + (f";tag={from_tag}" if from_tag else "")
    return parse_sip((
        f"{method} sip:line@192.0.2.5:5070 SIP/2.0\r\nVia: SIP/2.0/UDP {REGISTRAR}:5060;branch=z9hG4bKb{from_tag}\r\n"
        f"From: {from_header}\r\nTo: <sip:line@line>;tag={to_tag}\r\nCall-ID: cid-1@192.0.2.5\r\n"
        f"CSeq: 5 {method}\r\nContent-Length: 0\r\n\r\n").encode())


def test_an_in_dialog_request_is_classified_by_both_tags_of_the_dialog():
    async def scenario():
        ua = _ua()
        call = _call(ua)
        assert ua._find_call(_in_dialog("BYE", from_tag="far1")) is call
        assert ua._find_call(_in_dialog("BYE", from_tag="fork2")) is None
        assert ua._find_call(_in_dialog("BYE", from_tag="far1", to_tag="other")) is None
        assert ua._find_call(_in_dialog("BYE", from_tag="")) is None
        tagless = _in_dialog("BYE", from_tag="far1")
        tagless.set("To", "<sip:line@line>")
        assert ua._find_call(tagless) is None
    run(scenario())


def test_a_cancel_is_matched_to_its_invite_transaction():
    async def scenario():
        ua = _ua()
        invite = parse_sip((
            "INVITE sip:line@192.0.2.5:5070 SIP/2.0\r\nVia: SIP/2.0/UDP 198.51.100.10:5060;branch=z9hG4bKc1\r\n"
            "From: <sip:100@line>;tag=f1\r\nTo: <sip:line@line>\r\nCall-ID: in-2\r\nCSeq: 7 INVITE\r\n"
            "Content-Length: 0\r\n\r\n").encode())
        call = _call(ua, direction="in", remote_tag="f1")
        call._incoming_invite, call._incoming_addr = invite, (REGISTRAR, 5060)
        cancel = parse_sip(invite.encode().replace(b"INVITE sip", b"CANCEL sip").replace(b"7 INVITE", b"7 CANCEL"))
        assert ua._cancel_target(cancel, (REGISTRAR, 5060)) is call
        assert ua._cancel_target(cancel, (REGISTRAR, 5061)) is None
        other = parse_sip(cancel.encode().replace(b"Call-ID: in-2", b"Call-ID: in-3"))
        assert ua._cancel_target(other, (REGISTRAR, 5060)) is None
    run(scenario())


def test_an_answer_without_sdp_takes_the_early_sdp_of_its_own_dialog_only():
    async def scenario():
        ua = _ua()
        call = _dialling(ua)
        ua._invite_provisional(call, _reply(call, 183, "r1", audio(port=40000)))
        ua._invite_provisional(call, _reply(call, 183, "r2", audio(address="198.51.100.30", port=40002)))
        assert call.rtp.remote == ("198.51.100.30", 40002) and call._early_key == (1, "r2")
        call.rtp._followed = call.rtp.remote = ("198.51.100.31", 40100)   # r2's media was followed
        await ua._invite_answered(call, _reply(call, 200, "r1"))
        assert call.state == "answered" and call._early_key == (1, "r1")
        assert call.negotiated.remote == call.rtp.remote == ("198.51.100.20", 40000) and call.rtp._followed is None
        ack, addr = _sent(ua)[-1]
        assert ack.method == "ACK" and addr == (REGISTRAR, 5060)
        for task in list(ua._bg_tasks):
            task.cancel()
    run(scenario())


def test_an_answer_with_its_own_sdp_is_pinned_to_it_and_starts_two_way():
    async def scenario():
        ua = _ua()
        call = _dialling(ua)
        ua._invite_provisional(call, _reply(call, 183, "r1", audio(port=40000).replace(b"sendrecv", b"sendonly")))
        assert call.on_hold
        await ua._invite_answered(call, _reply(call, 200, "r2", audio(address="198.51.100.40", port=40004)))
        assert call.state == "answered" and not call.on_hold
        assert call.rtp.remote == ("198.51.100.40", 40004) and call.negotiated.direction == "sendrecv"
    run(scenario())


def test_a_fork_with_the_same_sdp_address_starts_with_its_own_empty_media_state():
    async def scenario():
        ua = _ua()
        call = _dialling(ua)
        ua._invite_provisional(call, _reply(call, 183, "r1", audio()), (FAR_END, 5060))
        call.jitter.put(0, bytes(320))
        call.rtp._followed = call.rtp.remote = (FAR_END, 41000)  # normal NAT-follow state on the first dialog
        ua._invite_provisional(call, _reply(call, 183, "r2", audio()), (REGISTRAR, 5060))
        assert call._early_key == (1, "r2")
        assert call.rtp.remote == ("198.51.100.20", 40000) and call.rtp._followed is None
        assert len(call.jitter) == 0 and not call._media_source_ok((FAR_END, 41000))
    run(scenario())


@pytest.mark.parametrize("direction,expects_inbound", [(b"sendonly", True), (b"inactive", False)])
def test_an_answer_without_sdp_preserves_its_early_dialog_direction(direction, expects_inbound):
    async def scenario():
        ua = _ua()
        call = _dialling(ua)
        ua._invite_provisional(call, _reply(call, 183, "r1", audio().replace(b"sendrecv", direction)))
        await ua._invite_answered(call, _reply(call, 200, "r1"))
        leg = SipLeg(call)
        assert call.state == "answered" and call.negotiated.direction == direction.decode()
        assert leg.on_hold and leg.write_frame(bytes(320)) is False
        assert leg.inbound_media_since() == (0.0 if expects_inbound else None)
    run(scenario())


def test_an_early_sdp_of_a_challenged_invite_is_not_this_invites():
    async def scenario():
        ua = _ua()
        call = _dialling(ua)
        earlier = response_to(call.invite, 183, to_tag="r1", body=audio())
        call.invite = SipMessage(method="INVITE", uri="sip:100@line", headers=[
            (name, value.replace("1 INVITE", "2 INVITE")) for name, value in call.invite.headers])
        ua._invite_provisional(call, earlier)
        assert call.negotiated is None and not call._early_sdp
    run(scenario())


def test_a_final_answer_without_sdp_does_not_resume_a_zero_address_hold():
    async def scenario():
        ua = _ua()
        call = _dialling(ua)
        ua._invite_provisional(call, _reply(call, 183, "r1", audio()))
        ua._invite_provisional(call, _reply(call, 183, "r1", audio(address="0.0.0.0")))
        assert call.on_hold and call.rtp.remote is None

        async def finish_bad_answer(call, reason=""):
            call._finish(reason)

        ua._bye_after_race = finish_bad_answer
        await ua._invite_answered(call, _reply(call, 200, "r1"))
        assert call.state == "ended" and call.end_reason == "bad_sdp" and call.rtp.remote is None
    run(scenario())


# -- a media host name is resolved to one IPv4 address before media goes there ------------------------------------

def test_a_media_host_name_in_the_answer_is_resolved_and_pinned_numeric():
    async def scenario():
        ua = _ua()
        _stub_resolver(ua, {"media.example.net": [MEDIA_IP]})
        call = _dialling(ua)
        await ua._invite_answered(call, _reply(call, 200, "r1", audio(address="media.example.net", port=40006)))
        assert call.state == "answered"
        assert call.negotiated.remote == call.rtp.remote == (MEDIA_IP, 40006)
    run(scenario())


def test_an_unresolved_media_host_name_is_a_typed_refusal_and_sends_nothing():
    async def scenario():
        ua = _ua()
        _stub_resolver(ua, {})
        call = _dialling(ua)
        body = audio(address="media.example.net")
        with pytest.raises(sip_ua.MediaHostUnresolved):
            call._apply_remote_sdp(body, answer_to_offer=False)
        with pytest.raises(sip_ua.MediaHostUnresolved):
            await call._resolve_media_host(body)
        assert call.negotiated is None and call.rtp.remote is None
    run(scenario())


def test_an_early_media_host_resolved_after_the_answer_changes_nothing():
    async def scenario():
        ua = _ua()
        gate = asyncio.Event()

        async def slow_resolve_all(host, port):
            if host != "media.example.net":
                return [host]   # the signalling route is a literal: only the media host waits
            await gate.wait()
            return [MEDIA_IP]
        ua._resolve_all = slow_resolve_all
        call = _dialling(ua)
        ua._invite_provisional(call, _reply(call, 183, "r1", audio(address="media.example.net")))
        await asyncio.sleep(0)
        await ua._invite_answered(call, _reply(call, 200, "r1", audio(port=40008)))
        gate.set()
        for _ in range(5):
            await asyncio.sleep(0)
        assert call.state == "answered" and call.rtp.remote == ("198.51.100.20", 40008)
        assert "media.example.net" not in call._media_hosts
        for task in list(ua._bg_tasks):
            task.cancel()
    run(scenario())


# -- negotiated media epochs and local transport outcomes -----------------------------------------------


class _MediaRecorder(_Recorder):
    reject_send = False

    def sendto(self, data, addr):
        if self.reject_send:
            raise OSError("fixture transport unavailable")
        self.sent.append((parse_packet(data), addr))


def test_pcm_is_credited_only_when_submitted_through_sip_leg():
    async def scenario():
        call = _dialling(_ua())
        call._apply_remote_sdp(audio(), answer_to_offer=False)
        call.state = "answered"
        leg, pcm = SipLeg(call), bytes(320)
        seq, timestamp = call.rtp.sequence, call.rtp.timestamp
        assert leg.write_frame(pcm) is False  # no transport
        transport = call.rtp.transport = _MediaRecorder()
        transport.reject_send = True
        assert leg.write_frame(pcm) is False and call.stats["tx_frames"] == 0
        assert (call.rtp.sequence, call.rtp.timestamp) == (seq, timestamp)
        transport.reject_send = False
        assert leg.write_frame(pcm) is True and call.stats["tx_frames"] == 1
        packet, _ = transport.sent[-1]
        assert packet.marker and (packet.sequence, packet.timestamp) == (seq, timestamp)
        assert await leg.send_dtmf("1") == "rfc4733"
        assert leg.write_frame(pcm) is False and call.stats["tx_frames"] == 1
        assert transport.sent[-1][0].payload_type == 101
    run(scenario())


def test_hold_and_resume_restarts_the_expected_inbound_interval():
    async def scenario():
        call = _dialling(_ua())
        call._apply_remote_sdp(audio(), answer_to_offer=False)
        call.answered_at, call.state = time.monotonic(), "answered"
        leg = SipLeg(call)
        assert leg.inbound_media_since() == 0.0
        call.rtp.last_received = call.answered_at
        call.jitter.put(0, bytes(320))
        call._apply_remote_sdp(audio().replace(b"sendrecv", b"recvonly"), answer_to_offer=False)
        assert leg.inbound_media_since() is None and not call.rtp.receive_enabled
        assert leg.last_media_at() == 0.0 and len(call.jitter) == 0
        call._apply_remote_sdp(audio(address="0.0.0.0"), answer_to_offer=False)
        assert leg.inbound_media_since() is None and call.rtp.remote is None
        before_resume = time.monotonic()
        call._apply_remote_sdp(audio(), answer_to_offer=False)
        assert before_resume <= leg.inbound_media_since() <= time.monotonic() and call.rtp.receive_enabled
        resumed = leg.inbound_media_since()
        call._apply_remote_sdp(audio(), answer_to_offer=False)
        assert leg.inbound_media_since() == resumed  # repeated SDP does not erase the running timer
    run(scenario())


def test_sip_info_stops_at_a_rejected_digit_and_reports_confirmed_count():
    async def scenario():
        ua = _ua()
        call = _call(ua)
        call.state = "answered"
        seen = []

        async def request(call, method, **kwargs):
            seen.append(kwargs["body"])
            return SipMessage(status=200 if len(seen) == 1 else 415)

        ua._in_dialog_request = request
        leg = SipLeg(call)
        with pytest.raises(ProviderError) as error:
            await leg.send_dtmf("123")
        assert error.value.code == "dtmf_rejected" and len(seen) == 2
        assert leg.facts()["dtmf_info_confirmed"] == 1 and leg.facts()["dtmf_info_rejected"] == 1
    run(scenario())


def test_a_locally_closed_leg_distinguishes_an_unconfirmed_bye():
    async def scenario():
        ua = _ua()
        call = _call(ua, direction="in")
        call.state = "answered"

        async def request(call, method):
            assert method == "BYE"
            raise sip_ua.SipError("timeout", status=408)

        ua._in_dialog_request = request
        leg = SipLeg(call)
        await leg.hangup()
        assert leg.state == "ended" and leg.facts()["bye_outcome"] == "unconfirmed"
        assert "bye_status" not in leg.facts()
    run(scenario())


# -- an ended call's guard expires -----------------------------------------------------------------------------------

def test_a_late_2xx_after_the_guard_belongs_to_no_call():
    async def scenario():
        ua = _ua()
        call = _call(ua)
        ua._calls.clear()
        call.invite = SipMessage(method="INVITE", uri="sip:100@line")
        ua._ended[call.dialog.call_id] = (call, time.monotonic() - sip_ua.LATE_2XX_GUARD_SECONDS - 1)
        ok = parse_sip((
            f"SIP/2.0 200 OK\r\nVia: SIP/2.0/UDP 192.0.2.5:5070;branch=z9hG4bKgone\r\n"
            f"From: <sip:line@line>;tag=ours1\r\nTo: <sip:100@line>;tag=far9\r\nCall-ID: cid-1@192.0.2.5\r\n"
            f"CSeq: 1 INVITE\r\nContact: <sip:100@{REGISTRAR}:5060>\r\nContent-Length: 0\r\n\r\n").encode())
        ua._response(ok, (REGISTRAR, 5060))
        assert not _sent(ua) and call.dialog.call_id not in ua._ended and not call._stray_tags
    run(scenario())
