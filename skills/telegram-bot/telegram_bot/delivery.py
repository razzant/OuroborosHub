"""Exact provider-send observations for the existing outbox."""

import re
import unicodedata
from pathlib import Path

from . import forwarding
from .events import _reaction_values
from .formatting import _telegram_html_to_plain


BLANK_TEXT = "Nothing was sent: the rendered text is blank."
BLANK_CAPTION = ("The rendered caption is blank. Give links a label, use markdown=false for literal text, "
                 "or omit the caption.")


def has_visible_text(text: str, parse_mode: str = "") -> bool:
    """Check the label without altering the text, including controls inside emoji."""
    if parse_mode == "HTML":
        # The formatter emits a literal '">', even when the URL contains quotes or emphasis tags.
        text = _telegram_html_to_plain(re.sub(r'<a href=".*?">', "", text, flags=re.DOTALL))
    return any(not char.isspace() and unicodedata.category(char) not in {"Cc", "Cf"}
               and not ("\u180b" <= char <= "\u180f" or "\ufe00" <= char <= "\ufe0f"
                        or "\U000e0100" <= char <= "\U000e01ef") for char in text)


def blank_message(chunks: list) -> bool:
    return not any(has_visible_text(chunk.get("text", ""), chunk.get("parse_mode", "")) for chunk in chunks)


def blank_caption(source: str, rendered: dict) -> bool:
    """An omitted caption is fine. A supplied caption must still have words on the wire."""
    return bool(source) and not has_visible_text(rendered.get("text", ""), rendered.get("parse_mode", ""))


def names_message(answer):
    """Telegram's answer to a send names the message it created: a positive integer ``message_id``.

    The one test of a confirmed message, for the outbox's decisions, its receipts and its reports; nothing else in the
    answer is checked. An answer that fails it stays in the row as stored, and confirms nothing.
    """
    message_id = answer.get("message_id") if isinstance(answer, dict) else None
    return type(message_id) is int and message_id > 0


def stored_answers(payload):
    """The answers a send row stored (text chunks in ``_sent_messages``, a file's or an album's in ``_sent_media``),
    as (confirmed messages, other answers kept as stored); ``None`` when the row stored no answer."""
    for key in ("_sent_messages", "_sent_media"):
        if key in payload:
            stored = payload[key] if isinstance(payload[key], list) else [payload[key]]
            return ([answer for answer in stored if names_message(answer)],
                    [answer for answer in stored if not names_message(answer)])
    return None


def tool_origin(ctx):
    origin = {"kind": "tool"}
    if getattr(ctx, "task_id", None):
        origin["task_id"] = str(ctx.task_id)
    metadata = getattr(ctx, "task_metadata", None) or {}
    event = (metadata.get("presence") or {}).get("event") or {}
    if event.get("source_event_id"):
        origin["source_event_id"] = str(event["source_event_id"])
    return origin


# A Host without presence_explicit_completion could count the report as speech; the provider receipt stays local.
REACTION_HISTORY_UNAVAILABLE = "Held: Ouroboros records this reaction after an update."
# An earlier version's report that does not state its message and values; it never reaches Host history.
REACTION_REPORT_UNREADABLE = "Held: Ouroboros will not record this reaction."


def _reaction_fact(values, target, state):
    """A set says what was asked for. Telegram does not say what it replaced, so nothing here does."""
    return {"schema_version": 1, "operation": "set", "new": values, "target": target,
            **({"effect": "applied"} if state in {"delivered", "accepted"} else {})}


def _reaction_receipt(payload, state):
    parameters = payload.get("parameters") or {}
    return _reaction_fact(_reaction_values(parameters.get("reaction")), payload.get("_reaction_target") or {
        "message_id": str(parameters.get("message_id") or ""), "resolution": "unresolved"}, state)


def _album(payload):
    """Telegram moves a reaction on an album member to the album's first undeleted one and answers only True.

    So the fact keeps the requested message, and which member took it stays unknown. Only a retained
    record names the album; other targets say nothing either way.
    """
    group = payload.get("_reaction_album")
    return {"album": {"media_group_id": group, "effective_message_id": "unknown"}} if group else {}


def reaction_receipt(payload):
    """The local provider receipt of a set Telegram confirmed."""
    return {"kind": "operation", "method": payload["method"], "result": payload["_operation_result"],
            "effect": "applied", **_album(payload)}


def is_reaction_report(report):
    """A frozen report of a reaction, in today's typed shape or an earlier version's list."""
    message = report.get("message")
    return isinstance(message, dict) and (message.get("method") == "setMessageReaction"
                                          or (message.get("kind") == "operation" and "reaction" in message))


def typed_reaction_report(report):
    """What a Host that reads typed actions may receive, from this report's own retained facts.

    An earlier version froze ``reaction`` as Telegram's list. Its message and values are exact, and
    its topic was never recorded, so the target stays unresolved. ``None`` when the facts do not say.
    The stored report is not changed.
    """
    message = report["message"]
    reaction, target = message.get("reaction"), message.get("target_message_id")
    if isinstance(reaction, dict):
        return report if reaction.get("schema_version") == 1 else None
    if not isinstance(reaction, list) or type(target) not in (int, str) or not str(target).strip():
        return None
    values = _reaction_values(reaction)
    if len(values) != len(reaction):
        return None
    fact = _reaction_fact(values, {"message_id": str(target), "resolution": "unresolved"}, report.get("state"))
    return {**report, "message": {**message, "reaction": fact}}


def undelivered_words(payload):
    """(words, format) of a send that Telegram has not confirmed: all of them as they were written, or, once a part of
    a long text is confirmed, the rest as people would have read it. A file's words are its caption."""
    chunks, confirmed = payload.get("_rendered_chunks"), (stored_answers(payload) or ([], []))[0]
    if chunks and confirmed:
        return "\n\n".join(_telegram_html_to_plain(chunk["text"]) if chunk["parse_mode"] else chunk["text"]
                           for chunk in chunks[len(confirmed):]).strip(), "plain"
    words = payload.get("text") or payload.get("caption") or "\n".join(
        item["caption"] for item in payload.get("items") or () if item.get("caption"))
    return str(words), "markdown" if words and payload.get("markdown") else "plain" if words else ""


def delivery_report(delivery_id, payload, *, part_id, state, receipt=None, text="", fmt="", error="", reposted=None):
    reporting = payload.get("_reporting") or {}
    if reporting.get("version") != 1:
        return None
    reaction = payload.get("kind") == "operation" and payload.get("method") == "setMessageReaction"
    if reaction and reporting.get("explicit_completion") != 1:
        # A Host without it may count this receipt as speech and drop the later answer. The
        # provider receipt stays local; edits and sends keep reporting as they always have.
        return None
    if payload.get("kind") == forwarding.FORWARD_KIND:
        # The outbox has projected Telegram's answer once; the report's text is only what this bot itself wrote there.
        message, text = forwarding.report_message(payload, reposted, part_id), forwarding.own_words(payload)
        if error:
            message.update(error=error, confirmed_parts=len(forwarding.confirmed_messages(payload)))
        return _report(delivery_id, payload, reporting, part_id, state, text, "plain" if text else "", message)
    if error:
        text, fmt = undelivered_words(payload)
    receipt = receipt or {}
    wire = receipt.get("_delivery") or {}
    message = {"kind": payload.get("kind", "message")}
    for key in ("message_id", "date", "entities", "caption_entities", "photo", "document", "video", "audio", "voice",
                "animation", "media_group_id"):
        if key in receipt:
            message[key] = receipt[key]
    if payload.get("file_path"):
        message["file_name"] = Path(payload["file_path"]).name
    if payload.get("reply_to_message_id"):
        message["reply_to_message_id"] = payload["reply_to_message_id"]
    if payload.get("kind") == "operation":
        message["method"] = str(payload.get("method") or "")
        message["target_message_id"] = (payload.get("parameters") or {}).get("message_id")
        if payload.get("method") == "editMessageText":
            message["replacement_text"] = str(payload.get("text") or "")
        if payload.get("method") == "editMessageCaption" and state == "delivered":
            # A confirmed full Message carries the visible caption (or omits it for a clear). The prior caption
            # comes from this bot's records; Telegram's answer does not attest to what it replaced.
            message["replacement_caption"] = receipt.get("caption", "")
            message["caption_cleared"] = (payload.get("parameters") or {}).get("caption") == ""
            message.update(payload.get("_caption_before") or {})
        if reaction:
            message["reaction"] = _reaction_receipt(payload, state)
            message.update(_album(payload))
        if payload.get("original_delivery_id"):
            message["original_delivery_id"] = str(payload["original_delivery_id"])
    if error:
        # Only stored answers that name their message count; an earlier version's empty answer stays in the row.
        message.update(error=error, confirmed_parts=len((stored_answers(payload) or ([], []))[0]))
    operation = payload.get("kind") == "operation"
    return _report(delivery_id, payload, reporting, part_id, state, "" if operation else wire.get("text", text),
                   "" if operation else wire.get("format", fmt), message)


def _report(delivery_id, payload, reporting, part_id, state, text, fmt, message):
    return {
        "schema_version": 1, "delivery_id": delivery_id, "part_id": str(part_id),
        "state": state, "provider": "telegram", "account_id": str(reporting.get("account_id") or ""),
        "conversation_id": str(payload["chat_id"]), "thread_id": str(payload.get("topic_id") or ""),
        "text": text, "format": fmt,
        "message": message, "origin": reporting.get("origin") or {"kind": "automatic"},
    }
