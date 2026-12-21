"""Bot API RichMessage extraction: the text its quotes count in, links, media, layout, quotes, replies, wake facts."""
import asyncio
import re
from copy import deepcopy

import pytest

from telegram_bot.events import BOT_API_DOWNLOAD_LIMIT, NON_TEXT_KEY, message_entities, parse_telegram_update
from telegram_bot.forwarding import RECEIVED, receipt_message, snapshot_from_event, snapshot_from_message
from telegram_bot.host import _EVENT_KEYS
from telegram_bot import rich_message
from telegram_bot.rich_message import extract_rich_message
from telegram_bot.runtime import TelegramTransportRuntime

from fake_bot_api import FakeBotApi
from test_runtime import AcceptingSubmitter, Logger

CHAT = {"id": -1001234567890, "type": "supergroup", "title": "Room"}
LAYOUT = "article layout (Ln is line n of the text): "
APART = "article tables the layout leaves out (Ln is line n of the text): "
CHECKBOXES_APART = "article checkboxes the layout leaves out (Ln is line n of the text): "
MENU = "https://example.com/pasta?dish=pasta"
BOT = {"id": 900001, "is_bot": True, "first_name": "TestBot", "username": "test_bot"}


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


def _paragraph(*text):
    return {"type": "paragraph", "text": list(text)}


def _utf16(text):
    return len(text.encode("utf-16-le")) // 2


def _at(text, offset, length):
    """The words at a Telegram position: UTF-16 code units, as TextQuote.position and entities count."""
    return text.encode("utf-16-le")[2 * offset:2 * (offset + length)].decode("utf-16-le")


def _layout(event):
    return [item for item in event.message[NON_TEXT_KEY] if item["description"].startswith(LAYOUT)]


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
    assert event.message["attachments"] == []
    # One line feed between quotable texts, nothing generated: list labels and checkboxes are no text in Telegram.
    assert event.text == (
        "Simple Tomato Pasta\nQuick and hearty meal! 🍲\nPasta — 200 g\nTomatoes — 150 g\n"
        "Boil the pasta:\nSimmer for 10 minutes.\nServe hot\nAdd herbs"
    )
    assert event.message["is_rich_message"] is True and "entities" not in event.message
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": LAYOUT + (
        'L1 heading 2; L3-4 list ("-" L3; "-" L4); '
        'L5-8 list ("1." L5-6 (L6 list ("-" L6)); checked L7; unchecked L8)')}]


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
    # The plain text of each quotable text, as Telegram counts quote positions: labels without their URLs, code
    # without backticks, LaTeX source without dollars; an empty label is no words; a draft's thinking is skipped.
    assert event.text == (
        "Docs | https://t.me | x = 1 | a^2 + b^2 | tomorrow |  | footnote\n"
        "print('```hi```')\nE = mc^2\nFirst line\nAuthor\nLegacy expandable\nCenter quote\nSomeone\n"
        "Stats\nName\nValue\nA | B\n1\n2\nOnly left\nMore\nInside details\nEnd note"
    )
    entities = event.message["entities"]
    assert entities == [
        {"type": "text_link", "offset": 0, "length": 4, "url": "https://example.com/docs"},
        {"type": "text_link", "offset": 7, "length": 12, "url": "https://t.me"},
    ]
    assert [_at(event.text, item["offset"], item["length"]) for item in entities] == ["Docs", "https://t.me"]
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": LAYOUT + (
        "L2 code (python); divider after L2; L3 formula; L4-5 quote (credit L5); L6 expandable quote; "
        "L7-8 pull quote (credit L8); "
        "L9-15 table of 3 rows (caption L9; row 1 header: L10 | L11; row 2: L12 | L13-14; row 3: L15 | –); "
        "L16-17 details (summary L16; collapsed); L18 footer")}]


def test_newer_quotes_spans_spoilers_and_open_details_are_read_once_and_words_kept_as_sent():
    rich = {"blocks": [
        # Bot API 10.5 gives blocks and keeps the older text beside them: one quotable text, not two.
        {"type": "expandable_blockquote", "blocks": [_paragraph("Long story")], "text": "Long story", "credit": ""},
        {"type": "table", "cells": [
            [{"text": "Wide", "colspan": 2}],
            [{"text": "Tall", "rowspan": 2}, {"text": "B"}],
            [{"text": "C"}],
        ]},
        {"type": "details", "is_open": True, "summary": "Shown", "blocks": [_paragraph("Body")]},
        {"type": "pre", "text": "boil(pasta)\nserve()"},
        {"type": "photo", "has_spoiler": True, "photo": [{"file_id": "sp", "file_unique_id": "usp"}],
         "caption": {"text": "Plated", "credit": "Cam"}},
        _paragraph("  kept as sent  "),
    ]}
    event = _event(_update(rich_message=rich))
    assert event.text == "Long story\nWide\nTall\nB\nC\nShown\nBody\nboil(pasta)\nserve()\nPlated\nCam\n  kept as sent  "
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": LAYOUT + (
        "L1 expandable quote; L2-5 table of 3 rows (row 1: L2 (2 columns); row 2: L3 (2 rows) | L4; row 3: L5); "
        "L6-7 details (summary L6; open); L8-9 code; photo after L9 (under a spoiler; caption L10; credit L11)")}]
    assert [item["file_id"] for item in event.message["attachments"]] == ["sp"]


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
    # A collage's elements come before its caption's text and credit, each its own quotable text.
    assert event.text == "Dish photo\nAlbum cap\nCam"
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": LAYOUT + (
        "L1-3 collage (photo at the start (caption L1); video after L1; caption L2; credit L3); "
        "slideshow after L3 (document after L3; voice note after L3; audio after L3; animation after L3)")}]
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
    # A map's caption is quotable text; a row of buttons is not, an inline button's label is.
    assert event.text == "Center\nTap Go"
    assert event.message[NON_TEXT_KEY] == [
        {"kind": "map", "description": "map at the start: latitude 55.75, longitude 37.62, zoom 14, caption L1"},
        {"kind": "rich_message", "description": 'buttons after L1: "Open" (https://example.com); "Copy" (copy: "ABC")'},
        {"kind": "other",
         "description": "Telegram rich message block future_widget_block after L2 (not described by this connector)"},
        {"kind": "rich_message", "description": 'inline buttons: "Go" (callback) in L2'},
    ]

    map_only_edit = _update(11, edited=True, edit_date=1_700_000_100, rich_message={
        "blocks": [{"type": "map", "location": {"latitude": 55.75, "longitude": 37.62}, "zoom": 12}],
    })
    edited_event = _event(map_only_edit)
    assert edited_event.message["event_kind"] == "edited_message" and edited_event.message["is_rich_message"] is True
    assert edited_event.message[NON_TEXT_KEY] == [
        {"kind": "map", "description": "map at the start: latitude 55.75, longitude 37.62, zoom 12"}]

    # A photo block without a photo is a malformed part, said so; it is not an empty message.
    no_photo = _event(_update(12, rich_message={"blocks": [{"type": "photo", "photo": []}]}))
    assert no_photo.text == "" and no_photo.message["attachments"] == []
    assert no_photo.message[NON_TEXT_KEY] == [
        {"kind": "rich_message", "description": "Telegram rich message not read in full: 1 malformed part not shown"}]

    # Nothing the chat shows: an anchor, and a draft's thinking (Telegram never sends it in a message).
    empty = _event(_update(13, rich_message={"blocks": [
        {"type": "anchor", "name": "top"}, {"type": "thinking", "text": "Thinking…"}]}))
    assert empty.text == "" and empty.message[NON_TEXT_KEY] == [
        {"kind": "rich_message", "description": "Telegram rich message (empty)"}]

    newer = _event(_update(14, rich_message={"blocks": [_paragraph(
        "A ", {"type": "icon", "id": 1}, {"type": "sparkle", "text": "shine"}, {"type": "icon"}, {"type": "glyph"})]}))
    assert newer.text == "A shine"  # a newer type with words shows them, as Telegram does
    assert newer.message[NON_TEXT_KEY] == [
        {"kind": "other", "description": "Telegram rich text icon, glyph (not described by this connector)"}]


def test_rich_message_wake_facts_mentions_and_words():
    by_username = _event(_update(1, rich_message={"blocks": [{"type": "paragraph", "text": [
        "Hello, ", {"type": "mention", "text": "@test_bot", "username": "test_bot"}, "! Pasta note",
    ]}]}), words=["pasta"])
    assert "mention" in by_username.facts and "signal.words" in by_username.facts

    by_id = _event(_update(2, rich_message={"blocks": [{"type": "paragraph", "text": [
        {"type": "text_mention", "text": "TestBot", "user": {"id": 900001, "is_bot": True}},
    ]}]}))
    assert "mention" in by_id.facts

    other_bot = _event(_update(3, rich_message={"blocks": [_paragraph(
        {"type": "mention", "text": "@other_bot", "username": "other_bot"})]}))
    assert "mention" not in other_bot.facts
    # The visible name of someone else: no mention of this bot, but a word the chat shows.
    named = _event(_update(4, rich_message={"blocks": [_paragraph(
        {"type": "text_mention", "text": "test_bot", "user": {"id": 42, "is_bot": False}})]}), words=["test_bot"])
    assert "mention" not in named.facts and "signal.words" in named.facts


def test_words_behind_a_link_or_hidden_from_the_chat_never_wake_and_visible_words_do():
    menu = {"blocks": [_paragraph("See ", {"type": "url", "text": "Меню", "url": MENU})]}
    event = _event(_update(1, rich_message=menu), words=["pasta"])
    assert event.text == "See Меню" and "signal.words" not in event.facts
    assert event.message["entities"] == [{"type": "text_link", "offset": 4, "length": 4, "url": MENU}]
    assert "signal.words" in _event(_update(2, rich_message=menu), words=["меню"]).facts

    hidden = {"blocks": [
        _paragraph("Ask ", {"type": "url", "text": "", "url": "https://t.me/test_bot?start=pasta"},
                   {"type": "mention", "text": "", "username": "test_bot"}),
        {"type": "thinking", "text": ["pasta for ", {"type": "mention", "text": "@test_bot", "username": "test_bot"}]},
        {"type": "buttons", "buttons": [{"text": "pasta", "url": MENU}]},
    ]}
    event = _event(_update(3, rich_message=hidden), words=["pasta", "test_bot"])
    assert event.text == "Ask " and "entities" not in event.message
    assert event.facts == ["any_message"]  # no mention, no word: none of them is shown as text
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": f'buttons after L1: "pasta" ({MENU})'}]


def test_a_replied_article_and_a_quote_are_context_not_this_messages_words():
    article = {"blocks": [_paragraph({"type": "mention", "text": "@test_bot", "username": "test_bot"}, " pasta")]}
    event = _event(_update(5, text="ok", reply_to_message={
        "message_id": 1001, "date": 1_700_000_000, "chat": dict(CHAT),
        "from": {"id": 10001, "is_bot": False, "first_name": "Alice"}, "rich_message": article,
    }, quote={"text": "", "rich_texts": ["@test_bot pasta"], "position": 0, "is_manual": True}), words=["pasta"])
    assert event.facts == ["any_message"]
    assert event.message["reply_to_message"]["text"] == "@test_bot pasta"
    assert event.message["quote"]["text"] == "@test_bot pasta"
    assert "is_rich_message" not in event.message


TABLE_ARTICLE = {"blocks": [
    {"type": "heading", "size": 1, "text": "Tomato pasta 🍝"},
    _paragraph("Read the ", {"type": "url", "text": "Menu", "url": "https://example.com/pasta"}, " first"),
    {"type": "table", "caption": "Amounts", "cells": [
        [{"text": "Item", "is_header": True}, {"text": "Grams", "is_header": True}],
        [{"text": "Pasta"}, {"text": "200"}],
    ]},
    {"type": "photo", "photo": [{"file_id": "rp", "file_unique_id": "urp", "file_size": 12}]},
]}


def test_a_quote_from_a_replied_article_names_its_place_in_the_replied_text():
    # "Tomato pasta 🍝" is 15 UTF-16 code units; one line feed after each quotable text: Grams starts at 49.
    position = 49
    raw = _update(20, text="Why 200?", reply_to_message={
        "message_id": 1001, "date": 1_700_000_000, "chat": dict(CHAT),
        "from": {"id": 10001, "is_bot": False, "first_name": "Alice"}, "rich_message": TABLE_ARTICLE,
    }, quote={"text": "", "rich_texts": ["Grams", "Pasta"], "position": position, "is_manual": True})
    before = deepcopy(raw)
    event = _event(raw)
    assert raw == before  # caller input untouched
    reply, quote = event.message["reply_to_message"], event.message["quote"]
    assert reply["text"] == "Tomato pasta 🍝\nRead the Menu first\nAmounts\nItem\nGrams\nPasta\n200"
    assert quote == {"text": "Grams\nPasta", "rich_texts": ["Grams", "Pasta"], "position": position, "is_manual": True}
    assert _at(reply["text"], quote["position"], _utf16(quote["text"])) == quote["text"]
    assert reply["is_rich_message"] is True
    assert reply["entities"] == [{"type": "text_link", "offset": 25, "length": 4, "url": "https://example.com/pasta"}]
    assert _at(reply["text"], 25, 4) == "Menu"
    assert reply["attachments"][0]["file_id"] == "rp"
    assert reply[NON_TEXT_KEY] == [{"kind": "rich_message", "description": LAYOUT + (
        "L1 heading 1; L3-7 table of 2 rows (caption L3; row 1 header: L4 | L5; row 2: L6 | L7); photo after L7")}]


def test_manual_quote_location_is_for_the_room_only_and_counts_utf16_even_for_overlapping_matches():
    def locations(text, part, *, position=None, manual=True, extra=()):
        reply = {"message_id": 42, "rich_message": {"blocks": [_paragraph(text), *extra]}}
        quote = {"text": "", "rich_texts": [part], "is_manual": manual}
        if position is not None:
            quote["position"] = position
        event = _event(_update(text="Question", reply_to_message=reply, quote=quote))
        posted = event.to_dict()
        assert posted["text"] == "Question" and posted == event.to_dict()
        assert NON_TEXT_KEY not in event.message and "other_content" not in snapshot_from_event(event)
        return [item["description"] for item in posted["message"].get(NON_TEXT_KEY, [])]

    assert locations("🍝\naaa", "aa", position=4) == ["Quoted article: occurrence 2 on line 2, at the reported position."]
    assert locations("x\n🍝🍝x", "x", position=4) == ["Quoted article: occurrence 2 on line 2, nearest to the reported position."]
    assert locations("x\n🍝🍝x", "x", position=3) == []  # exactly halfway in UTF-16, not Python indices
    assert locations("x\nx", "x") == locations("x\nx", "x", position=True) == []
    assert locations("a\nb", "b") == ["Quoted article: occurrence 1 on line 2, only match."]
    assert locations("a", "a", manual=False) == locations("a", "b", position=0) == []
    assert locations("a", "a", position=0, extra=[{"type": "unknown"}]) == []
    assert locations("a", "a", position=0, extra=[_paragraph("b" * 32768)]) == []
    assert locations("a", ["a", None], position=0) == ["Incomplete quote."]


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


def test_a_quotes_text_is_filled_only_when_empty_with_the_plain_words_of_its_rich_texts():
    def quoted(update_id, quote):
        return _event(_update(update_id, text="Re", quote=quote)).message["quote"]

    nested = [["Gr", {"type": "bold", "text": ["am", "s"]}], "",
              {"type": "custom_emoji", "custom_emoji_id": "5", "alternative_text": "🍝"},
              {"type": "mathematical_expression", "expression": "x^2"}]
    assert quoted(1, {"text": "", "rich_texts": nested, "position": 3})["text"] == "Grams\n🍝\nx^2"
    kept = {"text": "Grams", "rich_texts": ["Other"], "position": 49}
    assert quoted(2, dict(kept)) == kept  # Telegram's own text and position are never changed
    assert quoted(3, {"text": "", "rich_texts": "Grams", "position": 0})["text"] == ""
    assert quoted(4, {"text": "", "rich_texts": [5, None, {"type": ["bold"]}, "ok"], "position": 0})["text"] == "ok"


def test_text_and_caption_keep_their_words_and_entities_and_message_entities_follows_message_text():
    bold = [{"type": "bold", "offset": 0, "length": 5}]
    article = {"blocks": [_paragraph({"type": "url", "text": "Menu", "url": "https://example.com/pasta"})]}
    link = [{"type": "text_link", "offset": 0, "length": 4, "url": "https://example.com/pasta"}]
    # Telegram sends an article without text; should both arrive, the text stays the words, the article is said.
    event = _event(_update(text="Hello", entities=bold, rich_message=article))
    assert event.text == "Hello" and event.message["entities"] == bold and event.message["is_rich_message"] is True
    assert snapshot_from_event(event)["is_rich_message"] is True
    assert snapshot_from_message(_update(text="Hello", rich_message=article)["message"], "900001", RECEIVED)["is_rich_message"]
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": "Menu"}]

    text_message = {"text": "Hello", "entities": bold, "rich_message": article}
    copied = message_entities(text_message)
    copied[0]["length"] = 99
    assert text_message["entities"][0]["length"] == 5  # a copy, never the update's own list
    caption = {"caption": "Cap", "caption_entities": [{"type": "italic", "offset": 0, "length": 3}], "entities": bold}
    assert message_entities(caption) == caption["caption_entities"]
    assert message_entities({"rich_message": article}) == link
    assert message_entities({"rich_message": article}, rich=extract_rich_message({"blocks": []})) == []
    assert message_entities({"text": "x", "entities": "broken"}) == [] and message_entities({}) == []
    assert _event(_update(6, rich_message=article)).message["entities"] == link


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
    layout = [{"kind": "rich_message", "description": LAYOUT + "L1 heading 1; photo after L1"}]
    snap = snapshot_from_message(msg, "900001", RECEIVED)
    assert snap["text"] == "Recipe" and snap["other_content"] == layout
    assert snap["media"] == [{"kind": "photo", "mime_type": "image/jpeg", "size_bytes": 99, "file_unique_id": "ufp"}]

    rcpt = receipt_message(msg, words=True)
    assert rcpt["repeated"] == {"text": "Recipe", "other_content": layout}
    assert rcpt["media"] == [{"kind": "photo", "mime_type": "image/jpeg", "size_bytes": 99}]


def _cells(*texts, **fields):
    return [{**({"text": text} if text else {}), "align": "left", "valign": "top", **fields} for text in texts]


def test_moving_an_empty_cell_in_a_large_table_changes_layout_but_not_quote_text():
    rows = [_cells(*["Header"] * 20, is_header=True)]
    rows += [_cells("x", "", *["x"] * 18) for _ in range(8)]
    rows += [_cells("", "x", "", *["x"] * 17) for _ in range(5)]

    def read(cells):
        event = _event(_update(rich_message={"blocks": [{"type": "table", "cells": cells}]}))
        descriptions = [item["description"] for item in event.message[NON_TEXT_KEY]]
        assert all(len(description) <= 4000 and "[shortened]" not in description for description in descriptions)
        return event.text, "; ".join(descriptions)

    before = read(rows)
    rows[6][1], rows[6][2] = rows[6][2], rows[6][1]
    after = read(rows)
    assert before[0] == after[0] == "\n".join(["Header"] * 20 + ["x"] * 242)
    assert "row 7: L116 | – | L117 | L118" in before[1]
    assert "row 7: L116 | L117 | – | L118" in after[1]


def test_a_dense_legal_table_is_described_to_its_last_row_within_one_description():
    rows = [_cells(*["Item"] * 20, is_header=True)] + [_cells(*["1"] * 20) for _ in range(497)]
    rows.append(_cells(*["x"] * 19, ""))  # 499 rows of 20 columns: with the table itself, 500 blocks
    event = _event(_update(rich_message={"blocks": [{"type": "table", "cells": rows}]}))
    assert event.text.split("\n") == ["Item"] * 20 + ["1"] * 9940 + ["x"] * 19
    [layout] = event.message[NON_TEXT_KEY]
    assert len(layout["description"]) <= 4000 and "[shortened]" not in layout["description"]
    assert layout["description"] == LAYOUT + (
        "L1-9979 table of 499 rows (row 1 header: " + " | ".join(f"L{n}" for n in range(1, 21))
        + "; rows 2-498: L21-9960, 20 one-line cells per row; row 499: "
        + " | ".join(f"L{n}" for n in range(9961, 9980)) + " | –)")


def test_a_full_irregular_table_keeps_every_cell_in_order_across_descriptions():
    # 499 rows of 20 cells. Each row has one empty cell and one multiline cell, in different positions.
    a = _cells("", "u\nv", *["x"] * 18)
    b = _cells("u\nv", "", *["x"] * 18)
    a[1]["is_header"] = True
    b[1]["is_header"] = True
    rows = [a, b] * 249 + [a]
    event = _event(_update(rich_message={"blocks": [{"type": "table", "caption": "Caption", "cells": rows}]}))
    assert event.text == "Caption\n" + "\n".join(["u", "v", *["x"] * 18] * 499)
    assert snapshot_from_event(event)["other_content"] == event.message[NON_TEXT_KEY]
    layout, *apart = [item["description"] for item in event.message[NON_TEXT_KEY]]
    heading = "L1-9981 table 1 of 499 rows (caption L1; "
    assert layout == LAYOUT + heading + "rows described separately)"
    assert len(apart) > 2
    assert all(page.startswith(APART + heading) and len(page) <= 3800 for page in apart)
    all_rows = "; ".join(apart)
    assert [int(n) for n in re.findall(r"\brow (\d+): ", all_rows)] == list(range(1, 500))
    for number in range(1, 500):
        first = 2 + (number - 1) * 20
        multiline = f"L{first}-{first + 1}"
        beginning = f"– | {multiline} (header)" if number % 2 else f"{multiline} | – (header)"
        rest = " | ".join(f"L{n}" for n in range(first + 2, first + 20))
        assert f"row {number}: {beginning} | {rest}" in all_rows


def test_more_than_500_blocks_stops_reading_and_says_where_the_text_ends():
    rows = [_cells(str(n)) for n in range(1, 501)]
    event = _event(_update(rich_message={"blocks": [{"type": "table", "cells": rows}]}))
    assert event.text.split("\n") == [str(n) for n in range(1, 500)]
    assert event.message[NON_TEXT_KEY] == [
        {"kind": "rich_message",
         "description": LAYOUT + "L1-499 table of 500 rows (rows 1-499: L1-499, 1 one-line cell per row; row 500 not read)"},
        {"kind": "rich_message",
         "description": "Telegram rich message not read in full: more than 500 blocks, so the text ends at L499"},
    ]


def test_many_blocks_keep_the_first_and_last_in_the_layout_and_name_the_rest():
    blocks = [{"type": "heading", "size": 3, "text": f"Part {n}"} for n in range(1, 451)]
    event = _event(_update(rich_message={"blocks": blocks}))
    assert event.text == "\n".join(f"Part {n}" for n in range(1, 451))
    [layout] = event.message[NON_TEXT_KEY]
    assert len(layout["description"]) <= 4000
    assert layout["description"].startswith(LAYOUT + "L1 heading 3; L2 heading 3; ")
    assert layout["description"].endswith("; L449 heading 3; L450 heading 3")
    [(count, first, last)] = re.findall(r"(\d+) more blocks \(L(\d+)-(\d+)\) not described here", layout["description"])
    assert int(count) == int(last) - int(first) + 1 == 450 - layout["description"].count(" heading 3")


def _quoted_in(depth, block):
    for _ in range(depth):
        block = {"type": "blockquote", "blocks": [block]}
    return block


def test_sixteen_levels_are_read_and_deeper_content_is_said_not_shown():
    event = _event(_update(1, rich_message={"blocks": [_quoted_in(15, _paragraph("deep enough"))]}))
    assert event.text == "deep enough"
    assert event.message[NON_TEXT_KEY] == [
        {"kind": "rich_message", "description": LAYOUT + "L1 quote (" * 14 + "L1 quote" + ")" * 14}]

    deep = _event(_update(2, rich_message={"blocks": [_paragraph("Visible"), _quoted_in(16, _paragraph("too deep"))]}))
    assert deep.text == "Visible"
    assert deep.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description":
                                           "Telegram rich message not read in full: content nested deeper than "
                                           "16 levels is not shown"}]

    words = "deep words"
    for _ in range(1000):  # arrays are no nesting level; formatting is
        words = [words]
    bold = "too deep"
    for _ in range(100):
        bold = {"type": "bold", "text": bold}
    styled = _event(_update(3, rich_message={"blocks": [_paragraph(words, " ", bold)]}))
    assert styled.text == "deep words "
    assert styled.message[NON_TEXT_KEY] == deep.message[NON_TEXT_KEY]


def test_deeply_nested_and_malformed_rich_message_is_bounded():
    nested = {"type": "paragraph", "text": "bottom"}
    for _ in range(60):
        nested = {"type": "blockquote", "blocks": [nested]}
    event = _event(_update(30, rich_message={"blocks": [nested, "not-a-dict", None]}))
    assert event.text == ""
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description":
                                            "Telegram rich message not read in full: content nested deeper than "
                                            "16 levels is not shown; 2 malformed parts not shown"}]


def test_media_past_fifty_are_said_not_attached():
    photos = [{"type": "photo", "photo": [{"file_id": f"p{n}", "file_unique_id": f"u{n}"}]} for n in range(51)]
    event = _event(_update(rich_message={"blocks": photos}))
    assert [item["file_id"] for item in event.message["attachments"]] == [f"p{n}" for n in range(50)]
    layout, note = event.message[NON_TEXT_KEY]
    assert layout["description"].endswith("photo at the start; photo at the start (not attached)")
    assert note == {"kind": "rich_message", "description":
                    "Telegram rich message not read in full: more than 50 media, so the later ones are not attached"}


def test_text_past_32768_characters_ends_before_the_text_that_would_pass_the_limit():
    emoji = {"type": "custom_emoji", "custom_emoji_id": "1", "alternative_text": "🍲"}
    rich = {"blocks": [_paragraph("a" * 32766, emoji), {"type": "mathematical_expression", "expression": "x"},
                       _paragraph("b")]}
    event = _event(_update(rich_message=rich))
    assert event.text == "a" * 32766 + "🍲\nx"  # alternative text and formula source count; line feeds do not
    assert event.message[NON_TEXT_KEY] == [
        {"kind": "rich_message", "description": LAYOUT + "L2 formula"},
        {"kind": "rich_message",
         "description": "Telegram rich message not read in full: more than 32768 characters, so the text ends at L2"},
    ]


def test_a_table_cell_interrupted_while_reading_text_is_not_an_empty_cell():
    prefix = "a" * 32766
    table = {"type": "table", "cells": [[{"text": "v"}, {}, {"text": ["w", "overflow"]}, {}], [{"text": "later"}]]}
    event = _event(_update(rich_message={"blocks": [_paragraph(prefix), table, _paragraph("even later")]}))
    assert event.text == prefix + "\nv"
    descriptions = event.message[NON_TEXT_KEY]
    assert "row 1: L2 | – | remaining cells not read; row 2 not read" in descriptions[0]["description"]
    assert "more than 32768 characters, so the text ends at L2" in descriptions[1]["description"]


def test_a_stopped_button_label_is_not_reported_as_complete(monkeypatch):
    block = {"type": "buttons", "buttons": [
        {"text": "Locked", "disabled": {}}, {"text": "Enabled", "disabled": False},
        {"text": ["partial", "a" * 32768], "copy_text": {"text": "copy"}}, {"text": "later"},
    ]}
    event = _event(_update(rich_message={"blocks": [_paragraph("Kept"), block, _paragraph("Unread")]}))
    assert event.text == "Kept"
    assert event.message[NON_TEXT_KEY] == [
        {"kind": "rich_message", "description": 'buttons after L1: "Locked" (disabled); "Enabled"'},
        {"kind": "rich_message",
         "description": "Telegram rich message not read in full: more than 32768 characters, so the text ends at L1"},
    ]
    # The same unfinished label when only its first piece fit the part budget.
    monkeypatch.setattr(rich_message, "_MAX_PARTS", 11)
    assert _event(_update(rich_message={"blocks": [_paragraph("Kept"), block]})).message[NON_TEXT_KEY] == [
        {"kind": "rich_message", "description": 'buttons after L1: "Locked" (disabled); "Enabled"'},
        {"kind": "rich_message",
         "description": "Telegram rich message not read in full: too many parts to read, so the text ends at L1"},
    ]


def test_malformed_parts_are_counted_and_their_benign_neighbours_kept():
    rich = {"blocks": [
        _paragraph("Before"),
        {"type": "buttons", "buttons": 5},
        {"type": ["paragraph"], "text": "Hidden"},
        _paragraph({"type": ["bold"], "text": "Lost"}, "After"),
        {"type": "list", "items": {"not": "a list"}},
        {"type": "table", "cells": [["not a cell", {"text": "Cell"}], "not a row"]},
        {"type": "photo", "photo": []},
        {"type": "map", "location": "nowhere"},
        {"type": "paragraph", "text": 12},
        "not-a-block", None, 7,
    ]}
    event = _event(_update(1, rich_message=rich))
    assert event.text == "Before\nAfter\nCell" and event.message["attachments"] == []
    assert event.message[NON_TEXT_KEY] == [
        {"kind": "rich_message", "description": LAYOUT + "L3 table of 2 rows (row 1: ? | L3)"},
        {"kind": "map", "description": "map after L3"},
        {"kind": "rich_message", "description": "Telegram rich message not read in full: 12 malformed parts not shown"},
    ]

    odd = _event(_update(2, rich_message={"blocks": [_paragraph(
        {"type": "url", "text": "Menu", "url": 5}, {"type": "custom_emoji", "alternative_text": 7}, " end")]}))
    assert odd.text == "Menu end" and "entities" not in odd.message
    assert odd.message[NON_TEXT_KEY] == [
        {"kind": "rich_message", "description": "Telegram rich message not read in full: 2 malformed parts not shown"}]

    for update_id, broken in ((3, "garbage"), (4, {"blocks": "x"}), (5, {"blocks": [{"type": "list", "items": [
            {"label": "1.", "blocks": [[_paragraph("x")]]}]}]})):
        event = _event(_update(update_id, rich_message=broken))
        assert event.text == "" and event.message["is_rich_message"] is True
        assert event.message[NON_TEXT_KEY][-1] == {
            "kind": "rich_message", "description": "Telegram rich message not read in full: 1 malformed part not shown"}
    assert _layout(event) == [{"kind": "rich_message", "description": LAYOUT + 'list at the start ("1." no text)'}]


def test_missing_blocks_null_fragments_and_invalid_mentions_are_visible_gaps():
    assert extract_rich_message({}).incomplete
    for value in (float("inf"), 900001.5, False, None):
        mention = {"type": "text_mention", "text": "Bot", "user": {"id": value}}
        event = _event(_update(rich_message={"blocks": [_paragraph("a", None, mention, "b")]}))
        assert event.text == "aBotb" and event.facts == ["any_message"]
        assert "2 malformed parts" in event.message[NON_TEXT_KEY][-1]["description"]


def test_table_column_limit_marks_the_last_quotable_text_instead_of_moving_later_positions():
    for last, count in (({"text": "hidden"}, 20), ({"text": "hidden", "colspan": 2}, 19)):
        table = {"type": "table", "cells": [[{"text": "x"}] * count + [last]]}
        event = _event(_update(rich_message={"blocks": [table, _paragraph("later")]}))
        assert event.text == "\n".join(["x"] * count)
        assert "more than 20 columns" in event.message[NON_TEXT_KEY][-1]["description"]


def test_table_column_limit_counts_spans_cumulatively_and_marks_the_unread_cells():
    def read(*spans):
        table = {"type": "table", "cells": [[{"text": str(span), "colspan": span} for span in spans]]}
        return extract_rich_message({"blocks": [table, _paragraph("after")]})

    valid = read(19, 1)
    assert valid.text == "19\n1\nafter" and not valid.incomplete
    assert "row 1: L1 (19 columns) | L2" in valid.layout

    overflow = read(19, 2)
    assert overflow.text == "19" and overflow.incomplete
    assert "row 1: L1 (19 columns) | remaining cells not read" in overflow.layout
    assert "more than 20 columns" in overflow.non_text[-1][1]

    overflow = read(21)
    assert overflow.text == "" and overflow.incomplete
    assert "row 1: remaining cells not read" in overflow.layout
    assert "no cells" not in overflow.layout


def _formatted(text, depth):
    for level in range(depth):
        text = {"type": "bold" if level % 2 else "italic", "text": [text]}
    return text


def test_depth_limited_table_cells_and_inline_buttons_only_project_text_they_read():
    unread = _formatted("unread", 16)
    table = {"type": "table", "cells": [[{}, {"text": unread}, {"text": ["Kept", unread]}]]}
    inline = {"type": "button", "button": {"text": ["Partial", unread], "disabled": {}}}
    content = extract_rich_message({"blocks": [table, _paragraph("Tap ", inline)]})
    assert content.text == "Kept\nTap Partial"
    assert "row 1: – | ? (text incomplete) | L1 (text incomplete)" in content.layout
    assert content.non_text == (("rich_message", "Telegram rich message not read in full: "
                                "content nested deeper than 16 levels is not shown"),)


def test_formatting_at_full_depth_is_read_whole_in_a_full_table_and_a_full_text():
    # 499 rows of 20 cells, each one letter under 12 formatting levels: the table and its rows are 500 blocks.
    letters = [chr(ord("a") + n % 26) for n in range(9980)]
    # Reuse the read-only formatting trees; the reader must still visit every occurrence.
    formatted = {letter: _formatted(letter, 12) for letter in set(letters)}
    rows = [[{"text": formatted[letters[20 * row + column]]} for column in range(20)] for row in range(499)]
    event = _event(_update(1, rich_message={"blocks": [{"type": "table", "cells": rows}]}))
    assert event.text.split("\n") == letters
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": LAYOUT + (
        "L1-9980 table of 499 rows (rows 1-499: L1-9980, 20 one-line cells per row)")}]

    # 32768 characters, each under 15 formatting levels inside its paragraph: the deepest Telegram allows.
    content = extract_rich_message({"blocks": [_paragraph(*([_formatted("y", 15)] * 32768))]})
    assert content.text == "y" * 32768 and content.non_text == ()


def test_too_many_parts_in_any_array_end_reading_and_keep_the_text_before(monkeypatch):
    nested = []
    for _ in range(3000):
        nested = [nested]
    floods = [
        _paragraph([[]] * 3000), _paragraph(nested), {"type": "table", "cells": [[None] * 20] * 120},
        {"type": "list", "items": [None] * 3000}, {"type": "buttons", "buttons": [None] * 3000},
        {"type": "photo", "photo": [None] * 3000}, {"type": "collage", "blocks": [None] * 3000},
    ]
    stopped = "Telegram rich message not read in full: too many parts to read, so the text ends at L1"
    with monkeypatch.context() as patch:
        patch.setattr(rich_message, "_MAX_PARTS", 2000)
        for flood in floods:
            content = extract_rich_message({"blocks": [_paragraph("Kept"), flood, _paragraph("Never read")]})
            assert content.text == "Kept" and content.media_specs == ()
            assert content.non_text[-1][1].startswith(stopped)
    content = extract_rich_message({"blocks": [_paragraph("Kept"), _paragraph([[]] * rich_message._MAX_PARTS)]})
    assert content.text == "Kept" and content.non_text == (("rich_message", stopped),)


class _Unscanned(str):
    """A piece longer than any text may be: reading refuses it before encoding or scanning it."""

    def encode(self, *args, **kwargs):
        raise AssertionError("an overlong piece was encoded")

    def count(self, *args):
        raise AssertionError("an overlong piece was scanned")


def test_a_piece_past_the_character_limit_is_refused_before_it_is_encoded():
    content = extract_rich_message({"blocks": [_paragraph("Short"), _paragraph(_Unscanned("a" * 40000))]})
    assert content.text == "Short"
    assert content.non_text == (("rich_message", "Telegram rich message not read in full: more than 32768 "
                                                 "characters, so the text ends at L1"),)


def _details(block, depth):
    for _ in range(depth):
        block = {"type": "details", "summary": "abc", "blocks": [block]}
    return block


@pytest.mark.parametrize("count, pages", [(80, 1), (240, 2)])
def test_overflowing_checklist_keeps_every_state_and_line_in_the_event(count, pages):
    checklist = {"type": "list", "items": [
        {"has_checkbox": True, "is_checked": number == 40, "blocks": [_paragraph(f"Task {number}")]}
        for number in range(1, count + 1)
    ]}
    event = _event(_update(rich_message={"blocks": [_details(checklist, 1)]}))
    layout, *apart = [item["description"] for item in event.message[NON_TEXT_KEY]]
    assert len(apart) == pages and all(page.startswith(CHECKBOXES_APART) and len(page) <= 3800 for page in apart)
    assert "more items" in layout and "checked L41" not in layout
    assert "checkbox 40: L41 checked" in "; ".join(apart)
    lines = re.findall(r"\b(checked|unchecked) L(\d+)\b", layout)
    lines += [(state, line) for line, state in re.findall(r"checkbox \d+: L(\d+) (checked|unchecked)", "; ".join(apart))]
    assert sorted((int(line), state) for state, line in lines) == [
        (number + 1, "checked" if number == 40 else "unchecked") for number in range(1, count + 1)]


def test_wholly_omitted_container_keeps_nested_textless_and_multiline_checkboxes():
    inner = {"type": "list", "items": [
        {"has_checkbox": True, "is_checked": True, "blocks": []},
        {"has_checkbox": True, "blocks": []},
        {"has_checkbox": True, "blocks": [_paragraph("two\nlines")]},
    ]}
    outer = {"type": "list", "items": [{"has_checkbox": True, "blocks": [inner]}]}
    heading = {"type": "heading", "size": 2, "text": "Section"}
    content = extract_rich_message({"blocks": [*([heading] * 130), _details(outer, 2), *([heading] * 130)]})
    assert "more blocks" in content.layout and "details" not in content.layout
    assert content.non_text == (("rich_message", CHECKBOXES_APART + (
        "checkbox 1: L133-134 unchecked; checkbox 2: after L132 checked; "
        "checkbox 3: after L132 unchecked; checkbox 4: L133-134 unchecked")),)


def test_a_table_keeps_its_last_row_in_the_layout_or_in_a_description_apart():
    headers = {"type": "table", "cells": [[{"text": "abc", "is_header": True}] * 20 for _ in range(8)]}
    event = _event(_update(1, rich_message={"blocks": [_details(headers, 5)]}))
    assert event.text.split("\n") == ["abc"] * 165
    chain = "L6-165 table of 8 rows (rows 1-8 header: L6-165, 20 one-line cells per row)"
    for level in range(5, 0, -1):
        chain = f"L{level}-165 details (summary L{level}; collapsed; {chain})"
    assert event.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": LAYOUT + chain}]

    # One header column prevents grouping regular runs; nested details give the table a smaller share.
    mixed = {"type": "table", "cells": [[{"text": "abc", "is_header": column == 0} for column in range(20)]
                                        for _ in range(8)]}
    event = _event(_update(2, rich_message={"blocks": [_details(mixed, 6)]}))
    layout, apart = [item["description"] for item in event.message[NON_TEXT_KEY]]
    assert layout.startswith(LAYOUT + "L1-166 details (summary L1; collapsed; ")
    assert apart.startswith(APART + "L7-166 table 1 of 8 rows (")
    for n in range(1, 9):
        first = 7 + 20 * (n - 1)
        assert f"row {n}: L{first} (header) | " + " | ".join(f"L{i}" for i in range(first + 1, first + 20)) in apart

    # 166 tables: the layout keeps those at both ends, the rest are described apart, each table once.
    tables = [{"type": "table", "cells": [[{"text": f"{n}a"}, {"text": f"{n}b"}], [{"text": f"{n}c"}, {}]]}
              for n in range(1, 167)]
    event = _event(_update(3, rich_message={"blocks": tables}))
    layout, *apart = [item["description"] for item in event.message[NON_TEXT_KEY]]
    assert len(apart) == 2 and all(len(item) <= 3800 for item in [layout, *apart])
    assert layout.startswith(LAYOUT) and all(item.startswith(APART) for item in apart)
    last_rows = [[int(line) for line in re.findall(r"row 2: L(\d+) \| –", item)] for item in [layout, *apart]]
    assert sorted(sum(last_rows, [])) == list(range(3, 499, 3))
    [(count, first, last)] = re.findall(r"(\d+) more blocks \(L(\d+)-(\d+)\) not described here", layout)
    assert sum(last_rows[1:], []) == list(range(int(first) + 2, int(last) + 1, 3))
    assert int(count) == len(sum(last_rows[1:], []))


def test_two_nested_tables_at_the_same_line_keep_distinct_continuations_and_spans():
    a = _cells(*[""] * 17)
    b = _cells(*[""] * 17)
    a[0].update(is_header=True, colspan=2, rowspan=2)
    b[1].update(is_header=True, colspan=2, rowspan=2)
    first = {"type": "table", "cells": [a, _cells(*[""] * 17)] * 30}
    second = {"type": "table", "cells": [b, _cells(*[""] * 17)] * 30}
    rich = {"blocks": [{"type": "blockquote", "blocks": [first, second]}]}
    event = _event(_update(rich_message=rich))
    assert event.text == ""
    layout, *apart = [item["description"] for item in event.message[NON_TEXT_KEY]]
    assert all(len(page) <= 3800 for page in apart)
    assert all(f"table {n} of 60 rows at the start (rows described separately)" in layout for n in (1, 2))
    records = re.split(r"table (\d) of 60 rows at the start \(", "; ".join(apart))
    table_ids, chunks = records[1::2], records[2::2]
    assert table_ids == sorted(table_ids) and table_ids.count("1") > 1 and table_ids.count("2") > 1
    for table_id, beginning in (("1", "– (header, 2 columns, 2 rows) | –"),
                                ("2", "– | – (header, 2 columns, 2 rows)")):
        combined = "; ".join(chunk for key, chunk in zip(table_ids, chunks) if key == table_id)
        assert [int(n) for n in re.findall(r"\brow (\d+): ", combined)] == list(range(1, 61))
        assert f"row 45: {beginning} |" in combined


def test_mentions_and_entities_come_only_from_the_words_of_the_event_text():
    stray = {"blocks": [_paragraph({"type": "text_mention", "text": "Bot", "user": BOT})]}
    bot_by_id = [{"type": "text_mention", "offset": 0, "length": 3, "user": BOT}]
    bold = [{"type": "bold", "offset": 0, "length": 7}]
    visible = _event(_update(1, text="Visible text", entities=bold, caption_entities=bot_by_id, rich_message=stray))
    assert visible.facts == ["any_message"]  # neither the article's mention nor the other source's entity
    assert visible.message["entities"] == bold and visible.message["caption_entities"] == bot_by_id
    assert visible.message[NON_TEXT_KEY] == [{"kind": "rich_message", "description": "Bot"}]
    photo = [{"file_id": "p", "file_unique_id": "up"}]
    captioned = _event(_update(2, caption="Photo", photo=photo, entities=bot_by_id, rich_message=stray))
    assert captioned.facts == ["any_message"] and captioned.message["entities"] == bot_by_id

    own = [
        _update(3, text="🍝 @test_bot", entities=[{"type": "mention", "offset": 3, "length": 9}]),
        _update(4, caption="Hi @Test_Bot", photo=photo, caption_entities=[{"type": "mention", "offset": 3, "length": 9}]),
        _update(5, text="Bot, look", entities=bot_by_id, rich_message=stray),
    ]
    assert all("mention" in _event(update).facts for update in own)

    article = {"blocks": [_paragraph("See ", {"type": "url", "text": "Menu", "url": MENU})]}
    link = [{"type": "text_link", "offset": 4, "length": 4, "url": MENU}]
    event = _event(_update(6, entities=bot_by_id, caption_entities=bot_by_id, rich_message=article, reply_to_message={
        "message_id": 1001, "date": 1_700_000_000, "chat": dict(CHAT),
        "from": {"id": 10001, "is_bot": False, "first_name": "Alice"}, "caption_entities": bot_by_id,
        "rich_message": article}))
    assert event.text == "See Menu" and event.facts == ["any_message"]
    assert event.message["entities"] == link and "caption_entities" not in event.message
    reply = event.message["reply_to_message"]
    assert reply["entities"] == link and "caption_entities" not in reply
