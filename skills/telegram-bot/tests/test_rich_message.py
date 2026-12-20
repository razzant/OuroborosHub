"""Bot API RichMessage extraction: text, embedded media, quotes, replies, wake facts, and forwarding."""
import asyncio
from copy import deepcopy

from telegram_bot.events import BOT_API_DOWNLOAD_LIMIT, NON_TEXT_KEY, parse_telegram_update
from telegram_bot.forwarding import RECEIVED, receipt_message, snapshot_from_message
from telegram_bot.host import _EVENT_KEYS
from telegram_bot.runtime import TelegramTransportRuntime

from fake_bot_api import FakeBotApi
from test_runtime import AcceptingSubmitter, Logger

CHAT = {"id": -1001234567890, "type": "supergroup", "title": "Room"}


def _update(update_id=10, *, edited=False, **message):
    body = {
        "message_id": 1000 + update_id,
        "date": 1_700_000_000,
        "from": {"id": 10001, "is_bot": False, "first_name": "Alice", "username": "alice"},
        "chat": dict(CHAT),
        **message,
    }
    return {"update_id": update_id, ("edited_message" if edited else "message"): body}


def _event(update, *, words=()):
    event = parse_telegram_update(
        update, bot_account_id="900001", places=True, bot_username="test_bot", words=words,
    )
    assert event is not None
    assert set(event.to_dict()) - {"facts"} == _EVENT_KEYS
    return event


def test_rich_message_extracts_headings_paragraphs_and_nested_lists():
    rich = {
        "blocks": [
            {"type": "heading", "size": 2, "text": "Simple Tomato Pasta"},
            {"type": "paragraph", "text": [
                "Quick and ",
                {"type": "bold", "text": "hearty"},
                " meal! ",
                {"type": "custom_emoji", "custom_emoji_id": "1", "alternative_text": "🍲"},
            ]},
            {"type": "list", "items": [
                {"label": "-", "blocks": [{"type": "paragraph", "text": "Pasta — 200 g"}]},
                {"label": "-", "blocks": [{"type": "paragraph", "text": "Tomatoes — 150 g"}]},
            ]},
            {"type": "list", "items": [
                {
                    "label": "1.",
                    "value": 1,
                    "blocks": [
                        {"type": "paragraph", "text": "Boil the pasta:"},
                        {"type": "list", "items": [
                            {"label": "-", "blocks": [{"type": "paragraph", "text": "Simmer for 10 minutes."}]},
                        ]},
                    ],
                },
                {"has_checkbox": True, "is_checked": True, "label": "", "blocks": [
                    {"type": "paragraph", "text": "Serve hot"},
                ]},
                {"has_checkbox": True, "label": "", "blocks": [
                    {"type": "paragraph", "text": "Add herbs"},
                ]},
            ]},
        ],
    }
    event = _event(_update(rich_message=rich))
    assert NON_TEXT_KEY not in event.message
    assert event.message["attachments"] == []
    assert event.text == (
        "## Simple Tomato Pasta\n\n"
        "Quick and hearty meal! 🍲\n\n"
        "- Pasta — 200 g\n"
        "- Tomatoes — 150 g\n\n"
        "1. Boil the pasta:\n"
        "\n"
        "  - Simmer for 10 minutes.\n"
        "- [x] Serve hot\n"
        "- [ ] Add herbs"
    )


def test_rich_blocks_cover_code_quotes_table_details_math_footer_and_inline_nodes():
    rich = {
        "blocks": [
            {"type": "anchor", "name": "top"},
            {"type": "paragraph", "text": [
                {"type": "url", "text": "Docs", "url": "https://example.com/docs"},
                " | ",
                {"type": "url", "text": "https://t.me", "url": "https://t.me"},
                " | ",
                {"type": "code", "text": "x = 1"},
                " | ",
                {"type": "mathematical_expression", "expression": "a^2 + b^2"},
                " | ",
                {"type": "date_time", "text": "tomorrow", "unix_time": 1_700_000_000, "date_time_format": "wDT"},
                " | ",
                {"type": "email_address", "text": "", "email_address": "a@b.c"},
                " | ",
                {"type": "reference", "name": "n1", "text": "footnote"},
            ]},
            {"type": "pre", "language": "python", "text": "print('```hi```')"},
            {"type": "divider"},
            {"type": "mathematical_expression", "expression": "E = mc^2"},
            {"type": "blockquote", "blocks": [{"type": "paragraph", "text": "First line"}], "credit": "Author"},
            {"type": "expandable_blockquote", "text": "Legacy expandable"},
            {"type": "pullquote", "text": "Center quote", "credit": "Someone"},
            {"type": "table", "caption": "Stats", "cells": [
                [{"text": "Name", "is_header": True}, {"text": "Value", "is_header": True}],
                [{"text": "A | B"}, {"text": "1\n2"}],
                [{"text": "Only left"}, {}],
            ]},
            {"type": "details", "summary": "More", "blocks": [{"type": "paragraph", "text": "Inside details"}]},
            {"type": "footer", "text": "End note"},
            {"type": "thinking", "text": "Draft thought"},
        ],
    }
    event = _event(_update(rich_message=rich))
    text = event.text
    assert "[Docs](https://example.com/docs)" in text
    assert "https://t.me" in text and "[https://t.me]" not in text
    assert "`x = 1`" in text
    assert "$a^2 + b^2$" in text
    assert "tomorrow | a@b.c | footnote" in text
    assert "````python\nprint('```hi```')\n````" in text
    assert "---" in text
    assert "$$E = mc^2$$" in text
    assert "> First line\n> — Author" in text
    assert "> Legacy expandable" in text
    assert "> Center quote\n> — Someone" in text
    assert "Stats\n| Name | Value |\n| --- | --- |\n| A \\| B | 1 2 |\n| Only left |  |" in text
    assert "More\nInside details" in text
    assert "End note" in text
    assert "Draft thought" in text


def test_rich_message_embedded_media_becomes_attachments_and_stages(tmp_path):
    rich = {
        "blocks": [
            {"type": "collage", "caption": {"text": "Album cap", "credit": "Cam"}, "blocks": [
                {"type": "photo", "photo": [
                    {"file_id": "ph_s", "file_unique_id": "ups", "file_size": 10},
                    {"file_id": "ph_l", "file_unique_id": "upl", "file_size": 50},
                ], "caption": {"text": "Dish photo"}},
                {"type": "video", "video": {
                    "file_id": "vid1", "file_unique_id": "uv1", "duration": 5,
                    "mime_type": "video/mp4", "file_name": "cook.mp4", "file_size": 80,
                }},
            ]},
            {"type": "slideshow", "blocks": [
                {"type": "document", "document": {
                    "file_id": "doc1", "file_unique_id": "ud1", "file_name": "guide.pdf",
                    "mime_type": "application/pdf", "file_size": BOT_API_DOWNLOAD_LIMIT + 1,
                }},
                {"type": "voice_note", "voice_note": {
                    "file_id": "vn1", "file_unique_id": "uvn1", "duration": 3, "file_size": 40,
                }},
                {"type": "audio", "audio": {
                    "file_id": "aud1", "file_unique_id": "ua1", "duration": 7,
                    "mime_type": "audio/mpeg", "file_name": "song.mp3", "file_size": 60,
                }},
                {"type": "animation", "animation": {
                    "file_id": "an1", "file_unique_id": "uan1", "duration": 2,
                    "mime_type": "video/mp4", "file_name": "loop.mp4", "file_size": 30,
                }},
            ]},
        ],
    }
    event = _event(_update(rich_message=rich))
    assert event.text == "Dish photo\n\nAlbum cap — Cam"
    assert NON_TEXT_KEY not in event.message
    atts = event.message["attachments"]
    assert [(a["kind"], a["file_id"]) for a in atts] == [
        ("photo", "ph_l"), ("video", "vid1"), ("document", "doc1"),
        ("voice", "vn1"), ("audio", "aud1"), ("animation", "an1"),
    ]
    assert atts[2]["status"] == "too_large"
    assert atts[3]["file_name"].endswith(".ogg")

    api = FakeBotApi()
    for fid, size in (("ph_l", 50), ("vid1", 80), ("vn1", 40), ("aud1", 60), ("an1", 30)):
        api.files[fid] = bytes(size)
    submitter = AcceptingSubmitter()
    runtime = TelegramTransportRuntime(
        state_dir=tmp_path, token_provider=lambda: "token", logger=Logger(),
        submitter=submitter, client_factory=api.client,
    )
    runtime.store.commit_update(10, event)
    assert asyncio.run(runtime.process_one_inbox())
    sent, staged = submitter.calls[0]
    assert len(staged) == 5
    assert sent["message"]["attachments"][0]["status"] == "staged"
    assert sent["message"]["attachments"][2]["status"] == "too_large"


def test_rich_message_map_buttons_unknown_and_empty_non_text_and_edit_not_dropped():
    rich = {
        "blocks": [
            {"type": "map", "location": {"latitude": 55.75, "longitude": 37.62}, "zoom": 14,
             "caption": {"text": "Center"}},
            {"type": "buttons", "buttons": [
                {"text": "Open", "url": "https://example.com"},
                {"text": "Copy", "copy_text": {"text": "ABC"}},
            ]},
            {"type": "paragraph", "text": [
                "Tap ", {"type": "button", "button": {"text": "Go", "callback_data": "go"}},
            ]},
            {"type": "future_widget_block", "payload": 123},
        ],
    }
    event = _event(_update(rich_message=rich))
    assert event.text == "Tap Go"
    assert event.message[NON_TEXT_KEY] == [
        {"kind": "map", "description": "map latitude 55.75, longitude 37.62 (zoom 14) Center"},
        {"kind": "rich_message", "description": 'buttons: "Open" (https://example.com); "Copy" (copy: "ABC")'},
        {"kind": "other", "description": "Telegram rich message block future_widget_block (not described by this connector)"},
        {"kind": "rich_message", "description": 'inline buttons: "Go" (callback)'},
    ]

    map_only_edit = _update(11, edited=True, edit_date=1_700_000_100, rich_message={
        "blocks": [{"type": "map", "location": {"latitude": 55.75, "longitude": 37.62}, "zoom": 12}],
    })
    edited_event = _event(map_only_edit)
    assert edited_event.message["event_kind"] == "edited_message"
    assert edited_event.message[NON_TEXT_KEY] == [{"kind": "map", "description": "map latitude 55.75, longitude 37.62 (zoom 12)"}]

    empty_media_rich = _event(_update(12, rich_message={"blocks": [{"type": "photo", "photo": []}]}))
    assert empty_media_rich.text == "" and empty_media_rich.message["attachments"] == []
    assert empty_media_rich.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": "Telegram rich message (empty)"}]


def test_rich_message_wake_facts_mentions_and_words():
    by_username = _event(_update(1, rich_message={"blocks": [{"type": "paragraph", "text": [
        "Hello, ", {"type": "mention", "text": "@test_bot", "username": "test_bot"}, "! Pasta note",
    ]}]}), words=["pasta"])
    assert "mention" in by_username.facts and "signal.words" in by_username.facts

    by_id = _event(_update(2, rich_message={"blocks": [{"type": "paragraph", "text": [
        {"type": "text_mention", "text": "TestBot", "user": {"id": 900001, "is_bot": True}},
    ]}]}))
    assert "mention" in by_id.facts


def test_reply_to_rich_message_and_quote_rich_texts_without_mutating_input():
    raw_update = _update(
        20,
        text="About this one",
        reply_to_message={
            "message_id": 1001,
            "date": 1_700_000_000,
            "chat": dict(CHAT),
            "from": {"id": 10001, "is_bot": False, "first_name": "Alice"},
            "rich_message": {"blocks": [
                {"type": "paragraph", "text": "Tomato pasta summary"},
                {"type": "photo", "photo": [{"file_id": "rp", "file_unique_id": "urp", "file_size": 12}]},
            ]},
        },
        quote={
            "text": "",
            "rich_texts": [{"type": "bold", "text": "Tomatoes — 150 g"}, "Pasta — 200 g"],
            "position": 0,
            "is_manual": True,
        },
    )
    snapshot_before = deepcopy(raw_update)
    event = _event(raw_update)
    assert raw_update == snapshot_before  # caller input untouched
    assert event.message["reply_to_message"]["text"] == "Tomato pasta summary"
    assert event.message["reply_to_message"]["attachments"][0]["file_id"] == "rp"
    assert event.message["quote"]["text"] == "Tomatoes — 150 g\nPasta — 200 g"
    assert len(event.message["quote"]["rich_texts"]) == 2


def test_forwarding_snapshot_and_receipt_extract_rich_message():
    msg = {
        "message_id": 1001,
        "date": 1_700_000_000,
        "chat": dict(CHAT),
        "from": {"id": 10001, "is_bot": False, "first_name": "Alice"},
        "rich_message": {"blocks": [
            {"type": "heading", "size": 1, "text": "Recipe"},
            {"type": "photo", "photo": [{"file_id": "fp", "file_unique_id": "ufp", "file_size": 99}]},
        ]},
    }
    snap = snapshot_from_message(msg, "900001", RECEIVED)
    assert snap["text"] == "# Recipe"
    assert snap["media"] == [{"kind": "photo", "mime_type": "image/jpeg", "size_bytes": 99, "file_unique_id": "ufp"}]

    rcpt = receipt_message(msg, words=True)
    assert rcpt["repeated"]["text"] == "# Recipe"
    assert rcpt["media"] == [{"kind": "photo", "mime_type": "image/jpeg", "size_bytes": 99}]


def test_deeply_nested_and_malformed_rich_message_is_bounded():
    nested = {"type": "paragraph", "text": "bottom"}
    for _ in range(60):
        nested = {"type": "blockquote", "blocks": [nested]}
    event = _event(_update(30, rich_message={"blocks": [nested, "not-a-dict", None]}))
    assert event is not None
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": "Telegram rich message (empty)"}]
