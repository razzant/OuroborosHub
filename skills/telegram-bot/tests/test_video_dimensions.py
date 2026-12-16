"""Video dimensions at the registered send tool and offline transport boundary."""

import asyncio
import json
import struct
from pathlib import Path

import pytest

import test_owner_group_feed as relay_tests
from fake_bot_api import Clock, FakeBotApi, use_clock
from telegram_bot.api import TelegramApiError
from test_outbound_media import CHAT, _plugin, _runtime


FIXED_ONE = 1 << 16
IDENTITY = (FIXED_ONE, 0, 0, 0, FIXED_ONE, 0, 0, 0, 1 << 30)
ROTATE_90 = (0, FIXED_ONE, 0, -FIXED_ONE, 0, 0, 1080 * FIXED_ONE, 0, 1 << 30)
SCALED = (2 * FIXED_ONE, *IDENTITY[1:])
BAD_HTML = {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"}
PHOTO = b"\xff\xd8\xff\xd9"


def _box(kind, *parts):
    body = b"".join(parts)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _track(width=1920, height=1080, *, track_id=1, handler=b"vide", version=0, flags=0x03, matrix=IDENTITY):
    # ISO BMFF TrackHeaderBox: FullBox, creation/modification times, ID, reserved, duration.
    timing = struct.pack(">QQI4xQ" if version else ">III4xI", 1, 2, track_id, 3600)
    # Reserved words, layer, alternate group, volume, reserved short, matrix, 16.16 display size.
    volume = 0x0100 if handler == b"soun" else 0
    display = struct.pack(">8xhhh2x9i2I", 0, 0, volume, *matrix, width << 16, height << 16)
    tkhd = _box(b"tkhd", struct.pack(">I", (version << 24) | flags), timing, display)
    hdlr = _box(b"hdlr", struct.pack(">8x4s12x", handler), b"Fixture\0")
    return _box(b"trak", tkhd, _box(b"mdia", hdlr))


def _mp4(*tracks, late=False, movie_matrix=IDENTITY):
    """MP4 metadata fixture with inert sample bytes; no decoder or external file needed."""
    tracks = tracks or (_track(),)
    ftyp = _box(b"ftyp", b"isom\0\0\0\0isommp41")
    # MovieHeaderBox v0 has rate and volume before the matrix, then pre_defined and next_track_ID, no dimensions.
    mvhd = _box(b"mvhd", struct.pack(">4x5IH10x9i24xI", 1, 2, 1000, 3600, FIXED_ONE, 0x0100,
                                     *movie_matrix, len(tracks) + 1))
    moov = _box(b"moov", mvhd, *tracks)
    mdat = _box(b"mdat", b"synthetic samples")
    return ftyp + (mdat + moov if late else moov + mdat)


def _file(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _queue(tmp_path, **arguments):
    tools, _ = _plugin(tmp_path)
    result = tools["telegram_send"](chat_id=CHAT, request_id="size", **arguments)
    assert result["state"] == "queued", result


def _send(tmp_path, method, telegram=None):
    telegram = telegram or FakeBotApi()
    runtime = _runtime(tmp_path, telegram)
    assert asyncio.run(runtime.process_one_outbox())
    receipt = runtime.store.delivery_receipt("telegram-send:size")
    assert receipt["state"] == "delivered", receipt
    return telegram.methods(method)


@pytest.mark.parametrize("data,expected", [
    pytest.param(_mp4(), ("1920", "1080"), id="v0-landscape"),
    pytest.param(_mp4(_track(version=1, matrix=ROTATE_90), late=True), ("1080", "1920"), id="v1-rotated-late-moov"),
    pytest.param(_mp4(_track(0, 0, handler=b"soun"), _track(640, 480, track_id=2, flags=0x02),
                      _track(1280, 720, track_id=3)), ("1280", "720"), id="audio-disabled-enabled"),
    pytest.param(_mp4(_track(10_000, 720)), ("10000", "720"), id="largest-side"),
])
def test_standalone_video_sends_display_size(tmp_path, data, expected):
    _queue(tmp_path, kind="video", file_path=_file(tmp_path, "clip.mp4", data))
    [fields] = _send(tmp_path, "sendVideo")
    assert (fields["width"], fields["height"]) == expected


def test_video_metadata_and_upload_use_the_same_frozen_copy(tmp_path):
    queued = _mp4(_track(1920, 1080))
    replacement = _mp4(_track(640, 360))
    assert len(replacement) == len(queued) and replacement != queued
    source = _file(tmp_path, "clip.mp4", queued)
    _queue(tmp_path, kind="video", file_path=source)
    Path(source).write_bytes(replacement)
    uploads = []

    class RecordingBotApi(FakeBotApi):
        async def post_multipart(self, url, fields, file_field, file_path, timeout_sec):
            uploads.append((file_path.name, file_path.read_bytes()))
            return await super().post_multipart(url, fields, file_field, file_path, timeout_sec)

    [fields] = _send(tmp_path, "sendVideo", RecordingBotApi())
    assert (fields["width"], fields["height"]) == ("1920", "1080")
    assert uploads == [("clip.mp4", queued)]


@pytest.mark.parametrize("data", [
    pytest.param(_mp4(late=True)[:-1], id="truncated-movie"),
    pytest.param(b"not an MP4", id="unknown-format"),
    pytest.param(_mp4(_track(flags=0x02)), id="only-disabled-track"),
    pytest.param(_mp4(_track(), _track(1280, 720, track_id=2)), id="two-enabled-video-tracks"),
    pytest.param(_mp4(_track(matrix=SCALED)), id="unsupported-track-transform"),
    pytest.param(_mp4(movie_matrix=ROTATE_90), id="unsupported-movie-transform"),
    pytest.param(_mp4(_track(720, 10_001)), id="side-over-telegram-limit"),
    pytest.param(_mp4(_track(16, 9, flags=0x0B)), id="aspect-ratio-not-pixels"),
])
def test_unusable_video_size_omits_both_fields_but_still_sends(tmp_path, data):
    _queue(tmp_path, kind="video", file_path=_file(tmp_path, "clip.mp4", data))
    [fields] = _send(tmp_path, "sendVideo")
    assert not {"width", "height"} & fields.keys()
    assert fields["_files"] == {"video": ("clip.mp4", len(data))}


def test_mixed_album_keeps_each_videos_dimensions_through_html_fallback(tmp_path):
    wide, portrait, junk = _mp4(), _mp4(_track(1280, 720, matrix=ROTATE_90)), b"unknown size"
    items = [
        {"kind": "photo", "file_path": _file(tmp_path, "photo.jpg", PHOTO)},
        {"kind": "video", "file_path": _file(tmp_path, "wide.mp4", wide), "caption": "**view**"},
        {"kind": "video", "file_path": _file(tmp_path, "unknown.mp4", junk)},
        {"kind": "video", "file_path": _file(tmp_path, "portrait.mp4", portrait)},
    ]
    _queue(tmp_path, kind="album", items=items, topic_id="5", reply_to_message_id="42")
    telegram = FakeBotApi()
    telegram.answers["sendMediaGroup"] = [BAD_HTML]
    first, second = _send(tmp_path, "sendMediaGroup", telegram)
    plain = [
        {"type": "photo", "media": "attach://file0"},
        {"type": "video", "media": "attach://file1", "width": 1920, "height": 1080, "caption": "view"},
        {"type": "video", "media": "attach://file2"},
        {"type": "video", "media": "attach://file3", "width": 720, "height": 1280},
    ]
    html = [*plain[:1], {**plain[1], "caption": "<b>view</b>", "parse_mode": "HTML"}, *plain[2:]]
    for call, entries in ((first, html), (second, plain)):
        media = json.loads(call["media"])
        assert media == entries
        assert all(type(media[i][side]) is int for i in (1, 3) for side in ("width", "height"))
        assert call["message_thread_id"] == "5"
        assert json.loads(call["reply_parameters"]) == {"message_id": 42}
        assert call["_files"] == {"file0": ("photo.jpg", len(PHOTO)), "file1": ("wide.mp4", len(wide)),
                                   "file2": ("unknown.mp4", len(junk)), "file3": ("portrait.mp4", len(portrait))}


def test_single_video_keeps_dimensions_on_plain_caption_fallback(tmp_path):
    _queue(tmp_path, kind="video", file_path=_file(tmp_path, "clip.mp4", _mp4()), caption="**view**")
    telegram = FakeBotApi()
    telegram.answers["sendVideo"] = [BAD_HTML]
    html, plain = _send(tmp_path, "sendVideo", telegram)
    assert (html["caption"], html["parse_mode"]) == ("<b>view</b>", "HTML")
    assert plain == {**{key: value for key, value in html.items() if key != "parse_mode"}, "caption": "view"}
    assert (plain["width"], plain["height"]) == ("1920", "1080")


def test_video_with_unknown_provider_outcome_is_not_retried(tmp_path, monkeypatch):
    clock = Clock()
    use_clock(monkeypatch, clock)
    _queue(tmp_path, kind="video", file_path=_file(tmp_path, "clip.mp4", _mp4()), caption="**view**")
    telegram = FakeBotApi()
    telegram.answers["sendVideo"] = [TelegramApiError("sendVideo", "TimeoutError")]
    runtime = _runtime(tmp_path, telegram)
    assert asyncio.run(runtime.process_one_outbox())
    assert runtime.store.delivery_receipt("telegram-send:size")["state"] == "uncertain"
    clock.advance(600)
    restarted = _runtime(tmp_path, telegram)
    restarted.store.release_own_leases()
    assert not asyncio.run(restarted.process_one_outbox())
    assert restarted.store.delivery_receipt("telegram-send:size")["state"] == "uncertain"
    [fields] = telegram.methods("sendVideo")
    assert (fields["width"], fields["height"], fields["parse_mode"]) == ("1920", "1080", "HTML")


@pytest.mark.parametrize("kind,method", [("document", "sendDocument"), ("animation", "sendAnimation")])
def test_mp4_sent_as_another_kind_has_no_video_dimensions(tmp_path, kind, method):
    data = _mp4()
    _queue(tmp_path, kind=kind, file_path=_file(tmp_path, "clip.mp4", data))
    [fields] = _send(tmp_path, method)
    assert not {"width", "height"} & fields.keys()
    assert fields["_files"] == {kind: ("clip.mp4", len(data))}


def test_owner_group_video_and_album_use_the_unchanged_relay_contract(tmp_path):
    lone = {"chat_id": CHAT, "caption": "<b>view</b>", "parse_mode": "HTML"}
    album = {"chat_id": CHAT, "media": [
        {"type": "video", "media": "attach://file0"}, {"type": "photo", "media": "attach://file1"},
    ]}
    expected = {"sendVideo": lone, "sendMediaGroup": album}
    data = _mp4()

    def strict_upload(payload):
        assert payload["params"] == expected[payload["method"]]
        assert (payload["account_id"], payload["place_id"], payload["connected_revision"]) == ("1001", "p-team", 3)
        files = {item["field"]: Path(item["path"]).read_bytes() for item in payload["files"]}
        msg = {"chat": {"id": int(CHAT), "type": "supergroup"}}
        if payload["method"] == "sendVideo":
            assert files == {"video": data}
            return {"ok": True, "result": {**msg, "message_id": 601}}
        assert files == {"file0": data, "file1": PHOTO}
        return {"ok": True, "result": [{**msg, "message_id": 602}, {**msg, "message_id": 603}]}

    async def run_case():
        api = relay_tests._FakeApi(tmp_path / "state")
        plugin = relay_tests.plugin
        plugin.register(api)
        runtime = plugin._OWNER_RUNTIME
        host = relay_tests._ScriptedHostTransport(
            identity_caps={"places_version": 1, "telegram_group_feed": 1},
            feed_identity=relay_tests._v2_identity("1001"),
            owner_places={("1001", CHAT): {"place_id": "p-team", "connected_revision": 3}},
            upload_handler=strict_upload,
        )
        plugin._RUNTIME.submitter.transport = runtime.submitter.transport = host
        runtime._activate_owner_client(await runtime.owner_feed.identity())
        send = api.tools["telegram_send"][0]
        receipt = api.tools["telegram_receipt"][0]
        video = {"kind": "video", "file_path": _file(tmp_path, "clip.mp4", data)}
        photo = {"kind": "photo", "file_path": _file(tmp_path, "photo.jpg", PHOTO)}
        try:
            single = send(account_id="1001", chat_id=CHAT, request_id="one", caption="**view**", **video)
            grouped = send(account_id="1001", chat_id=CHAT, request_id="group", kind="album", items=[video, photo])
            for request_id, queued in (("one", single), ("group", grouped)):
                assert queued["state"] == "queued", queued
                assert await runtime.process_one_outbox()
                observed = receipt(account_id="1001", request_id=request_id)
                assert observed["state"] == "delivered", observed
            assert [call["method"] for call in host.feed_uploads] == list(expected)
        finally:
            api.unload_cb()

    asyncio.run(run_case())
