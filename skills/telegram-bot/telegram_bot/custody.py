"""SQLite custody for Telegram provider updates and deliveries."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Sequence, Any, Dict, Iterator, List, Optional, Tuple

from . import discovery, forwarding, outbox_files, unheard
from .delivery import delivery_report, stored_answers
from .events import ALBUM_POSITION_KEY, TelegramEvent
from .formatting import prepare_text
from .owner_feed import OWNER_BOT_SUBDIR, canonical_bot_id
from .senders import ANCHOR, SENDER_FILTERED, normalized_chat


class InboxLeaseLost(RuntimeError):
    """This inbox claim was released or replaced."""


@dataclass(frozen=True)
class InboxLease:
    event_id: str
    payload: Dict[str, Any]
    attempts: int
    place_binding: Optional[Dict[str, Any]] = None
    # The person the update as Telegram sent it proved ("" none), kept beside the event (inbox.sender_proof), never in
    # it; ``None`` for a row an earlier version stored (senders.event_sender).
    sender_proof: Optional[str] = None
    lease_until: float = 0.0
    # The Host is expected to start a turn for it (claim_inbox), so it keeps to the line while there is no room.
    needs_turn: bool = False
    # Not its turn yet, only an early step (claim_unrecorded): ``hearing`` or ``record``; "" is its ordinary request.
    early: str = ""


@dataclass(frozen=True)
class OutboxLease:
    delivery_id: str
    payload: Dict[str, Any]
    attempts: int
    # An earlier attempt may have reached Telegram: it ended with no answer (stale lease, restart or cancel), or
    # 0.9.0 made it and kept no proof that it did nothing.
    previous_unanswered: bool = False
    # A send row (text, file or album): an earlier attempt left no reliable proof that it did nothing, so it may
    # have reached Telegram (see claim_outbox).
    unrecorded_attempt: bool = False
    # The guarded sender must enforce the stored condition, even if it cannot read it from the payload.
    conditional: bool = False


@dataclass(frozen=True)
class WorkLease:
    event_id: str
    binding_id: str
    work_ref: str
    event: Dict[str, Any]
    attempts: int
    role: str = "deferred"


# One row per observed Host reference. ``deferred`` is a successful handoff's
# work; ``turn`` is a retained event's original attempt and ``child`` real
# admitted work of that event. Each is leased, polled and settled on its own.
_PRESENCE_WORK_TABLE = """
CREATE TABLE IF NOT EXISTS {name}(
    work_ref TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    binding_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'deferred' CHECK(role IN ('deferred','turn','child')),
    event_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(
        state IN ('pending','leased','completed','failed','cancelled')
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL,
    lease_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    completed_at REAL,
    last_error TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(event_id) REFERENCES inbox(event_id)
)"""


# An older worker can neither claim nor requeue either private state.
_OUTBOX_PENDING = "('pending','direct_pending')"
_OUTBOX_LEASED = "('leased','direct_leased')"
_OUTBOX_REQUEUE = "CASE state WHEN 'direct_leased' THEN 'direct_pending' ELSE 'pending' END"
_OUTBOX_TABLE = """
CREATE TABLE {name}(
    delivery_id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(
        state IN ('pending','leased','direct_pending','direct_leased','delivered','failed')
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL,
    lease_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    delivered_at REAL,
    failed_at REAL,
    provider_receipt_json TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    reports_json TEXT NOT NULL DEFAULT '[]',
    report_due_at REAL NOT NULL DEFAULT 0,
    transfer_json TEXT NOT NULL DEFAULT '',
    hold_kind TEXT NOT NULL DEFAULT '',
    hold_kind_due REAL NOT NULL DEFAULT 0,
    answered INTEGER NOT NULL DEFAULT 0
)"""


# The retained answer to "which conversation is this message in, who wrote it and what did it
# say", by exact account, chat and message. Own messages live only in outbox JSON, so nothing
# else can answer it without scanning. Rows older than this table stay unknown, never guessed.
_MESSAGES_TABLE = """
CREATE TABLE IF NOT EXISTS telegram_messages(
    account_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    topic_id TEXT NOT NULL DEFAULT '',
    chat_forum INTEGER,
    author_id TEXT NOT NULL DEFAULT '',
    author_name TEXT NOT NULL DEFAULT '',
    is_self INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '',
    media_group_id TEXT NOT NULL DEFAULT '',
    source_json TEXT NOT NULL DEFAULT '',
    source_recorded_at REAL NOT NULL DEFAULT 0,
    author_is_person INTEGER,
    PRIMARY KEY(account_id, chat_id, message_id)
)"""
# 0.15.0: what the bot last saw (forwarding.py), and the local time of its last direct send/edit confirmation.
# Every earlier version writes rows with _REMEMBER_MESSAGE, whose REPLACE leaves both at their defaults: a message an
# earlier version recorded again has no description and cannot be reposted until this version records it again. Only
# the separate bot's store records them: the owner bot's store never reposts (CustodyStore.owner_bot).
_MESSAGE_SOURCE_COLUMNS = (("source_json", "TEXT NOT NULL DEFAULT ''"), ("source_recorded_at", "REAL NOT NULL DEFAULT 0"),
                           ("author_is_person", "INTEGER"))
# A private message outside a topic records no forum fact, so the newest row that does is found without reading those.
_MESSAGES_FORUM_INDEX = """
CREATE INDEX IF NOT EXISTS telegram_messages_forum
    ON telegram_messages(account_id, chat_id, message_id) WHERE chat_forum IS NOT NULL"""
# An album member's place counts only that album's earlier members, not the chat's history; album rows only.
# The query repeats the index's media_group_id<>'' term: without it SQLite cannot use a partial index.
_MESSAGES_ALBUM_INDEX = """
CREATE INDEX IF NOT EXISTS telegram_messages_album
    ON telegram_messages(account_id, chat_id, media_group_id, message_id) WHERE media_group_id<>''"""
_ALBUM_EARLIER = ("SELECT COUNT(*) FROM telegram_messages WHERE account_id=? AND chat_id=? AND media_group_id=? "
                  "AND media_group_id<>'' AND message_id<?")
_REMEMBER_MESSAGE = """
INSERT OR REPLACE INTO telegram_messages(
    account_id, chat_id, message_id, topic_id, chat_forum, author_id, author_name, is_self, text, media_group_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
_REMEMBER_SOURCE = """
INSERT OR REPLACE INTO telegram_messages(
    account_id, chat_id, message_id, topic_id, chat_forum, author_id, author_name, is_self, text, media_group_id,
    source_json, source_recorded_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
# Only the forum route of a skipped message or edit on either bot
# (CustodyStore.commit_update ``route``): no words, author or description, so it proves no person. A record of the
# message already kept stays as it is.
_REMEMBER_ROUTE = ("INSERT OR IGNORE INTO telegram_messages(account_id, chat_id, message_id, topic_id, chat_forum) "
                   "VALUES (?, ?, ?, ?, 1)")
# A message's author ID alone does not distinguish a person from a bot. Both feeds retain this fact, independently
# of the description used for reposts. Older writers leave it NULL, which proves no individual sender.
_REMEMBER_RECEIVED = """
INSERT OR REPLACE INTO telegram_messages(
    account_id, chat_id, message_id, topic_id, chat_forum, author_id, author_name, is_self, text, media_group_id,
    source_json, source_recorded_at, author_is_person
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
# The current provider call, stored before dispatch and removed only with its accepted result or proven refusal.
# An open marker may have reached Telegram and is not replayed (runtime.py).
CALL_STARTED = "_call_started"
# The bot's own text and caption edits of chosen messages of one chat, through an index of edit
# rows only: reactions and other operations are never read. A query repeats the index's three row terms, without which
# SQLite cannot use a partial index.
_EDIT_ROWS = ("delivery_id>='telegram-operation:' AND delivery_id<'telegram-operation;' "
              f"AND json_extract(payload_json,'$.method') IN {forwarding.EDIT_METHODS}")
# An edit's chat as _chat_key names it, however its request spelled the number ("0100500" and "100500" are one chat);
# zero and anything not a number keep their exact spelling, as in _chat_key.
_EDIT_CHAT = "CAST(json_extract(payload_json,'$.parameters.chat_id') AS TEXT)"
_EDIT_CHAT_KEY = (
    f"CASE WHEN {_EDIT_CHAT}<>'' AND trim({_EDIT_CHAT},'0123456789')='' AND ltrim({_EDIT_CHAT},'0')<>'' "
    f"THEN ltrim({_EDIT_CHAT},'0') "
    f"WHEN substr({_EDIT_CHAT},1,1)='-' AND trim(substr({_EDIT_CHAT},2),'0123456789')='' "
    f"AND ltrim(substr({_EDIT_CHAT},2),'0')<>'' THEN '-'||ltrim(substr({_EDIT_CHAT},2),'0') "
    f"ELSE {_EDIT_CHAT} END")
_OUTBOX_EDITS_INDEX = ("CREATE INDEX IF NOT EXISTS outbox_text_caption_edits ON outbox("
                       f"{_EDIT_CHAT_KEY}, "
                       f"json_extract(payload_json,'$.parameters.message_id')) WHERE {_EDIT_ROWS}")
_EDITS_OF_MESSAGES = (
    "SELECT rowid, state, delivered_at, failed_at, json_extract(payload_json,'$.parameters.message_id') AS message_id, "
    "IFNULL(json_extract(payload_json,'$._terminal_outcome'),'') AS outcome, "
    f"json_extract(payload_json,'$.{forwarding.EDIT_REFRESHED}') AS refreshed, "
    f"json_extract(payload_json,'$.{forwarding.EDIT_BEGUN}') AS begun, "
    f"json_extract(payload_json,'$.{forwarding.EDIT_UNKNOWN}') AS unknown, "
    f"json_type(payload_json,'$.{CALL_STARTED}') AS call_started, "
    "json_extract(payload_json,'$.chat_id') AS lane_chat, "
    "CAST(COALESCE(json_extract(payload_json,'$.topic_id'),'') AS TEXT) AS lane_topic "
    f"FROM outbox WHERE {_EDIT_ROWS} "
    f"AND {_EDIT_CHAT_KEY}=? "
    "AND json_extract(payload_json,'$.parameters.message_id') IN ({marks}) "
    # Only a private chat's message IDs are bot-local. Keep the existing explicit-account scope for groups/channels.
    "AND COALESCE(CASE WHEN ? THEN COALESCE("
    "NULLIF(json_extract(payload_json,'$.account_id'),''), CASE "
    # Before a claim handles them, mixed or multiple unmarked attempts cannot be scoped by the latest report.
    "WHEN attempts>MAX(1,COALESCE(json_extract(payload_json,'$._attempts_marked'),0)) THEN NULL "
    f"WHEN json_extract(payload_json,'$.{forwarding.EDIT_UNKNOWN}') THEN "
    f"NULLIF(json_extract(payload_json,'$.{forwarding.EDIT_ACCOUNT}'),'') ELSE COALESCE("
    f"NULLIF(json_extract(payload_json,'$.{forwarding.EDIT_ACCOUNT}'),''), "
    "NULLIF(json_extract(payload_json,'$._reporting.account_id'),'')) END) "
    "ELSE json_extract(payload_json,'$.account_id') END,'') IN ('', ?)")
_ALBUM_MEMBERS = ("SELECT message_id FROM telegram_messages WHERE account_id=? AND chat_id=? AND media_group_id=? "
                  "AND media_group_id<>'' ORDER BY message_id")
# One row per attachment whose download failed: how often while Telegram answered the bot (own_failures, from
# first_failed_at) and the newest failure of any kind. The runtime turns it into a terminal record (runtime.py).
_DOWNLOAD_FAILURES_TABLE = """
CREATE TABLE IF NOT EXISTS download_failures(
    event_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    own_failures INTEGER NOT NULL DEFAULT 0,
    first_failed_at REAL NOT NULL DEFAULT 0,
    last_failed_at REAL NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(event_id, ordinal)
)"""
# A model's request to show "typing…" in its turn's conversation. Not custody: the runtime empties it when it
# starts, so a request is never replayed after a restart, and nothing here is a receipt or a delivery.
_TYPING_TABLE = """
CREATE TABLE IF NOT EXISTS typing_requests(
    chat_id TEXT NOT NULL,
    topic_id TEXT NOT NULL DEFAULT '',
    turn_ref TEXT NOT NULL,
    source_event_id TEXT NOT NULL DEFAULT '',
    requested_at REAL NOT NULL,
    PRIMARY KEY(chat_id, topic_id, turn_ref)
)"""
# Rows with an unacknowledged report always have a due time, so acknowledged history is not expanded.
_HELD_REPORTS = (
    "SELECT COUNT(*) FROM outbox, json_each(outbox.reports_json) AS entry WHERE outbox.report_due_at>0 "
    "AND json_extract(entry.value,'$.acked')=0 AND json_extract(entry.value,'$.error') LIKE 'Held:%'"
)
# reaction.target.excerpt never exceeds this; the full words stay in message.target_lookup.
_REACTION_EXCERPT_CHARS = 500
# How an outbox attempt that got no answer is recorded; a provider refusal or a hold names itself instead.
_UNANSWERED_ATTEMPT = frozenset({"released_at_runtime_start", "worker_cancelled"})
# The attempts count a journaled row had when this version last claimed it. Each attempt of this version
# stores the call marker before Telegram can be asked, so while the count is unchanged the row's own record says
# whether it was. Attempts past it are another version's, such as 0.9.0 or 0.12.0 after a rollback, which store none.
REACTION_ATTEMPTS_MARKED = "_attempts_marked"
_STAMP_PATH = "$." + REACTION_ATTEMPTS_MARKED
# 0.12.1 also wrote the shared stamp, but could clear a file call's marker on a bare HTTP error
# or on the answer to a different request (redirect or plain-caption retry). Only this stamp
# accounts for file attempts made with strict replies. Keep the shared stamp for rollback readers.
_FILE_ATTEMPTS_MARKED = "_file_attempts_marked"
_FILE_STAMP_PATH = "$." + _FILE_ATTEMPTS_MARKED
# 0.9.0 stored no marker and kept only its newest attempt's error, in its client's words before Telegram's
# description. Only these prove that attempt did nothing: Telegram's 400, 401, 403, 404 or 429 to this call,
# or a failure before the call.
_UNMARKED_NO_EFFECT = re.compile(
    r"TelegramApiError: Telegram (?:setMessageReaction failed \((?:400|401|403|404|429)\)"
    r"|(?:getMe|deleteWebhook) failed \(\w+\)): |RuntimeError: telegram token is unavailable\Z")
_PREFLIGHT_NO_EFFECT = (r"TelegramApiError: Telegram (?:getMe|deleteWebhook) failed \(\w+\): "
                        r"|RuntimeError: telegram token is unavailable\Z")
_LEGACY_EDIT_NO_EFFECT = re.compile(
    r"TelegramApiError: Telegram editMessageText failed \((?:400|401|403|404|429)\): |" + _PREFLIGHT_NO_EFFECT)
# Keep the earlier text-send upgrade rule; file calls below require proof about the original upload.
_UNRECORDED_TEXT_NO_EFFECT = re.compile(
    r"TelegramApiError: Telegram (?:sendMessage failed \((?:400|401|403|404|429)\): |upload failed \(transport\): )"
    r"|(?:FileNotFoundError|IsADirectoryError|NotADirectoryError|PermissionError): |" + _PREFLIGHT_NO_EFFECT)
_LEGACY_FILE_PREFLIGHT_FAILURE = re.compile(
    _PREFLIGHT_NO_EFFECT + r"|PresenceHost(?:HTTP)?Error: |ValueError: the copy of ")
_LEGACY_FILE_BUILD_FAILURE = re.compile(
    r"Telegram(?:ApiError|RequestNotSent): Telegram upload failed \(transport\): "
    r"|(?:FileNotFoundError|IsADirectoryError|NotADirectoryError|PermissionError): ")
# The rows whose calls are recorded before they are made: text, every file kind (api.MEDIA_METHODS), albums and
# reposts (forwarding.py).
_FILE_SEND_KINDS = frozenset({"photo", "document", "video", "audio", "voice", "animation", "album"})
_SEND_KINDS = _FILE_SEND_KINDS | {"message", forwarding.FORWARD_KIND}
# An inbox row kept on a Host that cannot hold it as context-only; it is never submitted later.
REACTION_WITHHELD = "reaction_host_context_unavailable"
# An owner-bot inbox row that came through a bot the bridge no longer reads: the bridge confirmed another bot since, so
# it is neither downloaded nor handed over through that one. Ouroboros did not refuse it, so it is not counted as
# refused; the row keeps its own bot, place, revision and any file already fetched.
OWNER_BOT_CHANGED = "owner_bot_changed"
# The Widgets card lists terminal problems of the last day as attention; older ones are history in the totals.
RECENT_PROBLEM_WINDOW_S = 86400
# A mark 0.13.1 writes with a row's settlement (an inbox row's ``last_stage``, an outbox hold's ``hold_kind``) counts
# only while the row still has the ``available_at`` written with it (``last_stage_due`` / ``hold_kind_due``). After a
# rollback 0.13.0 claims and settles rows without touching the marks, and each of its releases, deferrals and holds
# writes a new available_at: its rows then read as unrecorded (plain waiting, an ordinary hold), never by a stale mark.
_STAGE = "(CASE WHEN last_stage_due=available_at THEN last_stage ELSE '' END)"
_STAGE_AT = "(CASE WHEN last_stage_due=available_at THEN last_stage_at ELSE 0 END)"
_HOLD_KIND = "(CASE WHEN hold_kind_due=available_at THEN hold_kind ELSE '' END)"
# A waiting inbox row whose last attempt failed and is retried by itself. Its stage says where that attempt stopped
# (written by release_inbox): "download" (an attachment from Telegram), "submit" (the handoff to Ouroboros) or ""
# (not recorded: a row from an older version, or a failure after the handoff answered). Not counted: a busy deferral
# ("deferred": defer_inbox gives the attempt back), a lease released at runtime start or by a cancelled worker.
_INBOX_RETRYING = (f"state='pending' AND attempts>0 AND {_STAGE}<>'deferred' "
                   "AND last_error NOT IN ('', 'released_at_runtime_start', 'worker_cancelled')")
INBOX_STAGES = frozenset({"download", "submit"})
# A failed outbox row's outcome is unknown when its payload marks _terminal_outcome uncertain (IFNULL: a row without the
# mark is a plain failure, never NULL in an aggregate).
_UNCERTAIN = "IFNULL(json_extract(payload_json,'$._terminal_outcome'),'')='uncertain'"


def _confirms(key: str) -> str:
    """SQL: the row's stored answers under ``key`` (a list, or one answer) name a message (delivery.names_message).

    Every branch checks a value's JSON type before reading inside it, and CASE (unlike AND/OR) fixes the order: an
    answer stored by any version (an object with a text caption, a bare string, a number, a list of mixed items) is
    read as "names no message", never handed to a JSON function as text, which SQLite refuses as malformed JSON.
    """
    return (f"CASE json_type(payload_json,'$.{key}') "
            f"WHEN 'array' THEN EXISTS(SELECT 1 FROM json_each(payload_json,'$.{key}') AS answer WHERE "
            f"CASE WHEN answer.type='object' THEN json_type(answer.value,'$.message_id')='integer' "
            f"AND json_extract(answer.value,'$.message_id')>0 ELSE 0 END) "
            f"WHEN 'object' THEN json_type(payload_json,'$.{key}.message_id')='integer' "
            f"AND json_extract(payload_json,'$.{key}.message_id')>0 "
            f"ELSE 0 END")


# Some part of the row was confirmed: its stored answers name a message, as delivery.stored_answers reads them
# (_sent_messages first, else _sent_media).
_PART_CONFIRMED = (f"CASE WHEN json_type(payload_json,'$._sent_messages') IS NOT NULL THEN ({_confirms('_sent_messages')}) "
                   f"ELSE ({_confirms('_sent_media')}) END")
# One pass over the failed sends, shared by the totals and the card: lifetime counts per kind, the counts within the
# recent window, and how many of those Telegram confirmed in part. The outcome mark is read once per row; the
# confirmed parts only for rows inside the window.
_FAILED_PASS = (
    "SELECT COUNT(*), IFNULL(SUM(u),0), IFNULL(SUM(r AND u=0),0), IFNULL(SUM(r AND u=1),0), "
    "IFNULL(SUM(r AND u=0 AND p),0), IFNULL(SUM(r AND u=1 AND p),0) FROM ("
    f"SELECT ({_UNCERTAIN}) AS u, IFNULL(failed_at>=?,0) AS r, "
    f"CASE WHEN failed_at>=? THEN ({_PART_CONFIRMED}) ELSE 0 END AS p FROM outbox WHERE state='failed')")
# The bot getMe last confirmed, for tools in processes whose runtime does not poll: "<token digest>:<bot id>".
# The digest ties it to that one token. The token itself is not stored, and this row is read only by confirmed_account.
_CONFIRMED_BOT = "confirmed_bot"


def _token_binding(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest() + ":"


def _chat_forum(chat_type: Any, is_forum: Any, topic_id: Any = "") -> Optional[int]:
    """1 has topics, 0 known not to, None when this record does not say.

    A private chat can have topics too, so its message outside one says nothing either way.
    """
    if is_forum is True or topic_id not in ("", None):
        return 1
    return 0 if chat_type in {"group", "supergroup", "channel"} else None


def _unmarked_reaction(payload: Dict[str, Any]) -> bool:
    """A reaction row whose record holds no send marker or result; one that does decides by it."""
    return (payload.get("kind") == "operation" and payload.get("method") == "setMessageReaction"
            and not {"_provider_call_started", "_operation_result"} & set(payload))


def recorded_calls(payload: Dict[str, Any]) -> bool:
    """A send row: text, a file or an album, whose provider calls this version records before making them.

    A row without ``kind`` is a text message. Edits, reactions and moderation keep their own handling unchanged.
    """
    return str(payload.get("kind") or "message") in _SEND_KINDS


def recorded_caption_edit(payload: Dict[str, Any]) -> bool:
    """A caption edit row (``editMessageCaption``, either bot): its provider call is recorded before dispatch, so a
    crash or restart after Telegram may have taken it ends the row ``uncertain`` instead of editing again."""
    return payload.get("kind") == "operation" and payload.get("method") == "editMessageCaption"


def caption_recorded_end(payload: Dict[str, Any], *, terminal_error: str = "") -> Tuple[str, Any]:
    """What the durable caption evidence says, even if a rolled-back worker wrote a different outcome."""
    if isinstance(payload.get("_operation_result"), dict):
        return "delivered", {"kind": "operation", "method": "editMessageCaption", "result": payload["_operation_result"]}
    if CALL_STARTED in payload:
        reason = terminal_error if payload.get("_terminal_outcome") == "uncertain" else ""
        return "uncertain", reason or "Telegram editMessageCaption has no confirmed answer; nothing is sent again."
    if payload.get(forwarding.CAPTION_REFUSED):
        return "failed", str(payload[forwarding.CAPTION_REFUSED])[:500]
    return "", None


def recorded_owner_mutation(payload: Dict[str, Any]) -> bool:
    """An owner-bot A edit or moderation row whose provider call is recorded before dispatch.

    Standalone B text edits and moderation keep their existing handling unchanged.
    Reactions (``setMessageReaction``) keep their own dedicated path.
    """
    if not isinstance(payload.get("_place_binding"), dict):
        return False
    kind = str(payload.get("kind") or "message")
    return kind == "moderation" or (kind == "operation" and payload.get("method") == "editMessageText")


def private_text_edit(payload: Dict[str, Any]) -> bool:
    """Private message IDs are relative to the bot, unlike group and channel message IDs."""
    return (payload.get("kind") == "operation" and payload.get("method") == "editMessageText"
            and str(payload.get("chat_id", "")).isdigit())


def _held_by(attempts: Optional[int]) -> tuple:
    """The lease predicate and its arguments; a write without an attempt cannot match a direct lease."""
    if attempts is None:
        return "state='leased'", ()
    return f"state IN {_OUTBOX_LEASED} AND attempts=?", (int(attempts),)


def _unproven_earlier_attempt(payload: Dict[str, Any], attempts: int, last_error: str, no_effect: "re.Pattern") -> bool:
    """Whether an attempt past this version's stamp may have reached Telegram.

    Attempts past the stamp were another version's, which kept only its newest error: one is judged by that error,
    and more than one cannot be. Decided before a claim clears that error, so no later failure can overwrite it.
    """
    stamp = payload.get(REACTION_ATTEMPTS_MARKED)
    other = attempts - (stamp if type(stamp) is int else 0)
    return not 0 <= other <= 1 or (other == 1 and not no_effect.match(last_error))


def _unproven_file_attempt(payload: Dict[str, Any], attempts: int, last_error: str) -> bool:
    """Whether a file call could have left under an earlier reader, even without its call marker."""
    stamp = payload.get(_FILE_ATTEMPTS_MARKED)
    other = attempts - (stamp if type(stamp) is int else 0)
    if other <= 0:
        return other < 0
    # Even the earlier runtimes persisted resolved reporting before sending. If still unresolved, no upload ran.
    if (payload.get("_reporting") or {}).get("version") == -1:
        return False
    if other != 1:
        return True  # a later preflight failure could have overwritten the only record of an earlier upload
    if _LEGACY_FILE_PREFLIGHT_FAILURE.match(last_error):
        return False
    if not _LEGACY_FILE_BUILD_FAILURE.match(last_error):
        return True  # a refusal string (even a plausible one), or a restart with no marker, is not proof
    # A 0.12.1 body build failure only proves no POST if it could not have occurred on the plain-caption retry.
    # The old client omitted empty captions (including their parse mode); any nonempty HTML could trigger a retry.
    if payload.get("kind") == "album":
        items, queued = payload.get("_rendered_items"), payload.get("items")
        if not isinstance(items, list) or not items or not isinstance(queued, list) or len(items) != len(queued):
            return True
        captions = [item.get("caption") if isinstance(item, dict) else None for item in items]
    else:
        captions = [payload.get("_rendered_caption")]
    return not all(
        isinstance(caption, dict) and isinstance(caption.get("text"), str)
        and (caption.get("parse_mode") == "" or (caption.get("parse_mode") == "HTML" and caption["text"] == ""))
        for caption in captions
    )


def _remember_event(conn: sqlite3.Connection, event: TelegramEvent, *, proof: Optional[str], describe: bool = True) -> None:
    """Retain a received message (or Telegram's later edit of it). ``describe`` also records its description for
    reposts, unless the one recorded is newer by Telegram's own times, or the stale mark of an ignored edit is not
    older (forwarding.replaces): a delayed update of an earlier edit then changes nothing."""
    actor = event.actor
    name = " ".join(part for part in (str(actor.get("first_name") or ""), str(actor.get("last_name") or "")) if part)
    row = (
        event.account_id, event.conversation_id, int(event.message["message_id"]), event.thread_id,
        _chat_forum(event.conversation.get("chat_type"), event.conversation.get("is_forum"), event.thread_id),
        str(actor.get("platform_actor_id") or ""),
        name or str((actor.get("sender_chat") or {}).get("title") or ""), 0, event.text,
        str(event.message.get("media_group_id") or ""),
    )
    person = bool(proof and proof == row[5])
    if not describe:
        conn.execute(_REMEMBER_RECEIVED, (*row, "", 0, person))
        return
    snapshot = forwarding.snapshot_from_event(event)
    held = _retained_message(conn, event.account_id, event.conversation_id, event.message["message_id"])
    retained = held["source_json"] if held is not None else ""
    if not forwarding.replaces(snapshot, retained):
        return  # a newer description, or a stale mark of a later ignored edit (_forget_message), stays
    if held is not None and held["is_self"]:
        # A sender_chat update neither proves nor erases the earlier exact send receipt. Keep the receipt's words
        # for reactions (a forward has none), and the incoming sender/content for the repost description.
        row = (*row[:5], held["author_id"], held["author_name"], 1, held["text"], row[9])
        snapshot["sender"]["self"] = True
        if forwarding.confirms_media_send(forwarding.read_snapshot(retained) or forwarding.read_stale(retained)):
            snapshot["confirmed_media_send"] = True
    conn.execute(_REMEMBER_RECEIVED, (*row, forwarding.snapshot_json(snapshot),
                                      held["source_recorded_at"] if held is not None else 0, person))


def _forget_message(conn: sqlite3.Connection, forget: Sequence[Any], *, describe: bool = True) -> None:
    """An edit that was not let in (senders.py), as ``(account, chat, message[, edit_date[, channel]])``: what is
    retained of that message's content is stale now and goes, even for a message of this bot's own that someone else
    changed (a channel admin can). Its topic and author stay, and so does whether it is this bot's own, with the words
    of its own send receipt (as _remember_event keeps them for reactions) and the time of its last direct confirmation.

    Where descriptions are kept (``describe``, the separate bot), a stale mark takes the description's place
    (forwarding.stale_json): Telegram's time of the edit, nothing of it. Until a description Telegram's times show later
    comes (forwarding.replaces), no delayed update and no late answer to this bot's own send or edit records an older
    one again, and no earlier send receipt stands in for it (caption_edit_target). A row an earlier version wrote has no
    mark and keeps that path. Nothing changes when Telegram's own times show the retained description newer than the
    edit, as a delayed update of an earlier edit is: an equal or unknown time drops it. A channel post with no row yet
    (``channel``) gets one with only the mark: the answer to this bot's own send of it may be stored after this update,
    and keeps the mark (_remember_own_send). Outside channels only a message's author edits it, so an ignored edit
    there never changes one of this bot's own."""
    account, chat, message = str(forget[0]), str(forget[1]), int(forget[2])
    edit_date = forget[3] if len(forget) > 3 and type(forget[3]) is int else None
    if not describe:
        conn.execute("UPDATE telegram_messages SET text='' WHERE account_id=? AND chat_id=? AND message_id=? "
                     "AND is_self=0", (account, chat, message))
        return
    held = _retained_message(conn, account, chat, message)
    if held is None:
        if len(forget) > 4 and forget[4] is True:
            conn.execute(_REMEMBER_SOURCE, (account, chat, message, "", _chat_forum("channel", None), "", "", 0, "",
                                            "", forwarding.stale_json(edit_date), 0))
        return
    previous = forwarding.read_snapshot(held["source_json"])
    then = forwarding.observed_at(previous) if previous is not None else None
    if then is not None and edit_date is not None and then > edit_date:
        return
    mark = forwarding.read_stale(held["source_json"])
    since = edit_date
    if mark is not None:
        # Stale until a description later than both edits: an unknown time stays unknown.
        earlier = mark[forwarding.STALE_SINCE]
        since = None if since is None or earlier is None else max(since, earlier)
    media_send = forwarding.confirms_media_send(previous) or forwarding.confirms_media_send(mark)
    conn.execute("UPDATE telegram_messages SET text=CASE WHEN is_self=1 THEN text ELSE '' END, source_json=? "
                 "WHERE account_id=? AND chat_id=? AND message_id=?",
                 (forwarding.stale_json(since, media_send=media_send), account, chat, message))


def _edit_state(edits: Sequence[sqlite3.Row], confirmed_at: float, *, after: Optional[tuple] = None) -> str:
    """Whether this bot's own edits of a message leave its recorded description current: ``settled``, ``changing``
    (an edit is queued or being sent) or ``unknown`` (after the description was recorded, an edit ended uncertain, one
    began without its answer being stored (forwarding.EDIT_UNKNOWN), or one was confirmed without the result
    recorded). ``after`` is the requesting outbox row as ``(rowid, (chat, topic))``: unfinished later edits in its
    own lane wait behind it (_claimable_outbox), and an edit never waits for its own row.
    Only a later directly confirmed snapshot clears an unknown edit; an update's local arrival time says nothing
    about when Telegram applied the edit that lost its answer."""
    state = "settled"
    for edit in edits:
        if edit["state"] not in ("delivered", "failed"):
            if after is not None and edit["rowid"] >= after[0] and (edit["lane_chat"], edit["lane_topic"]) == after[1]:
                continue
            return "changing"
        ended = (edit["delivered_at"] if edit["state"] == "delivered" else edit["failed_at"]) or 0
        if ended < confirmed_at:
            continue
        if edit["state"] == "delivered" and not edit["refreshed"]:
            state = "unknown"
        if edit["state"] == "failed" and (edit["outcome"] == "uncertain" or edit["begun"] or edit["unknown"]
                                          or edit["call_started"]):
            state = "unknown"
    return state


def _message_edits(conn: sqlite3.Connection, account_id: str, chat_id: str,
                   ids: Sequence[int]) -> Dict[int, List[sqlite3.Row]]:
    edits: Dict[int, List[sqlite3.Row]] = {}
    if ids:
        query = _EDITS_OF_MESSAGES.format(marks=",".join("?" * len(ids)))
        # An edit's request names the chat as its tool was given it; the index keys every spelling by the number.
        key = _chat_key(chat_id)
        for edit in conn.execute(query, (key, *ids, key.isdigit(), str(account_id))):
            edits.setdefault(int(edit["message_id"]), []).append(edit)
    return edits


def _outbox_lane(conn: sqlite3.Connection, delivery_id: str) -> Optional[tuple]:
    if not delivery_id:
        return None
    lane = conn.execute(
        "SELECT rowid, json_extract(payload_json,'$.chat_id') AS chat, "
        "CAST(COALESCE(json_extract(payload_json,'$.topic_id'),'') AS TEXT) AS topic "
        "FROM outbox WHERE delivery_id=?", (str(delivery_id),)).fetchone()
    return (lane["rowid"], (lane["chat"], lane["topic"])) if lane is not None else None


def _with_album_position(conn: sqlite3.Connection, event: TelegramEvent) -> TelegramEvent:
    """Its 1-based place among the album's members this bot received, which are retained one per committed update.

    Telegram delivers an album's members as separate updates in message order, possibly in different getUpdates
    batches; each is committed with its offset before the next is read, so the earlier members are already here.
    """
    group = str(event.message.get("media_group_id") or "")
    if not group:
        return event
    earlier = conn.execute(
        _ALBUM_EARLIER, (event.account_id, event.conversation_id, group, int(event.message["message_id"])),
    ).fetchone()[0]
    return replace(event, message={**event.message, ALBUM_POSITION_KEY: int(earlier) + 1})


def _chat_key(chat_id: Any) -> str:
    """A chat's key in telegram_messages: Telegram's own number, as its updates and answers name it, however a row's
    request spelled it (the tools accept leading zeroes: senders.normalized_chat)."""
    spelled = str(chat_id if chat_id is not None else "").strip()
    return normalized_chat(spelled) or spelled


def _chat_keys(chat_id: Any) -> Tuple[str, ...]:
    """The keys a message of this chat may be retained under, in order: its number, then, for a spelling with leading
    zeroes, that spelling, under which an earlier version stored this bot's own sends. Indexed reads, never a scan."""
    spelled = str(chat_id if chat_id is not None else "").strip()
    key = _chat_key(spelled)
    return (key,) if key == spelled else (key, spelled)


def _retained_message(conn: sqlite3.Connection, account_id: str, chat_id: str, message_id: Any) -> Optional[sqlite3.Row]:
    for key in _chat_keys(chat_id):
        row = conn.execute(
            "SELECT * FROM telegram_messages WHERE account_id=? AND chat_id=? AND message_id=?",
            (str(account_id), key, int(message_id)),
        ).fetchone()
        if row is not None:
            return row
    return None


def _legacy_send_media(conn: sqlite3.Connection, delivery_id: str, message: sqlite3.Row) -> Optional[Dict[str, Any]]:
    """One exact outbox lookup for ordinary send provenance; a send's caption is never a current read."""
    if not delivery_id.startswith("telegram-send:"):
        return None
    row = conn.execute("SELECT payload_json, provider_receipt_json FROM outbox WHERE delivery_id=? AND state='delivered'",
                       (delivery_id,)).fetchone()
    if row is None:
        return None
    payload, receipt = json.loads(row["payload_json"]), json.loads(row["provider_receipt_json"] or "{}")
    kind = payload.get("kind")
    # One chat by Telegram's number: the send may have spelled it with leading zeroes, as an earlier version's row may
    # still be keyed, while Telegram's answer names the number.
    chat_key = _chat_key(message["chat_id"])
    if (kind != receipt.get("kind") or (kind != "album" and kind not in forwarding.CAPTIONED)
            or _chat_key(payload.get("chat_id")) != chat_key
            or str(payload.get("topic_id") or "") != message["topic_id"]):
        return None
    account = message["account_id"]
    reporting = payload.get("_reporting") or {}
    recorded_accounts = [recorded for recorded in (payload.get("account_id"), reporting.get("account_id")) if recorded]
    if any(canonical_bot_id(recorded) != account for recorded in recorded_accounts):
        return None
    results = receipt.get("messages") if kind == "album" else [receipt.get("message")]
    if not isinstance(results, list):
        return None
    matches = [item for item in results if isinstance(item, dict) and type(item.get("message_id")) is int
               and item["message_id"] == message["message_id"]]
    if len(matches) != 1:
        return None
    item = matches[0]
    chat = item.get("chat") or {}
    is_topic = item.get("is_topic_message") is True
    topic = item.get("message_thread_id") if is_topic else None
    if (_chat_key(chat.get("id")) != chat_key or str(topic or "") != message["topic_id"]
            or (is_topic and (type(topic) is not int or topic <= 0))
            or str(item.get("media_group_id") or "") != message["media_group_id"]
            or type(item.get("date")) is not int or item["date"] <= 0 or "text" in item):
        return None
    # Non-channel send answers name the bot. Channel sends may name only the channel. Require the send's own
    # recorded account, or an own-message index row from when that bot wrote the send answer (older Hosts).
    sender = item.get("from") or {}
    if chat.get("type") == "channel":
        if not recorded_accounts and not (message["is_self"] and message["author_id"] == account):
            return None
    elif str(sender.get("id")) != account or sender.get("is_bot") is not True:
        return None
    media = forwarding.snapshot_from_message(item, account, forwarding.SENT)
    identity = forwarding.media_identity(media)
    if (forwarding.caption_media_refusal(media) or not identity or not all(uid for _, uid in identity)
            or (kind != "album" and kind not in {media_kind for media_kind, _ in identity})):
        return None
    return media


def _remember_confirmed_edit(conn: sqlite3.Connection, refresh: Sequence[Any]) -> bool:
    account, chat, message, topic, forum, description = refresh
    snapshot = forwarding.read_snapshot(description)
    if snapshot is None:
        return False
    held = _retained_message(conn, account, chat, message)
    chat = _chat_key(chat)  # keep the new description under Telegram's number, even for a legacy send
    retained = held["source_json"] if held is not None else ""
    if not forwarding.replaces(snapshot, retained):
        # A newer description, or the stale mark of a later ignored edit (_forget_message), is already retained;
        # don't advance its direct confirmation time.
        return True
    previous = forwarding.read_snapshot(retained)
    sender = snapshot["sender"]
    if not sender["id"] and previous is not None:
        sender = snapshot["sender"] = dict(previous["sender"])
    author_id, author_name = sender["id"], str(sender.get("name") or "")
    words = snapshot["text"]
    # A channel sender (or an absent sender) does not say who published the message. Preserve the independent
    # evidence of our own send, and its exact words for the reaction history.
    is_self = bool(sender.get("is_bot") and not sender.get("is_chat") and author_id == account)
    if held is not None and held["is_self"]:
        author_id, author_name, words, is_self = held["author_id"], held["author_name"], held["text"], True
        if forwarding.confirms_media_send(previous or forwarding.read_stale(retained)):
            snapshot["confirmed_media_send"] = True
    elif forwarding.confirms_media_send(snapshot):
        # The validated caption answer inherits ownership from its exact original send, even when a legacy
        # channel update replaced the earlier own-message index row.
        author_id, is_self = account, True
    if is_self:
        sender["self"] = True
    conn.execute(_REMEMBER_SOURCE, (account, chat, message, topic, forum, author_id, author_name, int(is_self),
                                    words, snapshot.get("album", ""), forwarding.snapshot_json(snapshot), time.time()))
    return True


def _remember_own_send(conn: sqlite3.Connection, row: Sequence[Any]) -> None:
    """A just-confirmed message this bot put into a chat (checkpoint_outbox's ``sent``, in the separate bot's store).
    Its receipt says the message is this bot's, with its words, whenever it is stored. Its description (a row of 12)
    takes the place of what is retained only as an update's would (forwarding.replaces): an update of a later edit, or
    the stale mark of an ignored one (_forget_message), can be stored before the send's own answer, and stays."""
    described = len(row) == 12
    held = _retained_message(conn, row[0], row[1], row[2])
    sent = forwarding.read_snapshot(row[10]) if described else None
    if held is None or (sent is not None and forwarding.replaces(sent, held["source_json"])):
        conn.execute(_REMEMBER_SOURCE if described else _REMEMBER_MESSAGE, row if described else row[:10])
        return
    kept = forwarding.as_own(held["source_json"], media_send=forwarding.confirms_media_send(sent))
    conn.execute(_REMEMBER_SOURCE, (*row[:10], kept, held["source_recorded_at"]))


def _newest_chat_forum(conn: sqlite3.Connection, event: Any) -> Optional[int]:
    newest = conn.execute(
        "SELECT chat_forum FROM telegram_messages WHERE account_id=? AND chat_id=? "
        "AND chat_forum IS NOT NULL ORDER BY message_id DESC LIMIT 1",
        (str(event.account_id), str(event.conversation_id)),
    ).fetchone()
    return newest["chat_forum"] if newest else None


def _with_reaction_target(conn: sqlite3.Connection, event: TelegramEvent,
                          allowed: Optional[frozenset] = None) -> TelegramEvent:
    """Add matching retained facts; never replace a topic already resolved by the owner feed. Under the owner's list
    of senders (``allowed``) a message of someone outside it, or without evidence of a person, lends only its
    topic, never its author or words."""
    fact = event.message["reaction"]
    row = _retained_message(conn, event.account_id, event.conversation_id, event.message["message_id"])
    if event.thread_id and (row is None or str(row["topic_id"]) != event.thread_id):
        return replace(event, message={**event.message, "reaction": {
            **fact, "target": {**fact["target"], "resolution": "resolved"}}})
    if row is None:
        if fact["target"]["resolution"] == "resolved" and _newest_chat_forum(conn, event) == 1:
            # The update named no forum, yet this chat has shown topics: the conversation is unproven.
            return replace(event, message={**event.message, "reaction": {
                **fact, "target": {**fact["target"], "resolution": "unresolved"}}})
        return event
    if allowed is not None and not row["is_self"] and (row["author_id"] not in allowed or not row["author_is_person"]):
        return replace(event.in_thread(str(row["topic_id"])), message={**event.message, "reaction": {
            **fact, "target": {**fact["target"], "resolution": "resolved"}}})
    author = {**({"platform_actor_id": row["author_id"]} if row["author_id"] else {}),
              **({"display_name": row["author_name"]} if row["author_name"] else {}),
              "is_self": bool(row["is_self"])}
    words = str(row["text"])
    target = {**fact["target"], "resolution": "resolved", "author": author,
              **({"excerpt": {"text": words[:_REACTION_EXCERPT_CHARS],
                              "truncated": len(words) > _REACTION_EXCERPT_CHARS}} if words.strip() else {})}
    topic = str(row["topic_id"])
    return replace(
        event.in_thread(topic),
        message={**event.message, "reaction": {**fact, "target": target},
                 "target_lookup": {"source": "telegram-bot custody", "text": words, "topic_id": topic,
                                   "author_id": row["author_id"], "author_name": row["author_name"],
                                   "is_self": bool(row["is_self"])}},
    )


# Candidates of the three claims, oldest first. A claim reads its query plainly first and takes the write
# lock only when it found a row; under that lock the same query decides again (see _claim_candidate).
#
# Each conversation offers its first waiting event. ``joins``: this connector's own turn still runs there (the Host's
# version-2 continuation of an event it took), so the event goes to that author and needs no new turn; it goes first.
# ``at_once``: it does not wait for room (claim_inbox ``line_shut``): it joins, or it is a group's first try, which the
# Host mostly only records. A private message is a wake of its own, and so is an event refused for want of room. A Host
# that hears events before their turns (claim_unrecorded) needs no such try (``:group_tries`` 0).
_CLAIMABLE_INBOX = """
SELECT chosen.event_id, chosen.at_once, payload_json, attempts, place_binding_json, sender_proof
FROM (
    SELECT head.event_id, head.joins OR (:group_tries AND head.in_group
                                         AND head.event_id NOT IN (SELECT value FROM json_each(:refused)))
               AS at_once, head.joins, head.update_id
    FROM (
        SELECT candidate.event_id, candidate.update_id, instr(candidate.conversation_key, ':-')>0 AS in_group,
               candidate.conversation_key IN (
                   SELECT taken.conversation_key
                   FROM presence_work AS work JOIN inbox AS taken ON taken.event_id=work.event_id
                   WHERE work.state IN ('pending','leased') AND work.role='deferred'
                     AND work.work_ref=taken.submission_ref
               ) AND candidate.event_id NOT IN (SELECT value FROM json_each(:refused)) AS joins
        FROM inbox AS candidate
        WHERE (
            (candidate.state='pending' AND candidate.available_at<=:now)
            OR (candidate.state='leased' AND candidate.lease_until<=:now)
        )
        AND NOT EXISTS (
            SELECT 1
            FROM inbox AS earlier
            WHERE earlier.conversation_key=candidate.conversation_key
              AND earlier.update_id<candidate.update_id
              AND earlier.state IN ('pending','leased')
        )
    ) AS head
    WHERE at_once OR NOT :line_shut
    ORDER BY head.joins DESC, head.update_id ASC
    LIMIT 1
) AS chosen JOIN inbox ON inbox.event_id=chosen.event_id
"""
# The oldest waiting event the Host has not recorded, each conversation in its order: one whose predecessor is not
# recorded waits with it. ``behind`` another open one it is only recorded: nobody may take it before that one. The first
# of its conversation is also heard.
_UNRECORDED_INBOX = """
SELECT candidate.event_id, candidate.payload_json, candidate.attempts, candidate.place_binding_json,
       candidate.sender_proof, EXISTS (
           SELECT 1 FROM inbox AS earlier
           WHERE earlier.conversation_key=candidate.conversation_key AND earlier.update_id<candidate.update_id
             AND earlier.state IN ('pending','leased')) AS behind
FROM inbox AS candidate
WHERE candidate.state='pending' AND candidate.available_at<=:now
  AND candidate.event_id NOT IN (SELECT value FROM json_each(:recorded) UNION ALL SELECT value FROM json_each(:failed))
  AND NOT EXISTS (
      SELECT 1 FROM inbox AS earlier
      WHERE earlier.conversation_key=candidate.conversation_key AND earlier.update_id<candidate.update_id
        AND earlier.state IN ('pending','leased')
        AND earlier.event_id NOT IN (SELECT value FROM json_each(:recorded)))
ORDER BY candidate.update_id ASC
LIMIT 1
"""
# Finds a conversation's earlier open event without reading every waiting row: a claim over hundreds of conversations
# would otherwise take tens of milliseconds, on Ouroboros's own event loop. Earlier versions ignore it after a rollback.
_OPEN_CONVERSATIONS_INDEX = ("CREATE INDEX IF NOT EXISTS inbox_open_conversations "
                             "ON inbox(conversation_key, update_id) WHERE state IN ('pending','leased')")
# Due order: a reference released after its read is due again later
# than every one already waiting, so older work never takes every turn.
_CLAIMABLE_WORK = """
SELECT event_id, binding_id, work_ref, role, event_json, attempts
FROM presence_work
WHERE (state='pending' AND available_at<=?)
   OR (state='leased' AND lease_until<=?)
ORDER BY available_at ASC, created_at ASC
LIMIT 1
"""


def _same(path: str, default: str = "''") -> str:
    """SQL: the earlier row and the candidate name the same value at ``path``, compared as text: earlier versions
    kept a forum topic as a JSON number in some rows and as a string in others."""
    return (f"CAST(COALESCE(json_extract(earlier.payload_json, '{path}'), {default}) AS TEXT) = "
            f"CAST(COALESCE(json_extract(candidate.payload_json, '{path}'), {default}) AS TEXT)")


def _claimable_outbox(*lane: str, supports_conditional: bool = False) -> str:
    """The outbox claim: a row waits behind the unfinished earlier rows of its own destination (``lane``)."""
    pending = _OUTBOX_PENDING if supports_conditional else "('pending')"
    leased = _OUTBOX_LEASED if supports_conditional else "('leased')"
    same = "\n      AND ".join(lane)
    return f"""
SELECT candidate.delivery_id, candidate.payload_json, candidate.attempts,
       candidate.state, candidate.last_error
FROM outbox AS candidate
WHERE ((candidate.state IN {pending} AND candidate.available_at<=?)
   OR (candidate.state IN {leased} AND candidate.lease_until<=?))
AND NOT EXISTS (
    SELECT 1 FROM outbox AS earlier
    WHERE earlier.rowid < candidate.rowid
      AND (earlier.state IN {pending} OR earlier.state IN {leased})
      AND {same}
)
ORDER BY candidate.created_at ASC, candidate.rowid ASC
LIMIT 1
"""


# The standalone bot's store holds one bot: its destination is the chat and its forum topic, as 0.13.1 ordered it, so
# a row whose caller named the bot and one whose caller left it out keep their order.
_STANDALONE_OUTBOX_LANE = (
    "json_extract(earlier.payload_json, '$.chat_id') = json_extract(candidate.payload_json, '$.chat_id')",
    _same("$.topic_id"),
)
# The owner bot's store (owner_feed.OWNER_BOT_SUBDIR) can hold several of the owner's bots and connections over time:
# its destination is also the bot and the exact place connection a row was bound to, so a row of an ended connection
# or an earlier bot never holds back the current one.
_OWNER_BOT_OUTBOX_LANE = (
    *_STANDALONE_OUTBOX_LANE,
    _same("$.account_id"),
    _same("$._place_binding.place_id"),
    _same("$._place_binding.connected_revision", "-1"),
)
_CLAIMABLE_OUTBOX = _claimable_outbox(*_STANDALONE_OUTBOX_LANE)
_CLAIMABLE_OUTBOX_OWNER_BOT = _claimable_outbox(*_OWNER_BOT_OUTBOX_LANE)
_CLAIMABLE_CONDITIONAL_OUTBOX = _claimable_outbox(*_STANDALONE_OUTBOX_LANE, supports_conditional=True)
_CLAIMABLE_CONDITIONAL_OUTBOX_OWNER_BOT = _claimable_outbox(*_OWNER_BOT_OUTBOX_LANE, supports_conditional=True)

# This process's store of each custody file, for as long as something holds it (see CustodyStore.shared).
_SHARED: "weakref.WeakValueDictionary[str, CustodyStore]" = weakref.WeakValueDictionary()
_SHARED_LOCK = threading.Lock()


class CustodyStore:
    """SQLite custody over one kept connection; SQLite owns queue truth across restarts.

    The connection opens on first use and stays open until ``close``; the next use opens it
    again. Callers take turns on it under the store's lock, whatever thread they run on. An
    idle poll therefore opens no file, and a claim takes the write lock only when a row is
    claimable. Every commit is synchronous=FULL: a send marker, a delivered chunk or an
    advanced Telegram offset must survive a power loss, or a message could go out twice in
    someone's name or an acknowledged update be lost.
    """

    def __init__(self, path: pathlib.Path, *, owner_bot: Optional[bool] = None):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Which bot's custody this is decides how its outbox is ordered (_CLAIMABLE_OUTBOX*): the owner bot's store
        # lives in its own folder (owner_feed.owner_store_path); a caller that knows the profile may say so.
        self.owner_bot = self.path.parent.name == OWNER_BOT_SUBDIR if owner_bot is None else bool(owner_bot)
        self._claimable_outbox = _CLAIMABLE_OUTBOX_OWNER_BOT if self.owner_bot else _CLAIMABLE_OUTBOX
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._initialize()

    @classmethod
    def shared(cls, path: pathlib.Path, *, owner_bot: Optional[bool] = None) -> "CustodyStore":
        """The store of this file that something in this process already holds, else a new one.

        The runtime, the status route and the tools of one process then share one connection,
        and the file is initialized once per process rather than once per tool call.
        """
        key = os.path.realpath(path)
        with _SHARED_LOCK:
            store = _SHARED.get(key)
            if store is None:
                store = _SHARED[key] = cls(path, owner_bot=owner_bot)
            return store

    def __del__(self) -> None:
        # Short-lived tool callers may drop the store without an explicit stop.
        conn = getattr(self, "_conn", None)
        if conn is not None:
            conn.close()

    def close(self) -> None:
        """Close the kept connection once its current user is done; a later call opens it again."""
        with self._lock:
            conn, self._conn = self._conn, None
            if conn is not None:
                conn.close()

    def commit_update(
        self,
        update_id: int,
        event: Optional[TelegramEvent],
        groups: Sequence[discovery.GroupSighting] = (),
        *,
        advance_offset: bool = True,
        feed_cursor: Optional[Tuple[str, int]] = None,
        sighting_order: Optional[int] = None,
        place_binding: Optional[Dict[str, Any]] = None,
        position: Optional[TelegramEvent] = None,
        allowed: Optional[frozenset] = None,
        proof: Optional[str] = None,
        forget: Optional[Tuple[Any, ...]] = None,
        route: Optional[Tuple[str, str, int, str]] = None,
        private: Optional[unheard.PrivateUpdate] = None,
    ) -> bool:
        """Atomically deduplicate an event, note its groups and advance the provider offset or owner-feed offset.

        ``position`` is a live location's move, which is no event (events.parse_telegram_update): only its message's
        description is recorded again, in this commit, and nothing is queued or woken. ``allowed`` is the owner's list
        of senders the update passed (senders.py), ``proof`` the person the update as Telegram sent it proved ("" none),
        kept beside the event in its own column (``sender_proof``), never in the event: an earlier version reading the
        row after a rollback hands that event to its Host as it always did. ``forget`` is ``(account, chat, message[,
        edit_date[, channel]])`` of an edit that was not let in (_forget_message). ``route`` is ``(account, chat,
        message, topic)`` of a skipped forum post or edit, checked against the feed place on the owner's bot. Only
        that route is kept (_REMEMBER_ROUTE), so moderation and reactions use the right place. ``private`` names the
        private chat of the update: while Ouroboros does not hear that person (unheard.py), only the count, the time
        and the offset are written, and what is retained of a message the update edits is forgotten as by ``forget``."""
        now = time.time()
        inserted = False
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if private is not None and unheard.dropped(conn, private, time.time()):
                event, position, groups, forget, route = None, None, (), private.edited, None
            if position is not None and not self.owner_bot:
                _remember_event(conn, position, proof=proof)
            if forget is not None:
                _forget_message(conn, forget, describe=not self.owner_bot)
            if route is not None:
                conn.execute(_REMEMBER_ROUTE, (str(route[0]), str(route[1]), int(route[2]), str(route[3])))
            if event is not None:
                if "reaction" in event.message:
                    event = _with_reaction_target(conn, event, allowed)
                else:
                    event = _with_album_position(conn, event)
                    _remember_event(conn, event, proof=proof, describe=not self.owner_bot)
                stored_binding = dict(place_binding) if isinstance(place_binding, dict) else None
                if stored_binding is not None and str(event.thread_id or "") and not str(stored_binding.get("thread_id") or ""):
                    stored_binding["thread_id"] = str(event.thread_id)
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO inbox(
                        event_id, update_id, conversation_key, payload_json, place_binding_json,
                        state, attempts, available_at, received_at, sender_proof
                    ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                    """,
                    (
                        event.source_event_id,
                        int(update_id),
                        event.conversation_key,
                        _json(event.to_dict()),
                        _json(stored_binding) if stored_binding is not None else "",
                        now,
                        now,
                        str(proof) if proof is not None else None,
                    ),
                )
                inserted = cursor.rowcount == 1
            discovery.record_sightings(conn, int(sighting_order if sighting_order is not None else update_id), groups)
            if advance_offset:
                current = self._metadata_int(conn, "telegram_offset")
                next_offset = max(current, int(update_id) + 1)
                conn.execute(
                    "INSERT INTO metadata(key, value) VALUES('telegram_offset', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(next_offset),),
                )
            if feed_cursor is not None:
                account_id, next_feed_offset = str(feed_cursor[0]), max(0, int(feed_cursor[1]))
                key = f"owner_feed_offset:{account_id}"
                current_feed = self._metadata_int(conn, key)
                conn.execute(
                    "INSERT INTO metadata(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(max(current_feed, next_feed_offset))),
                )
            conn.commit()
        return inserted

    def owner_feed_offset(self, account_id: str) -> int:
        """Next feed offset for ``account_id`` in the isolated owner-bot store (never touches ``telegram_offset``)."""
        with self._connect() as conn:
            return self._metadata_int(conn, f"owner_feed_offset:{str(account_id)}")

    def record_confirmed_owner_bot(self, account_id: str, username: str = "", label: str = "") -> None:
        """Persist confirmed owner-bot metadata for pooled workers and status reads."""
        record = {
            "account_id": str(account_id),
            "username": str(username or "").strip().lstrip("@"),
            "label": str(label or "").strip() or (f"@{str(username).strip().lstrip('@')}" if username else str(account_id)),
        }
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES('confirmed_owner_bot', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_json(record),),
            )

    def forget_confirmed_owner_bot(self) -> None:
        """Clear the active confirmed owner-bot marker while keeping all retained custody rows."""
        with self._connect() as conn:
            conn.execute("DELETE FROM metadata WHERE key='confirmed_owner_bot'")

    def confirmed_owner_bot(self) -> Optional[Dict[str, str]]:
        """Confirmed owner-bot metadata persisted by the running feed, or ``None``."""
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key='confirmed_owner_bot'").fetchone()
        if row is None:
            return None
        try:
            parsed = json.loads(row["value"])
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, dict) or not str(parsed.get("account_id") or "").strip():
            return None
        return {
            "account_id": str(parsed["account_id"]).strip(),
            "username": str(parsed.get("username") or "").strip(),
            "label": str(parsed.get("label") or "").strip(),
        }

    def stop_hearing(self, *, account_id: str, chat_id: str, source_event_id: str, name: str, username: str,
                     reason: str, line: str, until: Optional[float]) -> Dict[str, Any]:
        """Stop hearing the person of this private chat (unheard.py) and, in the same commit, close what waits here of
        it, in every topic: ``closed`` names those events. A worker that holds one loses its claim, so it can neither
        put the event back nor stage a file for it. The event that woke the deciding turn is not among them. A
        decision that holds already is answered as it is, ``already``. ``owner_returned``: when the owner had brought
        this person back after the last one."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            holding = unheard.current(conn, now, account_id, chat_id)
            if holding:
                conn.commit()
                return {**holding[0], "already": True, "closed": []}
            returned = unheard.owner_returned(conn, account_id, chat_id)
            decided = unheard.stop(conn, account=account_id, chat=chat_id, source_event_id=source_event_id, name=name,
                                   username=username, reason=reason, line=line, until=until, now=now)
            waiting = [row[0] for row in conn.execute(
                "SELECT event_id FROM inbox WHERE state IN ('pending','leased') AND event_id<>? AND conversation_key GLOB ?",
                (source_event_id, f"telegram:{account_id}:{chat_id}:*"))]
            for event_id in waiting:
                conn.execute("UPDATE inbox SET state='failed', lease_until=0, failed_at=?, last_error=? WHERE event_id=?",
                             (now, SENDER_FILTERED, event_id))
                conn.execute("DELETE FROM download_failures WHERE event_id=?", (event_id,))
            decision = unheard.decision(conn, decided)
            conn.commit()
        return {**decision, "already": False, "closed": waiting, "owner_returned": returned}

    def hear_again(self, account_id: Optional[str], chat_id: str, *, by: str) -> List[Dict[str, Any]]:
        """Hear this person again; what came meanwhile is gone. The decisions that ended (none: they were heard)."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ended = unheard.end(conn, account_id, chat_id, by, time.time())
            conn.commit()
        return ended

    def decision(self, decision_id: int) -> Dict[str, Any]:
        with self._connect() as conn:
            return unheard.decision(conn, decision_id)

    def not_heard(self, account_id: Optional[str] = None, chat_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Whom Ouroboros does not hear now: everybody, or the person of one chat."""
        with self._connect() as conn:
            return unheard.current(conn, time.time(), account_id, chat_id)

    def heard_again(self, limit: int) -> List[Dict[str, Any]]:
        """Whom Ouroboros hears again, the latest decisions first."""
        with self._connect() as conn:
            return unheard.ended(conn, time.time(), limit)

    def owed_line(self) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            return unheard.owed_line(conn, time.time())

    def line_tried(self, decision_id: int, error: str = "", *, final: bool = False) -> None:
        with self._connect() as conn:
            unheard.line_tried(conn, decision_id, error, final, time.time())

    def withheld(self, account_id: str, chat_id: str, delivery_id: str = "") -> bool:
        """Whether nothing may go out to this chat now, or not this row, queued before its person was heard again."""
        with self._connect() as conn:
            return unheard.withheld(conn, account_id, chat_id, delivery_id, time.time())

    def telegram_offset(self) -> int:
        with self._connect() as conn:
            return self._metadata_int(conn, "telegram_offset")

    def record_confirmed_bot(self, token: str, account_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_CONFIRMED_BOT, _token_binding(token) + account_id),
            )

    def forget_confirmed_bot(self, token: str) -> None:
        """getMe no longer confirms this token. A record of another token is not this answer's to remove."""
        with self._connect() as conn:
            conn.execute("DELETE FROM metadata WHERE key=? AND value LIKE ?", (_CONFIRMED_BOT, _token_binding(token) + "%"))

    def confirmed_account(self, token: str) -> str:
        """The bot getMe last confirmed for exactly this token; ``""`` for any other token or none."""
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key=?", (_CONFIRMED_BOT,)).fetchone()
        binding = _token_binding(token)
        return row["value"][len(binding):] if row is not None and row["value"].startswith(binding) else ""

    @staticmethod
    def _claim_candidate(conn: sqlite3.Connection, query: str, now: Any) -> Optional[sqlite3.Row]:
        """The row a claim may lease, chosen under the write lock; ``None`` when nothing is claimable.

        A plain read answers first, so an idle poll takes no write lock and writes nothing.
        Only when it finds a row does ``BEGIN IMMEDIATE`` start, and the same query decides
        again under it, as every claim always did; the caller's compare-and-set UPDATE stays
        the authority on the lease. ``now``: the time, or the query's named values.
        """
        values = now if isinstance(now, dict) else (now, now)
        if conn.execute(query, values).fetchone() is None:
            return None
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(query, values).fetchone()
        if row is None:
            conn.commit()
        return row

    def claim_inbox(self, *, lease_sec: float = 90.0, line_shut: bool = False, refused: Sequence[str] = (),
                    group_tries: bool = True) -> Optional[InboxLease]:
        """Lease the next event for the Host. ``line_shut``: the Host has no room for another turn now, so only an
        event that needs none is taken. ``refused``: the events it already had no room for. ``group_tries``: a group's
        event is tried once beside the line."""
        now = time.time()
        lease_until = now + max(1.0, lease_sec)
        with self._connect() as conn:
            row = self._claim_candidate(conn, _CLAIMABLE_INBOX, {
                "now": now, "line_shut": line_shut, "refused": _json(list(refused)), "group_tries": group_tries})
            if row is None:
                return None
            updated = conn.execute(
                """
                UPDATE inbox
                SET state='leased', lease_until=?, attempts=attempts+1, last_error='', last_stage=''
                WHERE event_id=? AND (
                    (state='pending' AND available_at<=?)
                    OR (state='leased' AND lease_until<=?)
                )
                """,
                (lease_until, row["event_id"], now, now),
            )
            conn.commit()
            if updated.rowcount != 1:
                return None
            return InboxLease(
                event_id=str(row["event_id"]),
                payload=json.loads(row["payload_json"]),
                attempts=int(row["attempts"]) + 1,
                place_binding=_parse_optional_dict(row["place_binding_json"]),
                sender_proof=row["sender_proof"],
                lease_until=lease_until,
                needs_turn=not row["at_once"],
            )

    def claim_unrecorded(self, *, lease_sec: float, recorded: Sequence[str], failed: Sequence[str] = ()
                         ) -> Optional[InboxLease]:
        """Lease the oldest waiting event for its early step at the Host (_UNRECORDED_INBOX). ``recorded``: those it has;
        ``failed``: those whose step just failed. ``keep_waiting`` returns it to its place; what its last ordinary try
        left on the row stays."""
        now = time.time()
        with self._connect() as conn:
            row = self._claim_candidate(conn, _UNRECORDED_INBOX, {
                "now": now, "recorded": _json(list(recorded)), "failed": _json(list(failed))})
            if row is None:
                return None
            lease_until = now + max(1.0, lease_sec)
            updated = conn.execute(
                "UPDATE inbox SET state='leased', lease_until=?, attempts=attempts+1 "
                "WHERE event_id=? AND state='pending'", (lease_until, row["event_id"]))
            conn.commit()
            if updated.rowcount != 1:
                return None
            return InboxLease(
                event_id=str(row["event_id"]), payload=json.loads(row["payload_json"]),
                attempts=int(row["attempts"]) + 1, place_binding=_parse_optional_dict(row["place_binding_json"]),
                sender_proof=row["sender_proof"], lease_until=lease_until, early="record" if row["behind"] else "hearing")

    def keep_waiting(self, lease: InboxLease, *, retry_after_sec: float = 0.0) -> None:
        """After an early step the event waits on in its place; that step was no attempt at its turn. ``retry_after_sec``:
        what Telegram asked for before its file, which its own request keeps to as well."""
        with self.guarded_inbox_write(lease.event_id, lease.attempts) as conn:
            conn.execute(
                "UPDATE inbox SET state='pending', lease_until=0, attempts=MAX(0, attempts-1), "
                "available_at=MAX(available_at, ?) WHERE event_id=? AND state='leased'",
                (time.time() + retry_after_sec if retry_after_sec > 0 else 0.0, lease.event_id))

    def waiting_behind(self, event_id: str, *, limit: int) -> List[str]:
        """The next open events of this one's conversation, in their order."""
        with self._connect() as conn:
            return [str(row["event_id"]) for row in conn.execute(
                "SELECT later.event_id FROM inbox AS own JOIN inbox AS later "
                "ON later.conversation_key=own.conversation_key AND later.update_id>own.update_id "
                "WHERE own.event_id=? AND later.state IN ('pending','leased') ORDER BY later.update_id LIMIT ?",
                (event_id, limit))]

    def chat_now(self, conversation_key: str) -> Tuple[int, str, bool]:
        """What the connector knows of one chat and topic at this moment: how many of its messages it has not settled
        (reactions apart), when the oldest came, and whether a turn begun by one of its messages has no end yet."""
        with self._connect() as conn:
            waiting = conn.execute(
                "SELECT COUNT(*) AS messages, MIN(received_at) AS since FROM inbox "
                "WHERE state IN ('pending','leased') AND conversation_key=? "
                "AND json_extract(payload_json, '$.message.reaction') IS NULL", (conversation_key,)).fetchone()
            unfinished = conn.execute(
                "SELECT 1 FROM presence_work AS work JOIN inbox AS taken ON taken.event_id=work.event_id "
                "WHERE work.state IN ('pending','leased') AND work.role='deferred' AND work.work_ref=taken.submission_ref "
                "AND taken.conversation_key=? LIMIT 1", (conversation_key,)).fetchone()
        return int(waiting["messages"]), _timestamp(waiting["since"]), unfinished is not None

    def renew_inbox(self, lease: InboxLease, *, previous_until: float, lease_sec: float) -> Optional[float]:
        """Give this claim more time, or return None if it was released or another worker took it."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            lease_until = max(previous_until, time.time() + max(1.0, lease_sec))
            updated = conn.execute(
                "UPDATE inbox SET lease_until=? WHERE event_id=? AND state='leased' AND attempts=? AND lease_until=?",
                (lease_until, lease.event_id, lease.attempts, previous_until),
            )
            conn.commit()
            return lease_until if updated.rowcount == 1 else None

    @staticmethod
    def _check_inbox_claim(conn: sqlite3.Connection, event_id: str, attempts: int) -> None:
        # Reclaim advances attempts. A newer worker may give back its own increment on defer, but that
        # makes the row pending; its next claim increments again before it can write anything as leased.
        if conn.execute("SELECT 1 FROM inbox WHERE event_id=? AND state='leased' AND attempts=?",
                        (event_id, attempts)).fetchone() is None:
            raise InboxLeaseLost("this attempt no longer holds the inbox row")

    def check_inbox_claim(self, lease: InboxLease) -> None:
        """Check before starting I/O. Renewal thresholds alone cannot see an early release."""
        with self._connect() as conn:
            self._check_inbox_claim(conn, lease.event_id, lease.attempts)

    @contextmanager
    def guarded_inbox_write(self, event_id: str, attempts: Optional[int]) -> Iterator[sqlite3.Connection]:
        """Fence local effects with the lock used to release or claim the row. No waits on the network inside."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if attempts is not None:
                self._check_inbox_claim(conn, event_id, attempts)
            yield conn
            conn.commit()

    def inbox_place_binding(self, event_id: str) -> Optional[Dict[str, Any]]:
        """Retained wire-v2 place binding for an owner-bot inbox event, else ``None``."""
        record = self.inbox_event(event_id)
        return record[1] if record is not None else None

    def inbox_event(self, event_id: str) -> Optional[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]:
        """One retained event as received (its payload) and its place binding (owner bot only), else ``None``."""
        record = self.inbox_record(event_id)
        return record[:2] if record is not None else None

    def inbox_record(
        self, event_id: str
    ) -> Optional[Tuple[Dict[str, Any], Optional[Dict[str, Any]], Optional[str]]]:
        """``inbox_event`` and the sender the update proved, kept beside it (InboxLease.sender_proof), by its key."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json, place_binding_json, sender_proof FROM inbox WHERE event_id=?",
                (str(event_id or ""),),
            ).fetchone()
        if row is None:
            return None
        payload = _parse_optional_dict(row["payload_json"])
        if payload is None:
            raise ValueError("Retained Telegram event is unreadable")
        return payload, _parse_optional_dict(row["place_binding_json"]), row["sender_proof"]

    def release_inbox(
        self, event_id: str, *, reason: str, retry_after_sec: float, stage: str = "", attempts: Optional[int] = None
    ) -> bool:
        """Return a leased event to its queue; ``stage`` (INBOX_STAGES or "") says where its attempt stopped, and is
        stamped with this attempt's end and the available_at it sets (_STAGE). When supplied, match the claim's
        ``attempts`` so a failed or cancelled worker does not release a later claim."""
        now = time.time()
        due = now + max(0.0, retry_after_sec)
        with self._connect() as conn:
            return conn.execute(
                """
                UPDATE inbox
                SET state='pending', available_at=?, lease_until=0, last_error=?, last_stage=?,
                    last_stage_at=?, last_stage_due=?
                WHERE event_id=? AND state='leased' AND (? IS NULL OR attempts=?)
                """,
                (due, str(reason)[:500], stage if stage in INBOX_STAGES else "", now, due, event_id, attempts, attempts),
            ).rowcount == 1

    def defer_inbox(
        self, event_id: str, *, reason: str, retry_after_sec: float, attempts: Optional[int] = None
    ) -> None:
        """Keep a busy-refused event first in its conversation; the attempt is not counted.

        The Host admitted nothing, so this is neither custody nor a failure: the same
        event is handed over again after ``retry_after_sec``, while other conversations proceed.
        """
        now = time.time()
        due = now + max(0.0, retry_after_sec)
        with self.guarded_inbox_write(event_id, attempts) as conn:
            conn.execute(
                """
                UPDATE inbox
                SET state='pending', available_at=?, lease_until=0, last_error=?, last_stage='deferred',
                    last_stage_at=?, last_stage_due=?, attempts=MAX(0, attempts-1)
                WHERE event_id=? AND state='leased'
                """,
                (due, str(reason)[:500], now, due, event_id),
            )

    def release_own_leases(self) -> Dict[str, int]:
        """Return leases left by a stopped runtime to their queues at once.

        Call only from ``TelegramTransportRuntime.run()`` before its workers
        start, never when the store is opened for status or tools.  It assumes
        a single owner: only one runtime's workers claim rows for this state
        dir, so a lease that exists before they start belongs to a runtime
        that is no longer running.  Waiting for its expiry would hold the
        conversation's FIFO for up to the full Host-turn lease. Leased rows return
        to their own pending state; attempts, send checkpoints, receipts and
        reports are unchanged, and the next claim counts the retry.

        Residual: if an extension reload starts the new runtime before the old
        one has stopped, this can release a live lease -- the same outcome as a
        lease expiring, only sooner. Lease checks protect later local settlement,
        but cannot recall a request already sent: an event may still reach the Host
        twice and an edit or moderation may repeat. A send or reaction whose call
        may have started ends uncertain instead (runtime.py).
        """
        now = time.time()
        released: Dict[str, int] = {}
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for table in ("inbox", "outbox", "presence_work"):
                requeue, leased = (
                    (_OUTBOX_REQUEUE, _OUTBOX_LEASED) if table == "outbox" else ("'pending'", "('leased')")
                )
                cursor = conn.execute(
                    f"UPDATE {table} SET state={requeue}, available_at=?, lease_until=0, "
                    f"last_error='released_at_runtime_start' WHERE state IN {leased}",
                    (now,),
                )
                released[table] = cursor.rowcount
            conn.commit()
        return released

    def checkpoint_inbox(self, event_id: str, payload: Dict[str, Any], *, attempts: Optional[int] = None) -> None:
        """Keep a leased event's decided attachment outcomes, so every later attempt submits the same record."""
        with self.guarded_inbox_write(event_id, attempts) as conn:
            conn.execute("UPDATE inbox SET payload_json=? WHERE event_id=? AND state='leased'", (_json(payload), event_id))

    def download_failure(self, event_id: str, ordinal: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM download_failures WHERE event_id=? AND ordinal=?",
                               (event_id, int(ordinal))).fetchone()
        return dict(row) if row is not None else None

    def note_download_failure(self, event_id: str, ordinal: int, *, error: str, counted: bool,
                              now: float, attempts: Optional[int] = None) -> Dict[str, Any]:
        """One more failed download of this attachment; ``counted`` when it says something about the file."""
        with self.guarded_inbox_write(event_id, attempts) as conn:
            conn.execute(
                """
                INSERT INTO download_failures(event_id, ordinal, own_failures, first_failed_at, last_failed_at,
                                              last_error)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id, ordinal) DO UPDATE SET
                    own_failures=own_failures + excluded.own_failures,
                    first_failed_at=CASE WHEN first_failed_at=0 THEN excluded.first_failed_at
                                         ELSE first_failed_at END,
                    last_failed_at=excluded.last_failed_at, last_error=excluded.last_error
                """,
                (event_id, int(ordinal), int(counted), now if counted else 0.0, now, str(error)[:500]),
            )
            return dict(conn.execute("SELECT * FROM download_failures WHERE event_id=? AND ordinal=?",
                                     (event_id, int(ordinal))).fetchone())

    def forget_download_failures(self, event_id: str, *, attempts: Optional[int] = None) -> None:
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM download_failures WHERE event_id=? LIMIT 1", (event_id,)).fetchone() is None:
                return
        with self.guarded_inbox_write(event_id, attempts) as conn:
            conn.execute("DELETE FROM download_failures WHERE event_id=?", (event_id,))

    def request_typing(
        self,
        *,
        chat_id: str,
        topic_id: str,
        turn_ref: str,
        source_event_id: str,
        place_binding: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Ask the runtime to show "typing…" for this turn; a repeated call renews its two-minute window."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO typing_requests("
                "chat_id, topic_id, turn_ref, source_event_id, requested_at, place_binding_json"
                ") VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(chat_id),
                    str(topic_id or ""),
                    str(turn_ref),
                    str(source_event_id or ""),
                    time.time(),
                    _json(place_binding) if isinstance(place_binding, dict) else "",
                ),
            )

    def typing_requests(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM typing_requests ORDER BY requested_at")]

    def forget_typing(self, rows: Sequence[Dict[str, Any]]) -> None:
        if not rows:
            return
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM typing_requests WHERE chat_id=? AND topic_id=? AND turn_ref=? AND requested_at=?",
                [(row["chat_id"], row["topic_id"], row["turn_ref"], row["requested_at"]) for row in rows],
            )

    def clear_typing(self) -> None:
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM typing_requests LIMIT 1").fetchone():
                conn.execute("DELETE FROM typing_requests")

    def turn_live(self, source_event_id: str, turn_ref: str) -> bool:
        """Whether that turn may still answer, by this transport's own records of it.

        Its ``/presence/turn`` request is still open (the event's inbox row is leased), or the Host's version-2
        continuation or a work reference named ``turn_ref`` is still observed.
        """
        with self._connect() as conn:
            return conn.execute(
                "SELECT 1 FROM inbox WHERE event_id=? AND state='leased' UNION ALL "
                "SELECT 1 FROM presence_work WHERE work_ref=? AND state IN ('pending','leased') LIMIT 1",
                (str(source_event_id or ""), str(turn_ref or "")),
            ).fetchone() is not None

    def mark_inbox_failed(
        self, event_id: str, *, reason: str, receipt: Optional[Dict[str, Any]] = None,
        forget_downloads: bool = False, attempts: Optional[int] = None,
    ) -> None:
        """End a leased event here. ``forget_downloads``: its attachments' download failure records go in the same
        commit, once the row has ended (a filtered sender's: no attempt reads them again)."""
        with self.guarded_inbox_write(event_id, attempts) as conn:
            ended = conn.execute(
                """
                UPDATE inbox
                SET state='failed', lease_until=0, failed_at=?, last_error=?,
                    host_receipt_json=COALESCE(?, host_receipt_json)
                WHERE event_id=? AND state='leased'
                """,
                (time.time(), str(reason)[:500], _json(receipt) if receipt else None, event_id),
            ).rowcount == 1
            if ended and forget_downloads:
                # By the table's primary key (event_id, ordinal): this event's records only.
                conn.execute("DELETE FROM download_failures WHERE event_id=?", (event_id,))

    def record_retention(
        self, event_id: str, *, binding_id: str, receipt: Dict[str, Any], attempts: Optional[int] = None
    ) -> None:
        """Release a retained event's conversation without resubmitting it.

        The Host kept an admitted attempt it will not regenerate. The inbox row
        keeps the source event and the complete typed receipt; the original
        attempt and any real admitted child become separately observed work.
        """
        response = receipt.get("response") if isinstance(receipt.get("response"), dict) else {}
        turn_ref = str(response.get("turn_ref") or "").strip()
        if not turn_ref:
            raise ValueError("retained receipt must name its original turn")
        child_ref = str(response.get("work_ref") or "").strip()
        mode = int(response.get("delivery_reporting_version") == 1)
        now = time.time()
        with self.guarded_inbox_write(event_id, attempts) as conn:
            row = conn.execute(
                "SELECT payload_json, place_binding_json FROM inbox WHERE event_id=? AND state='leased'",
                (event_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise ValueError("inbox event is not leased")
            event = json.loads(row["payload_json"])
            place_binding = _parse_optional_dict(row["place_binding_json"])
            if place_binding is not None:
                event["_place_binding"] = place_binding
            self._add_work(conn, event_id, binding_id, turn_ref, "turn", event, mode, now)
            if child_ref and child_ref != turn_ref:
                self._add_work(conn, event_id, binding_id, child_ref, "child", event, mode, now)
            updated = conn.execute(
                """
                UPDATE inbox
                SET state='submitted', lease_until=0, submitted_at=?, submission_ref=?,
                    host_receipt_json=?, last_error=''
                WHERE event_id=? AND state='leased'
                """,
                (now, turn_ref[:500], _json(receipt), event_id),
            )
            if updated.rowcount != 1:
                conn.rollback()
                raise ValueError("inbox event lease changed")

    @staticmethod
    def _add_work(
        conn: sqlite3.Connection,
        event_id: str,
        binding_id: str,
        work_ref: str,
        role: str,
        event: Dict[str, Any],
        mode: int,
        now: float,
    ) -> None:
        """Observe one more reference of an event; its late output names its own task."""
        source = {key: value for key, value in event.items() if key != "_reporting"}
        source["_reporting"] = {
            "version": mode,
            "account_id": event.get("account_id", ""),
            "origin": {"kind": "automatic", "task_id": work_ref,
                       "source_event_id": event.get("source_event_id", "")},
        }
        conn.execute(
            """
            INSERT OR IGNORE INTO presence_work(
                work_ref, event_id, binding_id, role, event_json, state,
                attempts, available_at, created_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?)
            """,
            (work_ref, event_id, binding_id, role, _json(source), now, now),
        )

    def record_submission(
        self,
        event_id: str,
        *,
        binding_id: str,
        turn_ref: str,
        outcome: str,
        text: str,
        work_ref: str,
        delivery_reporting_version: int = 0,
        continuation_ref: str = "",
        output_ref: str = "",
        reply_anchor: Optional[Dict[str, Any]] = None,
        attempts: Optional[int] = None,
    ) -> None:
        """Atomically retain Host custody, immediate text, and deferred work.

        A version-2 ``continuation_ref`` names this event's running author: it is
        observed like deferred work, beside any promoted child ``work_ref``, and the
        conversation's next event may go to the Host at once.
        """
        now = time.time()
        with self.guarded_inbox_write(event_id, attempts) as conn:
            row = conn.execute(
                "SELECT payload_json, place_binding_json FROM inbox WHERE event_id=? AND state='leased'",
                (event_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise ValueError("inbox event is not leased")
            event = json.loads(row["payload_json"])
            place_binding = _parse_optional_dict(row["place_binding_json"])
            if place_binding is not None:
                event["_place_binding"] = place_binding
            event["_reporting"] = {
                "version": delivery_reporting_version,
                "account_id": event.get("account_id", ""),
                "origin": {"kind": "automatic", "task_id": turn_ref,
                           "source_event_id": event.get("source_event_id", "")},
            }
            if text and outcome in {"message", "deferred"}:
                if output_ref:
                    self._enqueue_output(conn, event_id, turn_ref, event, {
                        "output_ref": output_ref, "text": text, "reply_anchor": reply_anchor}, now)
                else:
                    self._enqueue_outbox(
                        conn,
                        f"presence:{event_id}:turn",
                        _reply_payload(event, text, *_anchor(conn, event, reply_anchor)),
                        now,
                    )
            observed = continuation_ref or (work_ref if outcome == "deferred" else "")
            if outcome == "deferred" and not observed:
                conn.rollback()
                raise ValueError("deferred submission requires work_ref")
            if observed:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO presence_work(
                        event_id, binding_id, work_ref, event_json, state,
                        attempts, available_at, created_at
                    ) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?)
                    """,
                    (event_id, binding_id, observed, _json(event), now, now),
                )
            if continuation_ref and work_ref and work_ref != continuation_ref:
                self._add_work(conn, event_id, binding_id, work_ref, "child", event,
                               delivery_reporting_version, now)
            updated = conn.execute(
                """
                UPDATE inbox
                SET state='submitted', lease_until=0, submitted_at=?, submission_ref=?, last_error=''
                WHERE event_id=? AND state='leased'
                """,
                (now, str(turn_ref or work_ref)[:500], event_id),
            )
            if updated.rowcount != 1:
                conn.rollback()
                raise ValueError("inbox event lease changed")

    def enqueue_outbox(self, delivery_id: str, payload: Dict[str, Any], *, conditional: bool = False) -> bool:
        """Store the normal payload and its private queue class in the same insert."""
        now = time.time()
        with self._connect() as conn:
            cursor = self._enqueue_outbox(conn, delivery_id, payload, now, conditional=conditional)
            return cursor.rowcount == 1

    @staticmethod
    def _enqueue_outbox(
        conn: sqlite3.Connection,
        delivery_id: str,
        payload: Dict[str, Any],
        now: float,
        *,
        conditional: bool = False,
    ) -> sqlite3.Cursor:
        return conn.execute(
            """
            INSERT OR IGNORE INTO outbox(
                delivery_id, payload_json, state, attempts, available_at, created_at
            ) VALUES (?, ?, ?, 0, ?, ?)
            """,
            (delivery_id, _json(payload), "direct_pending" if conditional else "pending", now, now),
        )

    def owe_bad_end(self, delivery_id: str) -> bool:
        """The send tool answers while this row is open: a bad end of it then goes back to who sent it, by its report
        (_add_reports). ``False``, with nothing marked, when the row has ended: that end is the tool's answer."""
        with self._connect() as conn:
            return conn.execute("UPDATE outbox SET answered=1 WHERE delivery_id=? AND state NOT IN ('delivered','failed')",
                                (delivery_id,)).rowcount == 1

    def claim_work(self, *, lease_sec: float = 90.0) -> Optional[WorkLease]:
        now = time.time()
        with self._connect() as conn:
            row = self._claim_candidate(conn, _CLAIMABLE_WORK, now)
            if row is None:
                return None
            updated = conn.execute(
                """
                UPDATE presence_work
                SET state='leased', lease_until=?, attempts=attempts+1, last_error=''
                WHERE work_ref=? AND (
                    (state='pending' AND available_at<=?)
                    OR (state='leased' AND lease_until<=?)
                )
                """,
                (now + max(1.0, lease_sec), row["work_ref"], now, now),
            )
            conn.commit()
            if updated.rowcount != 1:
                return None
            return WorkLease(
                event_id=str(row["event_id"]),
                binding_id=str(row["binding_id"]),
                work_ref=str(row["work_ref"]),
                event=json.loads(row["event_json"]),
                attempts=int(row["attempts"]) + 1,
                role=str(row["role"]),
            )

    def release_work(
        self, work_ref: str, *, reason: str, retry_after_sec: float, child_ref: str = ""
    ) -> None:
        """Keep observing a reference; retain a newly named child in the same commit."""
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT event_id, binding_id, event_json FROM presence_work "
                "WHERE work_ref=? AND state='leased'",
                (work_ref,),
            ).fetchone()
            if row is not None and child_ref and child_ref != work_ref:
                event = json.loads(row["event_json"])
                mode = int((event.get("_reporting") or {}).get("version") == 1)
                self._add_work(conn, row["event_id"], row["binding_id"], child_ref, "child",
                               event, mode, now)
            conn.execute(
                """
                UPDATE presence_work
                SET state='pending', available_at=?, lease_until=0, last_error=?
                WHERE work_ref=? AND state='leased'
                """,
                (now + max(0.0, retry_after_sec), str(reason)[:500], work_ref),
            )
            conn.commit()

    def record_work_outputs(self, work_ref: str, outputs: Sequence[Dict[str, Any]]) -> None:
        """Checkpoint selected outputs before releasing or settling their observation."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT event_id, event_json FROM presence_work WHERE work_ref=?",
                               (work_ref,)).fetchone()
            if row is None:
                raise ValueError("presence work reference is missing")
            event = json.loads(row["event_json"])
            for output in outputs:
                self._enqueue_output(conn, str(row["event_id"]), work_ref, event, output, time.time())
            conn.commit()

    def _enqueue_output(
        self,
        conn: sqlite3.Connection,
        event_id: str,
        work_ref: str,
        event: Dict[str, Any],
        output: Dict[str, Any],
        now: float,
    ) -> None:
        """Queue a Host-minted output once for its event, whichever reference names it.

        The original turn, its continuation, a promoted child or a retained reference
        can each repeat it: identity is the exact ``output_ref``, never text or the
        polled reference. Its ``reply_anchor`` answers the covered message it names.
        """
        output_ref = str(output["output_ref"])
        prefix = f"presence:{event_id}:output:"
        queued = conn.execute(
            "SELECT delivery_id FROM outbox WHERE delivery_id >= ? AND delivery_id < ?",
            (prefix, prefix[:-1] + ";"),
        ).fetchall()
        if any(str(item[0]).endswith(":" + output_ref) for item in queued):
            return
        reply_to, anchor_event = _anchor(conn, event, output.get("reply_anchor"))
        self._enqueue_outbox(conn, f"{prefix}{work_ref}:{output_ref}",
                             _reply_payload(event, str(output["text"]), reply_to, anchor_event), now)

    def complete_work(self, work_ref: str, *, status: str, text: str, child_ref: str = "",
                      reply_anchor: Optional[Dict[str, Any]] = None) -> None:
        """Settle a reference; retain a child its terminal view names in the same commit."""
        if status not in {"completed", "failed", "cancelled"}:
            raise ValueError("work status is not terminal")
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT event_id, binding_id, role, event_json FROM presence_work "
                "WHERE work_ref=? AND state='leased'",
                (work_ref,),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise ValueError("presence work is not leased")
            if child_ref and child_ref != work_ref:
                event = json.loads(row["event_json"])
                mode = int((event.get("_reporting") or {}).get("version") == 1)
                self._add_work(conn, row["event_id"], row["binding_id"], child_ref, "child", event, mode, now)
            updated = conn.execute(
                """
                UPDATE presence_work
                SET state=?, lease_until=0, completed_at=?, last_error=''
                WHERE work_ref=? AND state='leased'
                """,
                (status, now, work_ref),
            )
            if updated.rowcount != 1:
                conn.rollback()
                raise ValueError("presence work lease changed")
            if text:
                event_id, role = str(row["event_id"]), str(row["role"])
                # A deferred handoff keeps its original identity; each retained
                # reference speaks at most once under its own.
                delivery_id = (f"presence:{event_id}:work" if role == "deferred"
                               else f"presence:{event_id}:{role}:{work_ref}")
                event = json.loads(row["event_json"])
                self._enqueue_outbox(conn, delivery_id, _reply_payload(
                    event, text, *_anchor(conn, event, reply_anchor)), now)
            conn.commit()

    def claim_outbox(
        self, *, lease_sec: float = 90.0, supports_conditional: bool = False,
    ) -> Optional[OutboxLease]:
        now = time.time()
        query = self._claimable_outbox
        if supports_conditional:
            query = _CLAIMABLE_CONDITIONAL_OUTBOX_OWNER_BOT if self.owner_bot else _CLAIMABLE_CONDITIONAL_OUTBOX
        with self._connect() as conn:
            row = self._claim_candidate(conn, query, now)
            if row is None:
                return None
            payload = json.loads(row["payload_json"])
            state = row["state"]
            conditional = state in ("direct_pending", "direct_leased")
            unanswered = state in ("leased", "direct_leased") or row["last_error"] in _UNANSWERED_ATTEMPT
            unrecorded = False
            marked = None
            if _unmarked_reaction(payload):
                unanswered = unanswered or _unproven_earlier_attempt(
                    payload, row["attempts"], row["last_error"], _UNMARKED_NO_EFFECT)
                if not unanswered:
                    payload = {**payload, REACTION_ATTEMPTS_MARKED: row["attempts"] + 1}
                    marked = _json(payload)
            elif (recorded_calls(payload) or recorded_caption_edit(payload)) and CALL_STARTED not in payload:
                # A missing marker settles only attempts whose reader used the applicable record protocol.
                # Do not stamp an uncertain prior attempt: a crash before settlement must not authorize a retry.
                file_send = payload.get("kind") in _FILE_SEND_KINDS
                if payload.get("kind") == forwarding.FORWARD_KIND or recorded_caption_edit(payload):
                    # Each method was introduced with its call marker. A rolled-back worker refuses an unknown
                    # kind or method before asking Telegram anything, so a claim alone never means it was sent.
                    unrecorded = False
                elif file_send:
                    unrecorded = _unproven_file_attempt(payload, row["attempts"], row["last_error"])
                else:
                    unrecorded = _unproven_earlier_attempt(
                        payload, row["attempts"], row["last_error"], _UNRECORDED_TEXT_NO_EFFECT)
                if not unrecorded:
                    payload = {**payload, REACTION_ATTEMPTS_MARKED: row["attempts"] + 1}
                    if file_send:
                        payload[_FILE_ATTEMPTS_MARKED] = row["attempts"] + 1
                    marked = _json(payload)
            elif recorded_owner_mutation(payload) and CALL_STARTED not in payload:
                # Owner-bot A edit/moderation: a call records CALL_STARTED before dispatch.
                # Any unrecorded prior attempt without a stored provider result settles uncertain.
                if "_operation_result" not in payload and "_moderation_result" not in payload:
                    stamp = payload.get(REACTION_ATTEMPTS_MARKED)
                    other = row["attempts"] - (stamp if type(stamp) is int else 0)
                    unrecorded = other != 0
                    if not unrecorded:
                        payload = {**payload, REACTION_ATTEMPTS_MARKED: row["attempts"] + 1}
                        marked = _json(payload)
            elif (not self.owner_bot and not conditional and payload.get("kind") == "operation"
                  and payload.get("method") == "editMessageText"):
                # The separate bot's text edit, in a private chat, a group or a channel. This version journals each
                # attempt (runtime: forwarding.EDIT_BEGUN) and stamps each claim here.
                stamp = payload.get(REACTION_ATTEMPTS_MARKED)
                earlier = row["attempts"] - (stamp if type(stamp) is int else 0)
                reporting = payload.get("_reporting") or {}
                answered = "_operation_result" in payload
                # Earlier versions (0.13.1 in groups, 0.14.1 in private chats) resolved reporting before asking
                # Telegram, but neither journaled nor stamped these edits. Their last error or answer describes only
                # the latest such attempt. Keep uncertainty before stamping this claim.
                if (earlier and reporting.get("version") != -1 and (not answered or earlier > 1 and not stamp)
                        and (unanswered or _unproven_earlier_attempt(
                            payload, row["attempts"], row["last_error"], _LEGACY_EDIT_NO_EFFECT))):
                    payload[forwarding.EDIT_UNKNOWN] = True
                    past = canonical_bot_id(payload.get("account_id"))
                    if row["attempts"] == earlier == 1:
                        past = past or canonical_bot_id(reporting.get("account_id"))
                    if past:
                        payload[forwarding.EDIT_ACCOUNT] = past
                    else:
                        payload.pop(forwarding.EDIT_ACCOUNT, None)
                payload[REACTION_ATTEMPTS_MARKED] = row["attempts"] + 1
                marked = _json(payload)
            updated = conn.execute(
                """
                UPDATE outbox
                SET state=?, lease_until=?, attempts=attempts+1, last_error='',
                    payload_json=COALESCE(?, payload_json)
                WHERE delivery_id=? AND state=?
                """,
                ("direct_leased" if conditional else "leased",
                 now + max(1.0, lease_sec), marked, row["delivery_id"], state),
            )
            conn.commit()
            if updated.rowcount != 1:
                return None
            return OutboxLease(
                delivery_id=str(row["delivery_id"]),
                payload=payload,
                attempts=int(row["attempts"]) + 1,
                previous_unanswered=unanswered,
                unrecorded_attempt=unrecorded,
                conditional=conditional,
            )

    def release_outbox(
        self, delivery_id: str, *, reason: str, retry_after_sec: float, attempts: Optional[int] = None
    ) -> bool:
        """Return a leased row to its queue; with ``attempts``, only while that attempt holds it (_held_by)."""
        held, args = _held_by(attempts)
        with self._connect() as conn:
            updated = conn.execute(
                f"""
                UPDATE outbox
                SET state={_OUTBOX_REQUEUE}, available_at=?, lease_until=0, last_error=?
                WHERE delivery_id=? AND {held}
                """,
                (
                    time.time() + max(0.0, retry_after_sec),
                    str(reason)[:500],
                    delivery_id,
                    *args,
                ),
            )
            return updated.rowcount == 1

    def hold_outbox(
        self,
        delivery_id: str,
        reason: str,
        *,
        attempts: Optional[int] = None,
        kind: str = "",
        retry_after_sec: float = 5.0,
    ) -> bool:
        # A hold returns its attempt to the count; stamps for that attempt move with it. ``kind`` names the Host
        # answer type of a hold only the owner can end (host.OWNER_HOLD_KINDS), "" otherwise.
        held, args = _held_by(attempts)
        due = time.time() + max(1.0, float(retry_after_sec))
        with self._connect() as conn:
            updated = conn.execute(
                f"UPDATE outbox SET state={_OUTBOX_REQUEUE},available_at=?,lease_until=0,hold_kind=?,hold_kind_due=?,"
                "last_error=?,attempts=MAX(0,attempts-1),payload_json=CASE "
                "WHEN json_extract(payload_json,?)=attempts "
                "THEN json_set(payload_json,?,MAX(0,attempts-1),?,MAX(0,attempts-1)) "
                "WHEN json_extract(payload_json,?)=attempts THEN json_set(payload_json,?,MAX(0,attempts-1)) "
                f"ELSE payload_json END WHERE delivery_id=? AND {held}",
                (due, str(kind or ""), due, reason, _FILE_STAMP_PATH, _FILE_STAMP_PATH, _STAMP_PATH,
                 _STAMP_PATH, _STAMP_PATH, delivery_id, *args))
            return updated.rowcount == 1

    def mark_outbox_failed(self, delivery_id: str, *, reason: str, report=None,
                           state: str = "failed", attempts: Optional[int] = None) -> bool:
        if state not in {"failed", "uncertain"}:
            raise ValueError("terminal outbox state must be failed or uncertain")
        held, args = _held_by(attempts)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"SELECT payload_json FROM outbox WHERE delivery_id=? AND {held}",
                               (delivery_id, *args)).fetchone() if state == "uncertain" else None
            payload = json.loads(row[0]) if row is not None else None
            if payload is not None:
                payload["_terminal_outcome"] = "uncertain"
            updated = conn.execute(
                f"""
                UPDATE outbox
                SET state='failed', lease_until=0, failed_at=?, last_error=?,
                    payload_json=COALESCE(?,payload_json)
                WHERE delivery_id=? AND {held}
                """,
                (time.time(), str(reason)[:500], _json(payload) if payload is not None else None,
                 delivery_id, *args),
            )
            if attempts is not None and updated.rowcount != 1:
                conn.rollback()  # another claim holds the row: its record and history stay as they are
                return False
            self._add_reports(conn, delivery_id, [report] if report else [])
            conn.commit()
            return updated.rowcount == 1

    def start_outbox_call(self, delivery_id: str, attempts: int, payload: Dict[str, Any]) -> bool:
        """Store a send row's record with its CALL_STARTED marker before the call it names; ``False``, with nothing
        stored, when this attempt no longer holds the lease (the row was released or claimed again)."""
        with self._connect() as conn:
            updated = conn.execute(
                f"UPDATE outbox SET payload_json=? WHERE delivery_id=? AND state IN {_OUTBOX_LEASED} AND attempts=?",
                (_json(payload), delivery_id, int(attempts)),
            )
            return updated.rowcount == 1

    def record_transfer(self, delivery_id: str, attempts: int, transfer: Dict[str, Any], *, lease_sec: float) -> bool:
        """Keep a send attempt's newest observation of its file request, and its lease at least ``lease_sec`` more.

        Only while that attempt holds the row, as start_outbox_call: once the row was released, ended or claimed again,
        nothing changes (``False``). It is a separate column, so the row's record, answers and state never move with
        it, and it stays as last written after the row ends, for the receipt.
        """
        with self._connect() as conn:
            updated = conn.execute(
                "UPDATE outbox SET transfer_json=?, lease_until=MAX(lease_until, ?) "
                f"WHERE delivery_id=? AND state IN {_OUTBOX_LEASED} AND attempts=?",
                (_json(transfer), time.time() + max(0.0, lease_sec), delivery_id, int(attempts)),
            )
            return updated.rowcount == 1

    def checkpoint_outbox(self, delivery_id: str, payload: Dict[str, Any], *, report=None,
                          sent: Optional[Sequence[Any]] = None, attempts: Optional[int] = None,
                          refresh: Optional[Sequence[Any]] = None) -> bool:
        """Retain confirmed text chunks before attempting the next provider call.

        ``sent`` remembers a just-confirmed own message: its exact creation receipt is what
        later identifies a reaction on it as a reaction on this bot's words. An album confirms
        several at once: then ``report`` and ``sent`` are lists, one entry per message. With
        ``attempts`` nothing at all is stored unless that attempt holds the row (``False``).
        A ``sent`` row of 12 values also records the message's description for reposts
        (forwarding.py), unless what is retained is later by Telegram's times (_remember_own_send).
        ``refresh`` is ``(account_id, chat_id, message_id, topic_id, forum, description)``: a
        confirmed edit's new description of the message it changed, stored in the same commit
        unless the recorded one is newer by Telegram's times. The owner bot's store keeps
        neither (it never reposts).
        """
        reports = report if isinstance(report, list) else [report] if report else []
        rows = sent if isinstance(sent, list) else [sent] if sent else []
        held, args = _held_by(attempts)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if refresh:
                if not self.owner_bot and _remember_confirmed_edit(conn, refresh):
                    payload = {**payload, forwarding.EDIT_REFRESHED: True}
            updated = conn.execute(
                f"UPDATE outbox SET payload_json=? WHERE delivery_id=? AND {held}",
                (_json(payload), delivery_id, *args),
            )
            if (attempts is not None or refresh) and updated.rowcount != 1:
                conn.rollback()
                return False
            for row in rows:
                if row:
                    # Under Telegram's number however the row spelled the chat: there an update's edit of the same
                    # message finds it (_forget_message), and every spelling reads it (_chat_keys).
                    row = (row[0], _chat_key(row[1]), *row[2:])
                    if self.owner_bot:
                        conn.execute(_REMEMBER_MESSAGE, row[:10])
                    else:
                        _remember_own_send(conn, row)
            self._add_reports(conn, delivery_id, [entry for entry in reports if entry])
            conn.commit()
            return updated.rowcount == 1

    def mark_delivered(
        self, delivery_id: str, *, provider_receipt: Dict[str, Any], report=None, attempts: Optional[int] = None
    ) -> bool:
        held, args = _held_by(attempts)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                f"""
                UPDATE outbox
                SET state='delivered', lease_until=0, delivered_at=?,
                    provider_receipt_json=?, last_error=''
                WHERE delivery_id=? AND {held}
                """,
                (time.time(), _json(provider_receipt), delivery_id, *args),
            )
            if attempts is not None and updated.rowcount != 1:
                conn.rollback()
                return False
            self._add_reports(conn, delivery_id, [report] if report else [])
            conn.commit()
            return updated.rowcount == 1

    def _add_reports(self, conn, delivery_id, reports):
        if not reports:
            return
        row = conn.execute("SELECT reports_json, answered FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone()
        entries = json.loads(row["reports_json"])
        keys = {(x["payload"]["part_id"], x["payload"]["state"]) for x in entries}
        for report in reports:
            if row["answered"] and report["state"] in ("failed", "uncertain"):
                # Written in the commit that ends the row, so whichever version sends it carries the same facts.
                report = {**report, "message": {**report["message"], "answered": True}}
            key = (report["part_id"], report["state"])
            if key not in keys:
                entries.append({"payload": report, "acked": False, "attempts": 0, "available_at": time.time(), "error": ""})
                keys.add(key)
        self._write_reports(conn, delivery_id, entries)

    @staticmethod
    def _write_reports(conn, delivery_id, entries):
        due = min((x["available_at"] for x in entries if not (x["acked"] or x.get("superseded"))), default=0)
        conn.execute("UPDATE outbox SET reports_json=?, report_due_at=? WHERE delivery_id=?", (_json(entries), due, delivery_id))

    def next_delivery_report(self):
        now = time.time()
        with self._connect() as conn:
            row = conn.execute("SELECT delivery_id,reports_json FROM outbox "
                               "WHERE report_due_at>0 AND report_due_at<=? ORDER BY report_due_at LIMIT 1", (now,)).fetchone()
            if row:
                delivery_id = row["delivery_id"]
                entries = json.loads(row["reports_json"])
                for index, entry in enumerate(entries):
                    if entry["acked"] or entry.get("superseded") or entry["available_at"] > now:
                        continue
                    report = entry["payload"]
                    if (report.get("message") or {}).get("method") == "editMessageCaption":
                        return self._caption_report(conn, delivery_id, index, now)
                    return delivery_id, index, report
        return None

    def _caption_report(self, conn, delivery_id, index, now):
        """Reconcile an obsolete pending report before handing any payload to the Host."""
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT payload_json,last_error,reports_json FROM outbox WHERE delivery_id=?",
                           (delivery_id,)).fetchone()
        entries = json.loads(row["reports_json"])
        entry = entries[index]
        if entry["acked"] or entry.get("superseded") or entry["available_at"] > now:
            return delivery_id, index, None
        payload = json.loads(row["payload_json"])
        end, value = caption_recorded_end(payload, terminal_error=row["last_error"])
        report = entry["payload"]
        if not end:
            return delivery_id, index, report
        desired = (delivery_report(delivery_id, payload, part_id="0", state=end, receipt=value["result"])
                   if end == "delivered" else delivery_report(delivery_id, payload, part_id="status", state=end, error=value))
        if desired == report:
            return delivery_id, index, report
        entry["superseded"] = True
        # An acknowledged Host key is immutable, even if it has an obsolete reason. Never claim we corrected it.
        host_key = ("account_id", "part_id", "state")  # delivery_id is shared by all entries of this row
        if desired and not any(
            e["payload"] == desired and not e.get("superseded")
            or e["acked"] and all(e["payload"][key] == desired[key] for key in host_key)
            for e in entries
        ):
            entries.append({"payload": desired, "acked": False, "attempts": 0, "available_at": now, "error": ""})
            index, report = len(entries) - 1, desired
        else:
            report = None
        self._write_reports(conn, delivery_id, entries)
        conn.commit()
        return delivery_id, index, report

    def finish_delivery_report(self, delivery_id, index, *, error=""):
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            entries = json.loads(conn.execute("SELECT reports_json FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone()[0])
            entry = entries[index]
            entry["attempts"] += 1
            entry.update(acked=not error, error=error, available_at=time.time() + min(300, 2 ** min(entry["attempts"], 8)))
            self._write_reports(conn, delivery_id, entries)
            conn.commit()

    def message_author(self, account_id: str, chat_id: str, message_id: Any, *,
                       person: bool = False) -> Optional[Tuple[str, bool]]:
        """``(author_id, is_self)`` of one recorded message, else ``None``. With ``person`` an unproven ID is blank."""
        with self._connect() as conn:
            row = _retained_message(conn, account_id, chat_id, message_id)
        if row is None:
            return None
        if person and not row["is_self"] and not row["author_is_person"]:
            return "", False
        return str(row["author_id"] or ""), bool(row["is_self"])

    def reaction_target(self, account_id: str, chat_id: str, message_id: int) -> Dict[str, Any]:
        """What retained records say about one message's conversation, from indexed rows only.

        ``retained`` names the exact message and its topic. Otherwise ``forum`` is what the newest
        retained message of this chat that says anything recorded (1, 0 or None). In a private chat
        only a topic message says, so a later message outside a topic leaves its topics shown.
        """
        with self._connect() as conn:
            row = _retained_message(conn, account_id, chat_id, message_id)
            if row is not None:
                return {"retained": True, "topic_id": str(row["topic_id"]), "media_group_id": str(row["media_group_id"])}
            scope = SimpleNamespace(account_id=account_id, conversation_id=_chat_key(chat_id))
            return {"retained": False, "forum": _newest_chat_forum(conn, scope)}

    def caption_edit_target(self, account_id: str, chat_id: str, message_id: int, *,
                            queued: str = "", original_delivery_id: str = "") -> Dict[str, Any]:
        """Read the target and its indexed edit state; a worker's own row is not an earlier edit."""
        with self._connect() as conn:
            conn.execute("BEGIN")
            row = _retained_message(conn, account_id, chat_id, message_id)
            if row is None:
                return {"retained": False}
            snapshot = forwarding.read_snapshot(row["source_json"])
            # An ignored edit left only its stale mark (_forget_message): no earlier send receipt stands in for what
            # the message holds now. A row an earlier version wrote has neither and keeps that path.
            stale = snapshot is None and forwarding.read_stale(row["source_json"]) is not None
            send_media = (_legacy_send_media(conn, original_delivery_id, row)
                          if original_delivery_id and not stale else None)
            if send_media and snapshot and (forwarding.media_identity(send_media) != forwarding.media_identity(snapshot)
                                            or send_media.get("album") != snapshot.get("album")):
                send_media = None
            own = bool(row["is_self"] or send_media)
            edits = _message_edits(conn, account_id, chat_id, (message_id,)) if own else {}
            return {"retained": True, "own": own, "stale": stale, "topic_id": str(row["topic_id"] or ""),
                    "snapshot": snapshot, "send_media": send_media,
                    "edits": _edit_state(edits.get(message_id, ()), float(row["source_recorded_at"] or 0),
                                         after=_outbox_lane(conn, queued))}

    def forward_sources(self, account_id: str, chat_id: str, message_ids: Sequence[int], *,
                        queued: str = "") -> Dict[int, Optional[Dict[str, Any]]]:
        """forwarding.assess's records of these messages of one chat under one bot, read in one transaction.

        Per message: ``None`` when this bot retains no row for it, else its ``topic_id``, its ``snapshot`` (``None``
        when no current description is recorded), ``edits`` (_edit_state) and ``album_known``, the members of its album
        this bot knows. ``queued`` is the repost row asking, from the outbox. A few indexed reads, whatever the
        history: the messages by key, this bot's edits of the chosen IDs (including channel posts), each album once.
        """
        ids = [int(message_id) for message_id in message_ids]
        records: Dict[int, Optional[Dict[str, Any]]] = {message_id: None for message_id in ids}
        if not ids:
            return records
        with self._connect() as conn:
            conn.execute("BEGIN")
            # Each message under Telegram's number first, as _retained_message reads one (_chat_keys).
            rows: Dict[int, sqlite3.Row] = {}
            for key in _chat_keys(chat_id):
                missing = [message_id for message_id in ids if message_id not in rows]
                if not missing:
                    break
                marks = ",".join("?" * len(missing))
                rows.update((int(row["message_id"]), row) for row in conn.execute(
                    "SELECT message_id, chat_id, topic_id, media_group_id, source_json, source_recorded_at "
                    f"FROM telegram_messages WHERE account_id=? AND chat_id=? AND message_id IN ({marks})",
                    (str(account_id), key, *missing)))
            edits = _message_edits(conn, account_id, chat_id, ids)
            after = _outbox_lane(conn, queued)
            albums: Dict[Tuple[str, str], List[int]] = {}
            for message_id, row in rows.items():
                album = (str(row["chat_id"]), str(row["media_group_id"] or ""))
                if album[1] and album not in albums:
                    albums[album] = [int(member[0]) for member in conn.execute(
                        _ALBUM_MEMBERS, (str(account_id), *album))]
                records[message_id] = {
                    "topic_id": str(row["topic_id"] or ""),
                    "snapshot": forwarding.read_snapshot(row["source_json"]),
                    "edits": _edit_state(edits.get(message_id, ()), float(row["source_recorded_at"] or 0), after=after),
                    "album_known": albums.get(album, []),
                }
            conn.execute("COMMIT")
        return records

    def outbox_request_record(self, delivery_id: str) -> Optional[tuple[Dict[str, Any], bool]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json, state FROM outbox WHERE delivery_id=?", (delivery_id,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload_json"]), row["state"] in ("direct_pending", "direct_leased")

    def outbox_payload(self, delivery_id):
        record = self.outbox_request_record(delivery_id)
        return record[0] if record is not None else {}

    def delivery_receipt(self, delivery_id: str) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state, attempts, created_at, delivered_at, provider_receipt_json, last_error, payload_json, "
                "reports_json, transfer_json FROM outbox WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
        if row is None:
            return {"state": "not_found"}
        state = {"direct_pending": "pending", "direct_leased": "leased"}.get(row["state"], row["state"])
        payload = json.loads(row["payload_json"])
        reaction = payload.get("kind") == "operation" and payload.get("method") == "setMessageReaction"
        reporting = payload.get("_reporting") or {}
        # Until a row is delivered its provider receipt is empty; the messages Telegram confirmed so far, such as an
        # accepted album's that ended uncertain, are in this same record. An answer stored without its message id (an
        # earlier version kept any ok) is shown apart, as stored, and confirms nothing.
        answers = stored_answers(payload)
        provider_receipt = json.loads(row["provider_receipt_json"] or "{}")
        error = str(row["last_error"])
        delivered_at = row["delivered_at"]
        if state == "delivered" and provider_receipt.get("messages") == []:  # a text 0.18.0 refuses (text_blank)
            state, error, delivered_at = "failed", "Nothing was sent: the rendered text is blank.", None
        note = ""
        if payload.get("kind") == forwarding.FORWARD_KIND:
            if state == "failed" and payload.get("_terminal_outcome") != "uncertain":
                recorded, outcome = forwarding.recorded_end(payload, call_open=CALL_STARTED in payload)
                if recorded:
                    cause = "" if recorded == "delivered" else str(outcome)[:500]
                    if recorded != state or cause != error:
                        note = f"Read from this repost's own record ({recorded}); nothing is sent again."
                    if recorded == "delivered":
                        provider_receipt = provider_receipt or outcome
                    state, error = recorded, cause
            if answers is not None and state != "delivered":
                # A delivered repost already has its receipt. Only incomplete deliveries need the separate
                # list of confirmed messages, without the repeated words or the files' handles.
                answers = ([forwarding.receipt_message(answer) for answer in forwarding.confirmed_messages(payload)],
                           answers[1])
        elif recorded_caption_edit(payload) and state in ("delivered", "failed"):
            recorded, outcome = caption_recorded_end(payload, terminal_error=error)
            if recorded == "delivered":
                provider_receipt = outcome
                if state != recorded:
                    note = "Read from this caption edit's confirmed answer; nothing is sent again."
                state, error = recorded, ""
            elif recorded == "uncertain":
                state, error = recorded, outcome
            elif recorded == "failed":
                state, error = recorded, outcome
        # The bytes a file send was queued with (0.12.1); a row queued earlier names only its path, unproven.
        files = [{"file_name": pathlib.PurePath(str(item["path"])).name, "source_path": str(item.get("source") or ""),
                  "copy_path": str(item["path"]), "sha256": str(item.get("sha256") or ""),
                  "size_bytes": item.get("size")} for item in outbox_files.records(payload)]
        recorded_account = canonical_bot_id(payload.get(forwarding.EDIT_ACCOUNT) or payload.get("account_id"))
        uncertain = payload.get("_terminal_outcome") == "uncertain" and not (
            recorded_caption_edit(payload) and state == "delivered")
        return {
            # -1: the outbox has not yet asked this Host.
            **({"history_limitation": "Host history for reactions is unavailable: this receipt stays local."}
               if reaction and (reporting.get("version") != -1 or state != "pending")
               and reporting.get("explicit_completion") != 1
               and not any(entry["acked"] for entry in json.loads(row["reports_json"])) else {}),
            **({"account_id": recorded_account} if recorded_account else {}),
            "state": ("held" if state == "pending" and str(row["last_error"]).startswith("Held:")
                      else "uncertain" if uncertain else state),
            "attempts": int(row["attempts"]),
            "queued_at": _timestamp(row["created_at"]),
            "delivered_at": _timestamp(delivered_at),
            "provider_receipt": provider_receipt,
            **({"confirmed_messages": answers[0], **({"answers_without_message_id": answers[1]} if answers[1] else {})}
               if answers is not None and state != "delivered" else {}),
            **({"parts": len(chunks)} if len(chunks := payload.get("_rendered_chunks") or ()) > 1 else {}),
            **({"files": files} if files else {}),
            **_transfer_receipt(row["transfer_json"]),
            "error": error,
            **({"note": note} if note else {}),
            "delivery_reporting": payload.get("_reporting", {"version": 0, "status": "legacy_unconfirmed"}),
            "history_reports": json.loads(row["reports_json"]),
        }

    def offered_groups(self, account_id: str, *, group_only: bool = False) -> List[Dict[str, str]]:
        """Connect choices of one bot; reads its chat projection, never message history."""
        with self._connect() as conn:
            return discovery.offered_groups(conn, account_id, group_only=group_only)

    def card_snapshot(self, now: Optional[float] = None, window_s: float = RECENT_PROBLEM_WINDOW_S) -> Dict[str, Any]:
        """Additive status facts for the Widgets card: recent terminal problems with their time, and every hold reason.

        Lifetime totals stay in status_snapshot(); these count only rows that ended within ``window_s``. An
        uncertain send is a failed row whose payload marks ``_terminal_outcome`` uncertain (as status_snapshot
        counts it); a withheld reaction is not an inbound failure. ``handoff_retrying`` counts waiting updates whose
        last attempt failed, by where it stopped (download, handoff, not recorded; see _INBOX_RETRYING).
        """
        with self._connect() as conn:
            return self._card_facts(conn, time.time() if now is None else float(now), window_s)

    def status_snapshot(self) -> Dict[str, Any]:
        with self._connect() as conn:
            return self._status_counts(conn)

    def read_status(self, now: Optional[float] = None,
                    window_s: float = RECENT_PROBLEM_WINDOW_S) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """``(status_snapshot(), card_snapshot())`` read in ONE SQLite read transaction: one consistent moment.

        Read separately, a send finishing between the two reads could be counted as sending in one and as failed
        in the other.
        """
        now = time.time() if now is None else float(now)
        with self._connect() as conn:
            conn.execute("BEGIN")  # deferred: the first SELECT fixes the snapshot every later SELECT reads
            try:
                shared = self._shared_facts(conn, now - float(window_s))  # read once, used by both groups
                return self._status_counts(conn, shared), self._card_facts(conn, now, window_s, shared)
            finally:
                conn.rollback()  # nothing was written

    @staticmethod
    def _shared_facts(conn: sqlite3.Connection, since: float) -> Dict[str, Any]:
        """The passes the totals and the card both need, read once by read_status():

        ``failed`` (_FAILED_PASS): failed rows, of them uncertain, recent failed, recent uncertain, and recent failed /
        uncertain confirmed in part; ``inbox_failed``: refused rows that are withheld reactions, refused rows (not
        withheld, nor left with an earlier owner bot, nor from a sender outside the owner's list) within the window,
        rows left with an earlier owner bot (OWNER_BOT_CHANGED), rows from senders outside the list (SENDER_FILTERED);
        ``held``: each hold note with its count and kind.
        """
        failed = tuple(int(value) for value in conn.execute(_FAILED_PASS, (since, since)).fetchone())
        inbox_failed = tuple(int(value) for value in conn.execute(
            "SELECT IFNULL(SUM(last_error=?),0), IFNULL(SUM(last_error NOT IN (?,?,?) AND failed_at>=?),0), "
            "IFNULL(SUM(last_error=?),0), IFNULL(SUM(last_error=?),0) FROM inbox WHERE state='failed'",
            (REACTION_WITHHELD, REACTION_WITHHELD, OWNER_BOT_CHANGED, SENDER_FILTERED, since, OWNER_BOT_CHANGED,
             SENDER_FILTERED)).fetchone())
        # Each reason once, with the Host answer type it came from (hold_kind; a row held before 0.13.1 kept none).
        held = conn.execute(
            f"SELECT last_error, COUNT(*), MAX({_HOLD_KIND}) FROM outbox "
            f"WHERE state IN {_OUTBOX_PENDING} AND last_error LIKE 'Held:%' "
            "GROUP BY last_error ORDER BY COUNT(*) DESC, last_error").fetchall()
        return {"failed": failed, "inbox_failed": inbox_failed, "held": held}

    @classmethod
    def _card_facts(cls, conn: sqlite3.Connection, now: float, window_s: float,
                    shared: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        since = now - float(window_s)
        shared = cls._shared_facts(conn, since) if shared is None else shared
        failed, held = shared["failed"], shared["held"]
        def one(sql: str, params: tuple = ()) -> Any:
            return conn.execute(sql, params).fetchone()

        # Each kind's newest row gives its last time and error. outbox_failed_idx walks the failed rows newest first,
        # so each query reads the outcome mark only until its first match; a kind the shared pass counted none of
        # (same snapshot) is not looked for, since that walk would read every failed row to find nothing.
        newest_failed = one(f"SELECT failed_at, last_error, rowid FROM outbox WHERE state='failed' AND NOT ({_UNCERTAIN}) "
                            "ORDER BY failed_at DESC, rowid DESC LIMIT 1") if failed[0] - failed[1] else None
        newest_uncertain = one(f"SELECT failed_at, last_error, rowid FROM outbox WHERE state='failed' AND {_UNCERTAIN} "
                               "ORDER BY failed_at DESC, rowid DESC LIMIT 1") if failed[1] else None
        # The newest failed send of either kind, by the same order the two queries use.
        newest_send = max((row for row in (newest_failed, newest_uncertain) if row is not None),
                          key=lambda row: (row["failed_at"] or 0, row["rowid"]), default=None)
        newest_in = one("SELECT failed_at, last_error FROM inbox WHERE state='failed' AND last_error NOT IN (?,?,?) "
                        "ORDER BY failed_at DESC, update_id DESC LIMIT 1",
                        (REACTION_WITHHELD, OWNER_BOT_CHANGED, SENDER_FILTERED))
        # Waiting updates whose last attempt failed, by where it stopped (_INBOX_RETRYING). The error shown is the
        # latest failed attempt's (by when it ended; rows whose end was not recorded come after, newest update first).
        handoff = one(
            f"SELECT COUNT(*), MIN(received_at), MIN(available_at), SUM({_STAGE}='submit'), "
            f"SUM({_STAGE}='download'), SUM({_STAGE_AT}=0) FROM inbox WHERE {_INBOX_RETRYING}")
        newest_wait = one(f"SELECT last_error, {_STAGE} AS stage, {_STAGE_AT} AS ended FROM inbox "
                          f"WHERE {_INBOX_RETRYING} ORDER BY ended DESC, update_id DESC LIMIT 1")
        return {
            "recent_problems": {
                "window_seconds": int(window_s),
                "outbound": {
                    "failed": failed[2], "uncertain": failed[3],
                    # Of those, how many Telegram confirmed in part (the receipt's confirmed_messages lists them).
                    "failed_partly_confirmed": failed[4], "uncertain_partly_confirmed": failed[5],
                    "last_failed_at": _timestamp(newest_failed["failed_at"] if newest_failed else None),
                    "last_uncertain_at": _timestamp(newest_uncertain["failed_at"] if newest_uncertain else None),
                    "last_error": ({"at": _timestamp(newest_send["failed_at"]),
                                    "state": "uncertain" if newest_send is newest_uncertain else "failed",
                                    "text": str(newest_send["last_error"] or "")} if newest_send else None),
                    # Each kind's own newest error, so a newer unknown outcome never hides the last refusal.
                    "last_failed_error": _card_error(newest_failed, "failed"),
                    "last_uncertain_error": _card_error(newest_uncertain, "uncertain"),
                },
                "inbound": {
                    "failed": shared["inbox_failed"][1],
                    "last_failed_at": _timestamp(newest_in["failed_at"] if newest_in else None),
                    "last_error": ({"at": _timestamp(newest_in["failed_at"]), "state": "failed",
                                    "text": str(newest_in["last_error"] or "")} if newest_in else None),
                },
            },
            "handoff_retrying": {
                "count": int(handoff[0]),
                # Where the attempts stopped: passing to Ouroboros, downloading from Telegram, or not recorded.
                "submit": int(handoff[3] or 0), "download": int(handoff[4] or 0),
                "other": int(handoff[0]) - int(handoff[3] or 0) - int(handoff[4] or 0),
                "since": _timestamp(handoff[1]) if handoff[0] else "",
                "next_attempt_at": _timestamp(handoff[2]) if handoff[0] else "",
                "last_error": str(newest_wait["last_error"] or "") if newest_wait else "",
                "last_stage": str(newest_wait["stage"] or "") if newest_wait else "",
                # When that attempt ended, where recorded ("" for a row whose end was not recorded).
                "last_error_at": _timestamp(newest_wait["ended"]) if newest_wait else "",
                # Whether that note's attempt has a recorded end: a row 0.13.0 released or deferred after a rollback
                # has none, and its note may be a busy deferral's, so nothing shows that its last attempt failed.
                "last_error_recorded": bool(newest_wait and newest_wait["ended"]),
                # Whether that error is the latest: only when its own end is recorded and so is every other waiting
                # update's; else it is an example (or, unrecorded itself, a note an earlier version left).
                "last_error_newest": bool(newest_wait and newest_wait["ended"]) and not int(handoff[5] or 0),
            },
            "not_heard": unheard.people(conn, now),
            "held_reasons": [{"reason": str(row[0])[len("Held:"):].strip(), "note": str(row[0]), "count": int(row[1]),
                              **({"kind": str(row[2])} if row[2] else {})}
                             for row in held],
        }

    def _status_counts(self, conn: sqlite3.Connection, shared: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        shared = self._shared_facts(conn, time.time()) if shared is None else shared
        failed, withheld, retired = shared["failed"], shared["inbox_failed"][0], shared["inbox_failed"][2]
        filtered = shared["inbox_failed"][3]
        inbox = {
            str(row["state"]): int(row["count"])
            for row in conn.execute(
                "SELECT state, COUNT(*) AS count FROM inbox GROUP BY state"
            )
        }
        outbox = {
            str(row["state"]): int(row["count"])
            for row in conn.execute(
                "SELECT state, COUNT(*) AS count FROM outbox GROUP BY state"
            )
        }
        work = {
            str(row["state"]): int(row["count"])
            for row in conn.execute(
                "SELECT state, COUNT(*) AS count FROM presence_work GROUP BY state"
            )
        }
        last_event = conn.execute(
            "SELECT MAX(received_at) AS ts FROM inbox"
        ).fetchone()["ts"]
        last_delivery = conn.execute(
            "SELECT MAX(delivered_at) AS ts FROM outbox"
        ).fetchone()["ts"]
        return {
            "telegram_offset": self._metadata_int(conn, "telegram_offset"),
            "inbox_waiting": inbox.get("pending", 0),
            "inbox_leased": inbox.get("leased", 0),
            "inbox_submitted": inbox.get("submitted", 0),
            # Retained events whose original attempt or child is still observed.
            "inbox_retained": conn.execute(
                "SELECT COUNT(DISTINCT event_id) FROM presence_work "
                "WHERE role IN ('turn','child') AND state IN ('pending','leased')"
            ).fetchone()[0],
            "inbox_failed": inbox.get("failed", 0) - withheld - retired - filtered,
            "reactions_withheld": withheld,
            # Updates from senders outside the owner's list, settled without reaching Ouroboros (senders.py), and what
            # waited from a person Ouroboros stopped hearing (stop_hearing).
            "senders_filtered": filtered,
            # The owner bot's store only: updates left with a bot the bridge no longer reads (OWNER_BOT_CHANGED).
            **({"inbox_retired": retired} if self.owner_bot else {}),
            "outbox_waiting": outbox.get("pending", 0) + outbox.get("direct_pending", 0),
            # The same held rows the card groups by reason (_shared_facts).
            "outbox_held": sum(int(row[1]) for row in shared["held"]),
            "outbox_leased": outbox.get("leased", 0) + outbox.get("direct_leased", 0),
            "outbox_delivered": outbox.get("delivered", 0),
            # The shared pass over the failed rows (_FAILED_PASS): all of them, and those whose outcome is unknown.
            "outbox_failed": failed[0] - failed[1],
            "outbox_uncertain": failed[1],
            "work_waiting": work.get("pending", 0),
            "work_leased": work.get("leased", 0),
            "work_terminal": sum(
                work.get(state, 0) for state in ("completed", "failed", "cancelled")
            ),
            "delivery_reports_pending": conn.execute("SELECT COUNT(*) FROM outbox WHERE report_due_at>0").fetchone()[0],
            "delivery_reports_held": conn.execute(_HELD_REPORTS).fetchone()[0],
            "group_backfill_unreadable": discovery.backfill_unreadable(conn),
            "last_event_at": _timestamp(last_event),
            "last_delivery_at": _timestamp(last_delivery),
        }

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata(
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbox(
                    event_id TEXT PRIMARY KEY,
                    update_id INTEGER NOT NULL UNIQUE,
                    conversation_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','leased','submitted','failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL,
                    lease_until REAL NOT NULL DEFAULT 0,
                    received_at REAL NOT NULL,
                    submitted_at REAL,
                    failed_at REAL,
                    submission_ref TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS inbox_ready_idx
                    ON inbox(state, available_at, lease_until, update_id);
                """
                + _PRESENCE_WORK_TABLE.format(name="presence_work")
                + """;
                CREATE INDEX IF NOT EXISTS presence_work_ready_idx
                    ON presence_work(state, available_at, lease_until, created_at);
                """
                + discovery.GROUPS_TABLE
                + ";"
                + _MESSAGES_TABLE
                + ";"
                + _MESSAGES_FORUM_INDEX
                + ";"
                + _MESSAGES_ALBUM_INDEX
                + ";"
                + _DOWNLOAD_FAILURES_TABLE
                + ";"
                + _TYPING_TABLE
                + ";"
                + unheard.TABLE
            )
            conn.execute("BEGIN IMMEDIATE")
            self._ensure_outbox_schema(conn)
            conn.execute(_OPEN_CONVERSATIONS_INDEX)
            inbox_columns = {r[1] for r in conn.execute("PRAGMA table_info(inbox)")}
            if "host_receipt_json" not in inbox_columns:
                conn.execute("ALTER TABLE inbox ADD COLUMN host_receipt_json TEXT NOT NULL DEFAULT ''")
            # 0.13.1 marks and their stamps (see _STAGE): additive, with defaults, so 0.13.0's inserts still work.
            # 0.16.0 sender_proof (senders.py): nullable, so adding it rewrites no row, an earlier version's insert
            # leaves it NULL (read by that version's rule) and its own event stays exactly as that version wrote it.
            for column, kind in (("last_stage", "TEXT NOT NULL DEFAULT ''"), ("last_stage_at", "REAL NOT NULL DEFAULT 0"),
                                 ("last_stage_due", "REAL NOT NULL DEFAULT 0"),
                                 ("place_binding_json", "TEXT NOT NULL DEFAULT ''"), ("sender_proof", "TEXT")):
                if column not in inbox_columns:
                    conn.execute(f"ALTER TABLE inbox ADD COLUMN {column} {kind}")
            message_columns = {r[1] for r in conn.execute("PRAGMA table_info(telegram_messages)")}
            for column, kind in _MESSAGE_SOURCE_COLUMNS:
                if column not in message_columns:
                    conn.execute(f"ALTER TABLE telegram_messages ADD COLUMN {column} {kind}")
            typing_columns = {r[1] for r in conn.execute("PRAGMA table_info(typing_requests)")}
            if "place_binding_json" not in typing_columns:
                conn.execute("ALTER TABLE typing_requests ADD COLUMN place_binding_json TEXT NOT NULL DEFAULT ''")
            if "role" not in {r[1] for r in conn.execute("PRAGMA table_info(presence_work)")}:
                self._key_work_by_reference(conn)
            conn.commit()
            self._import_legacy_offset(conn)
        discovery.backfill_legacy(self._connect)

    @staticmethod
    def _ensure_outbox_schema(conn: sqlite3.Connection) -> None:
        """Widen the outbox CHECK in the setup transaction; preserve rowids and retained receipts."""
        table = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='outbox'").fetchone()
        if table is None:
            conn.execute(_OUTBOX_TABLE.format(name="outbox"))
        else:
            # These are the existing additive upgrades, independent of the state CHECK.
            columns = {r[1] for r in conn.execute("PRAGMA table_info(outbox)")}
            for column, definition in (
                ("reports_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("report_due_at", "REAL NOT NULL DEFAULT 0"),
                ("transfer_json", "TEXT NOT NULL DEFAULT ''"),
                ("hold_kind", "TEXT NOT NULL DEFAULT ''"),
                ("hold_kind_due", "REAL NOT NULL DEFAULT 0"),
                ("answered", "INTEGER NOT NULL DEFAULT 0"),  # 0.18.0 (owe_bad_end); earlier versions' inserts leave it 0
            ):
                if column not in columns:
                    conn.execute(f"ALTER TABLE outbox ADD COLUMN {column} {definition}")
            if "'direct_pending'" not in table[0]:
                fields = (
                    "rowid, delivery_id, payload_json, state, attempts, available_at, lease_until, created_at, "
                    "delivered_at, failed_at, provider_receipt_json, last_error, reports_json, report_due_at, "
                    "transfer_json, hold_kind, hold_kind_due, answered"
                )
                conn.execute(_OUTBOX_TABLE.format(name="outbox_with_direct_states"))
                conn.execute(f"INSERT INTO outbox_with_direct_states({fields}) SELECT {fields} FROM outbox")
                conn.execute("DROP TABLE outbox")
                conn.execute("ALTER TABLE outbox_with_direct_states RENAME TO outbox")
        conn.execute("CREATE INDEX IF NOT EXISTS outbox_ready_idx "
                     "ON outbox(state, available_at, lease_until, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS outbox_reports_due ON outbox(report_due_at)")
        # 0.13.1: the status reads each kind's newest failed send by walking this index from the newest end,
        # instead of reading the outcome mark of every failed row (measured: perf_status_read.py).
        conn.execute("CREATE INDEX IF NOT EXISTS outbox_failed_idx ON outbox(state, failed_at)")
        # 0.15.1: replace the text-only partial index; older readers can recreate their own after rollback.
        # 0.16.0: rebuild once the 0.15 index keyed by the chat's spelling. After a rollback 0.15 keeps this one by
        # name and still reads its edit rows correctly, through the outbox key range instead of the chat.
        edits = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' "
                             "AND name='outbox_text_caption_edits'").fetchone()
        if edits is not None and "ltrim(" not in str(edits[0] or ""):
            conn.execute("DROP INDEX outbox_text_caption_edits")
        conn.execute(_OUTBOX_EDITS_INDEX)
        conn.execute("DROP INDEX IF EXISTS outbox_message_edits")

    @staticmethod
    def _key_work_by_reference(conn: sqlite3.Connection) -> None:
        """Rebuild the 0.4 work table, keyed by event id, under its Host reference.

        SQLite cannot change a primary key in place. Every row moves unchanged as a
        ``deferred`` handoff, so its leases, attempts and delivery identity survive.
        """
        conn.execute(_PRESENCE_WORK_TABLE.format(name="presence_work_by_ref"))
        conn.execute(
            """
            INSERT INTO presence_work_by_ref(
                work_ref, event_id, binding_id, role, event_json, state, attempts,
                available_at, lease_until, created_at, completed_at, last_error
            )
            SELECT work_ref, event_id, binding_id, 'deferred', event_json, state, attempts,
                   available_at, lease_until, created_at, completed_at, last_error
            FROM presence_work
            """
        )
        conn.execute("DROP TABLE presence_work")
        conn.execute("ALTER TABLE presence_work_by_ref RENAME TO presence_work")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS presence_work_ready_idx "
            "ON presence_work(state, available_at, lease_until, created_at)"
        )

    def _import_legacy_offset(self, conn: sqlite3.Connection) -> None:
        if self._metadata_int(conn, "telegram_offset") > 0:
            return
        legacy = self.path.parent / "offsets.json"
        if not legacy.is_file():
            return
        try:
            payload = json.loads(legacy.read_text(encoding="utf-8"))
            offset = int(payload.get("last_offset") or payload.get("offset") or 0)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return
        if offset > 0:
            conn.execute(
                "INSERT OR IGNORE INTO metadata(key, value) VALUES('telegram_offset', ?)",
                (str(offset),),
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """The kept connection, for one caller at a time.

        A transaction its caller left unfinished, by an error, is rolled back on the way out,
        as closing a per-call connection did.
        """
        with self._lock:
            if self._conn is None:
                self._conn = self._open()
            conn = self._conn
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        # A connection that cannot roll back is not reused.
                        self._conn = None
                        conn.close()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            # Set here, never inherited: synchronous is per connection, and this one makes every commit.
            conn.execute("PRAGMA synchronous=FULL")
        except BaseException:
            conn.close()
            raise
        return conn

    @staticmethod
    def _metadata_int(conn: sqlite3.Connection, key: str) -> int:
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        if row is None:
            return 0
        try:
            return max(0, int(row["value"]))
        except (TypeError, ValueError):
            return 0


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_optional_dict(raw: Any) -> Optional[Dict[str, Any]]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _card_error(row: Any, state: str) -> Optional[Dict[str, Any]]:
    return {"at": _timestamp(row["failed_at"]), "state": state, "text": str(row["last_error"] or "")} if row else None


def _timestamp(value: Any) -> str:
    if not value:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(value)))


# The receipt's ``transfer`` fields; updated_at marks observed progress, ended_at an observed end of the request.
_TRANSFER_FIELDS = ("attempt", "request", "phase", "file_bytes_written", "file_bytes_total", "started_at", "updated_at",
                    "ended_at", "answer", "error_code")
_TRANSFER_TIMES = frozenset({"started_at", "updated_at", "ended_at"})


def _transfer_receipt(stored: Any) -> Dict[str, Any]:
    """``{"transfer": ...}`` when this version observed a file request of the row, else nothing: no stage is inferred."""
    try:
        record = json.loads(stored) if stored else None
    except (TypeError, ValueError):
        return {}
    if not isinstance(record, dict):
        return {}
    return {"transfer": {key: _timestamp(record[key]) if key in _TRANSFER_TIMES else record[key]
                         for key in _TRANSFER_FIELDS if key in record}}


def _anchor(conn: sqlite3.Connection, event: Dict[str, Any], anchor: Optional[Dict[str, Any]]) -> Tuple[Any, str]:
    """The message a version-2 output answers when its anchor is one this chat captured, and that message's event.

    The Host names the last covered input by ``source_event_id`` and its exact captured
    ``message``. An anchor from another conversation, or unlike that capture, is not
    used: the reply then answers the work's own event, as without an anchor.
    """
    if not isinstance(anchor, dict) or not isinstance(anchor.get("message"), dict):
        return None, ""
    message_id = anchor["message"].get("message_id")
    if isinstance(message_id, bool) or message_id in (None, ""):
        return None, ""
    source = str(anchor.get("source_event_id") or "")
    row = conn.execute("SELECT conversation_key, payload_json FROM inbox WHERE event_id=?", (source,)).fetchone()
    if row is None or row["conversation_key"] != event.get("conversation_key"):
        return None, ""
    captured = (json.loads(row["payload_json"]).get("message") or {}).get("message_id")
    return (captured, source) if str(captured) == str(message_id) else (None, "")


def _reply_payload(event: Dict[str, Any], text: str, reply_to: Any = None, anchor_event: str = "") -> Dict[str, Any]:
    """An automatic or deferred answer to ``event``. It keeps the bot the event came through, and the owner bot's
    exact place connection, so it is sent by that bot on that connection or not at all, never through another
    (runtime._ensure_pinned_account): for either bot and from any caller. A row an earlier version queued without a
    bot stays as it is, neither migrated nor guessed. A reply to another captured message names that message's event
    (``anchor_event``), whose sender the owner's list of senders checks too."""
    payload: Dict[str, Any] = {
        "kind": "message",
        "chat_id": str(event.get("conversation_id") or ""),
        "text": str(text),
        "markdown": True,
        "_rendered_chunks": prepare_text(str(text)),
        "_reporting": event.get("_reporting", {"version": 0}),
    }
    account_id = canonical_bot_id(event.get("account_id"))
    if account_id:
        payload["account_id"] = account_id
    place_binding = event.get("_place_binding")
    if isinstance(place_binding, dict):
        payload["_place_binding"] = dict(place_binding)
    thread_id = str(event.get("thread_id") or "").strip()
    if thread_id:
        payload["topic_id"] = thread_id
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    reply_id = message.get("message_id") if reply_to in (None, "") else reply_to
    if reply_id not in (None, ""):
        payload["reply_to_message_id"] = reply_id
    if reply_to not in (None, "") and anchor_event and anchor_event != event.get("source_event_id"):
        payload[ANCHOR] = anchor_event
    return payload
