"""Exact Telegram messages reposted by the bot that knows them (forwardMessage(s), or copyMessage(s) when asked).

A forward repeats messages Telegram already holds: their words and media stay their senders', and Telegram shows where
they came from. A copy (mode ``copy``, only when asked for) repeats them without that header; a single media message's
caption can then be kept, replaced or removed. Neither downloads or uploads a file, and neither is ever used in place of
the other.

From 0.15.0 the skill keeps, for each message this bot received or itself put into a chat, a description of it as
Telegram last showed it to this bot (a "snapshot"): its sender in that chat, time, words, entities, media, protection
and, for a forward, its origin (whose words they first were).
``revision`` names that description and the message's exact address. telegram_forward shows the descriptions of the
chosen messages in the call's arguments (``source``) before anything is queued, binds the queued row to them, and the
outbox calls Telegram only while every retained description still has its revision. Telegram cannot be asked for one
particular revision: an edit this bot was never shown cannot be noticed, and what is repeated is what Telegram holds.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import events
from .formatting import _telegram_html_to_plain

FORWARD_KIND = "forward"
MODES = ("forward", "copy")
# One call repeats at most this many messages: an album has at most 10, and every one is described in the call.
MAX_MESSAGES = 10
# The queued row's copy of the descriptions the call was checked against, and of the request as accepted.
SOURCE_KEY = "_forward_source"
REQUEST_KEY = "_forward_request"
# How this bot knows a message: an update it received, or a message it put into a chat itself.
RECEIVED = "received"
SENT = "sent_by_this_bot"
EDITED = "edited_by_this_bot"
FORWARDED = "forwarded_by_this_bot"
# An operation row whose confirmed edit refreshed the edited message's description (custody: refresh_source).
EDIT_REFRESHED = "_forward_source_refreshed"
# The separate bot's edit (an unrecorded call) is journaled in its row before it is sent (runtime): EDIT_BEGUN while a
# call may be out, EDIT_UNKNOWN once an attempt began without its answer being stored, so Telegram may hold the edit.
EDIT_BEGUN = "_edit_begun"
EDIT_UNKNOWN = "_edit_unknown"
# The separate bot that actually began the edit, even when Host reporting was not available.
EDIT_ACCOUNT = "_edit_account_id"
# Telegram's final refusal (400, 403) of a repost, stored in the commit that removes the call's marker.
REFUSED_KEY = "_forward_refused"
# The bot's own edits of a message's words: its text, or the caption of its media.
EDIT_METHODS = ("editMessageText", "editMessageCaption")
CAPTION_REFUSED = "_caption_refused"
# Media that carries a caption (https://core.telegram.org/bots/api#copymessage: "New caption for media").
CAPTIONED = frozenset({"photo", "video", "animation", "audio", "document", "voice"})
_VERSION = 1


class ForwardRefused(ValueError):
    """These messages cannot be repeated as asked: ``code`` says why, in words a caller can act on. telegram_forward
    then queues nothing; the outbox, checking again before its call, sends nothing."""

    def __init__(self, code: str, message: str, **facts: Any):
        super().__init__(message)
        self.code = code
        self.facts = facts


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _name(first: Any, last: Any) -> str:
    return " ".join(part for part in (str(first or "").strip(), str(last or "").strip()) if part)


def _given_name(item: Mapping[str, Any]) -> str:
    """The file's name exactly as its sender gave it, else "". The parser names a file that has none ("document", or
    the kind and the file's handle) and adds the usual suffix of a video's or audio file's type to a name without it
    (events._moving, events._sound). Such a name may not be the one Telegram holds, so it is left out."""
    name, kind = str(item.get("file_name") or ""), str(item.get("kind") or "")
    if not name or kind in ("photo", "voice", "video_note") or (kind == "document" and name == "document"):
        return ""
    handles = [str(item.get(key) or "") for key in ("file_unique_id", "file_id")]
    if any(handle and name.startswith(f"{kind}-{handle}") for handle in handles):
        return ""
    suffixes = (events._AUDIO_SUFFIXES if kind == "audio" else events._VIDEO_SUFFIXES
                if kind in ("video", "animation") else {})
    suffix = suffixes.get(str(item.get("mime_type") or "").split(";", 1)[0].strip().lower(), "")
    return "" if suffix and name.lower().endswith(suffix) else name


def _media(attachments: Any) -> list:
    """Each attached file as Telegram described it; never its file_id (the bot's handle, not the content)."""
    media = []
    for item in attachments or ():
        if not isinstance(item, Mapping):
            continue
        entry = {"kind": str(item.get("kind") or "file")}
        if _given_name(item):
            entry["file_name"] = _given_name(item)
        for source, key in (("mime_type", "mime_type"), ("file_size", "size_bytes"),
                            ("duration_sec", "duration_sec"), ("file_unique_id", "file_unique_id")):
            value = item.get(source)
            if value not in (None, "", 0):
                entry[key] = value
        media.append(entry)
    return media


def _snapshot(*, known_as: str, sender: Dict[str, Any], times: Mapping[str, Any], text: str, entities: Any,
              media: list, other: Any, contact: Optional[Dict[str, Any]], message: Mapping[str, Any],
              is_rich: bool, mentions: Sequence[tuple]) -> Dict[str, Any]:
    # ``sender`` posted it in this chat; on a forward, ``forward_origin`` names whose words they first were.
    snapshot: Dict[str, Any] = {"v": _VERSION, "known_as": known_as, "sender": sender}
    snapshot.update({key: times[key] for key in ("sent_at", "edited_at") if times.get(key)})
    # Telegram sets has_protected_content only when true; a description recorded by this version always says.
    snapshot["protected"] = message.get("has_protected_content") is True
    snapshot["text"] = str(text or "")
    if is_rich:
        snapshot["is_rich_message"] = True
    if mentions:
        # Bind the revision to the targets and their positions, not the users' mutable profiles.
        snapshot["mention_targets"] = _digest(mentions)
    if isinstance(entities, list) and entities:
        snapshot["entities"] = entities
    if media:
        snapshot["media"] = media
    if isinstance(other, list) and other:
        snapshot["other_content"] = other
    if contact is not None:
        snapshot["contact"] = contact
    if isinstance(message.get("forward_origin"), dict):
        snapshot["forward_origin"] = message["forward_origin"]
    if message.get("is_automatic_forward") is True:
        snapshot["automatic_forward"] = True
    if message.get("media_group_id"):
        snapshot["album"] = str(message["media_group_id"])
    return snapshot


def snapshot_from_event(event: Any) -> Dict[str, Any]:
    """A received message (or Telegram's later edit of it) as this bot's update showed it."""
    actor = event.actor if isinstance(event.actor, Mapping) else {}
    chat = actor.get("sender_chat") if isinstance(actor.get("sender_chat"), Mapping) else None
    sender: Dict[str, Any] = {"id": str(actor.get("platform_actor_id") or "")}
    name = _name(actor.get("first_name"), actor.get("last_name")) or str((chat or {}).get("title") or "")
    if name:
        sender["name"] = name
    if actor.get("username"):
        sender["username"] = str(actor["username"])
    if chat is not None:
        sender["is_chat"] = True
    elif actor.get("is_bot") is True:
        sender["is_bot"] = True
    message = event.message if isinstance(event.message, Mapping) else {}
    entities = message.get("entities") if message.get("entities") else message.get("caption_entities")
    return _snapshot(known_as=RECEIVED, sender=sender, times=message, text=event.text, entities=entities,
                     media=_media(message.get("attachments")), other=message.get("non_text"),
                     contact=event.forward_contact, message=message, is_rich=message.get("is_rich_message") is True,
                     mentions=event.forward_mentions)


def is_full_message(answer: Mapping[str, Any]) -> bool:
    """Tell a provider Message from a MessageId, which attests to no content."""
    chat = answer.get("chat")
    return isinstance(chat, Mapping) and bool(chat) and type(answer.get("date")) is int


def snapshot_from_message(result: Mapping[str, Any], account_id: str, known_as: str) -> Dict[str, Any]:
    """A whole Message from the provider. An edit's sender need not be the bot that edited it."""
    chat = result.get("sender_chat") if isinstance(result.get("sender_chat"), Mapping) else None
    user = result.get("from") if isinstance(result.get("from"), Mapping) else {}
    who = chat or user
    sending = known_as != EDITED
    sender: Dict[str, Any] = {"id": str(who.get("id") or (account_id if sending else ""))}
    if sending:
        sender["self"] = True
    name = _name(who.get("first_name"), who.get("last_name")) or str(who.get("title") or "")
    if name:
        sender["name"] = name
    if who.get("username"):
        sender["username"] = str(who["username"])
    if chat is not None:
        sender["is_chat"] = True
    elif user.get("is_bot") is True or (sending and not user):
        sender["is_bot"] = True
    date = result.get("date") if type(result.get("date")) is int else None
    edited = result.get("edit_date") if type(result.get("edit_date")) is int else None
    message = dict(result)
    rich = events.extract_rich_message(message.get("rich_message")) if "rich_message" in message else None
    attachments = events._attachments(message, rich=rich)
    return _snapshot(known_as=known_as, sender=sender, times=events._time_facts(date, edited),
                     text=events.message_text(message, rich=rich), entities=events.message_entities(message, rich=rich),
                     media=_media([item.to_dict() for item in attachments]),
                     other=events._non_text(message, rich=rich, attachments=attachments),
                     contact=events._contact_facts(message), message=result, is_rich=rich is not None,
                     mentions=rich.mentions if rich is not None else ())


def snapshot_json(snapshot: Mapping[str, Any]) -> str:
    return _canonical(snapshot)


def observed_at(snapshot: Any) -> Optional[float]:
    """When Telegram last changed the message as this description shows it (its edit, else its send time)."""
    for key in ("edited_at", "sent_at"):
        value = snapshot.get(key) if isinstance(snapshot, Mapping) else None
        if value:
            try:
                return datetime.fromisoformat(str(value)).timestamp()
            except ValueError:
                return None
    return None


def supersedes(new: Any, old: Any) -> bool:
    """Whether a description may replace the one recorded: not when Telegram's own times show it older, as a delayed
    update of an earlier edit is. A delayed original cannot replace an edit at the same timestamp."""
    then, now = observed_at(old), observed_at(new)
    if old and (old.get("edited_at") or old.get("known_as") == EDITED):
        if not (new.get("edited_at") or new.get("known_as") == EDITED) and (now is None or now == then):
            return False
    return then is None or now is None or now >= then


# What custody keeps in place of a description an ignored edit made stale (senders.py): Telegram's time of that edit
# (``None`` when the update gave none) and the proof of this bot's own media send the description carried; nothing of
# the edit itself. It has no "v", so read_snapshot, in this version and earlier ones, reads no description from it.
STALE_SINCE = "stale_since"


def stale_json(since: Optional[int], *, media_send: bool = False) -> str:
    mark: Dict[str, Any] = {STALE_SINCE: since if type(since) is int else None}
    if media_send:
        mark["confirmed_media_send"] = True
    return _canonical(mark)


def read_stale(value: Any) -> Optional[Dict[str, Any]]:
    """A stored stale mark (stale_json), else ``None``. A mark whose time cannot be read counts as of unknown time."""
    if not value:
        return None
    try:
        mark = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(mark, dict) or STALE_SINCE not in mark:
        return None
    return {**mark, STALE_SINCE: mark[STALE_SINCE] if type(mark[STALE_SINCE]) is int else None}


def replaces(new: Mapping[str, Any], retained: Any) -> bool:
    """Whether a description may take the place of what custody retains for the message (its stored text): a
    description it supersedes, or a stale mark only when Telegram's own times show it later than the ignored edit. The
    same second, or a time not known, leaves the mark: which of the two came first cannot be told."""
    mark = read_stale(retained)
    if mark is None:
        return supersedes(new, read_snapshot(retained))
    since, now = mark[STALE_SINCE], observed_at(new)
    return since is not None and now is not None and now > since


def as_own(retained: Any, *, media_send: bool) -> str:
    """What custody retains for a message (a description or a stale mark), once this bot's own send of it is confirmed
    after it: shown as this bot's own, with that send's proof of an ordinary media send, as _remember_event carries
    them. Anything else is kept as it is."""
    snapshot = read_snapshot(retained)
    if snapshot is not None:
        snapshot["sender"] = {**(snapshot.get("sender") or {}), "self": True}
        if media_send:
            snapshot["confirmed_media_send"] = True
        return snapshot_json(snapshot)
    mark = read_stale(retained)
    if mark is not None:
        return stale_json(mark[STALE_SINCE], media_send=media_send or confirms_media_send(mark))
    return str(retained or "")


def caption_target_refusal(record: Mapping[str, Any]) -> Optional[tuple[str, str]]:
    """Whether this record proves the target is this bot's own unprotected captionable media."""
    if not record.get("own"):
        return "not_own_message", "A bot edits only its own messages."
    if record.get("stale"):
        return "caption_target_unknown", ("An ignored edit (from outside the allowed senders) changed this message "
                                          "after this bot recorded it, so its current media and caption are unknown "
                                          "here; an earlier send receipt cannot stand in for them.")
    snapshot = record.get("snapshot")
    if isinstance(snapshot, Mapping):
        refusal = caption_media_refusal(snapshot)
        if refusal is not None:
            return refusal
    if not (confirms_media_send(snapshot) or record.get("send_media")):
        return "caption_target_unknown", ("The record does not confirm an ordinary media send by this bot. "
                                          "For an older post, pass its original bot-send delivery ID if available.")
    return None


def confirms_media_send(snapshot: Any) -> bool:
    """A whole ordinary send answer, or the send proof carried forward from one."""
    return isinstance(snapshot, Mapping) and snapshot.get("is_rich_message") is not True and (
        snapshot.get("confirmed_media_send") is True
        or (snapshot.get("known_as") == SENT and bool(CAPTIONED.intersection(_snapshot_media_kinds(snapshot))))
    )


def _snapshot_media_kinds(snapshot: Mapping[str, Any]) -> set:
    return {item.get("kind") for item in snapshot.get("media") or [] if isinstance(item, Mapping)}


def media_identity(snapshot: Mapping[str, Any]) -> tuple:
    """Telegram's stable file identifiers, independent of renewed file handles or metadata."""
    return tuple((item.get("kind"), item.get("file_unique_id"))
                 for item in snapshot.get("media") or [] if isinstance(item, Mapping))


def caption_text(text: str) -> str:
    """The whitespace Telegram can normalize without changing a caption's words."""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def caption_visible(text: str, parse_mode: str) -> str:
    return _telegram_html_to_plain(text) if parse_mode == "HTML" else text


def caption_matches(parameters: Mapping[str, Any], caption: Any) -> bool:
    """Compare visible words, allowing Telegram's trim of a fenced block boundary, not arbitrary internal space."""
    requested = parameters["caption"]
    if not isinstance(caption, str) or not requested:
        return caption == "" and requested == ""
    actual = caption_text(caption)
    if not actual:
        return False
    if parameters.get("parse_mode") != "HTML":
        return actual == caption_text(requested)
    html = requested.replace("\r\n", "\n").replace("\r", "\n")
    return actual in (caption_text(_telegram_html_to_plain(html)), caption_text(_telegram_html_to_plain(
        re.sub(r"\n(?=</pre>)|(?<=<pre>)\n", "", html))))


def caption_media_refusal(snapshot: Mapping[str, Any]) -> Optional[tuple[str, str]]:
    """Captionable content in the current snapshot, independent of who sent it."""
    if snapshot.get("known_as") == FORWARDED or snapshot.get("forward_origin") or snapshot.get("automatic_forward"):
        return "forwarded_message", "An attributed forward's caption is never rewritten."
    if snapshot.get("protected") is not False:
        return "source_protected", "This record does not show that the content is unprotected."
    if snapshot.get("is_rich_message") is True:
        return "caption_not_supported", "An article's embedded media do not give the message a caption."
    kinds = _snapshot_media_kinds(snapshot)
    if not kinds:
        return "no_media", "This message has no retained media; edit a text message with editMessageText."
    if not CAPTIONED.intersection(kinds):
        return "caption_not_supported", "Telegram gives this kind of media no caption."
    return None


def origin_facts(origin: Any) -> Optional[Dict[str, Any]]:
    """Telegram's forward_origin as a reader sees it: its type, the name and username it shows, a signature and the
    original time. Numeric user, chat and message ids stay in custody."""
    if not isinstance(origin, Mapping):
        return None
    kind = str(origin.get("type") or "")
    fact: Dict[str, Any] = {"type": kind}
    who = {"user": origin.get("sender_user"), "chat": origin.get("sender_chat"), "channel": origin.get("chat")}.get(kind)
    if isinstance(who, Mapping):
        name = _name(who.get("first_name"), who.get("last_name")) or str(who.get("title") or "")
        if name:
            fact["name"] = name
        if who.get("username"):
            fact["username"] = str(who["username"])
        if who.get("is_bot") is True:
            fact["is_bot"] = True
    elif kind == "hidden_user" and origin.get("sender_user_name"):
        fact["name"] = str(origin["sender_user_name"])
    if origin.get("author_signature"):
        fact["signature"] = str(origin["author_signature"])
    if type(origin.get("date")) is int:
        fact.update({"sent_at": value for value in [events._time_facts(origin["date"]).get("sent_at")] if value})
    return fact


def read_snapshot(value: Any) -> Optional[Dict[str, Any]]:
    """A stored description this version can read, else ``None`` (none recorded, or another version's)."""
    if not value:
        return None
    try:
        snapshot = json.loads(value)
    except (TypeError, ValueError):
        return None
    return snapshot if isinstance(snapshot, dict) and snapshot.get("v") == _VERSION else None


def revision(account_id: str, chat_id: str, message_id: int, topic_id: str, snapshot: Mapping[str, Any]) -> str:
    """The exact description of one message at one address, under one bot."""
    return _digest({"account_id": str(account_id), "chat_id": str(chat_id), "message_id": int(message_id),
                    "topic_id": str(topic_id or ""), "snapshot": snapshot})


def _shown(message_id: int, snapshot: Mapping[str, Any], revision_id: str) -> Dict[str, Any]:
    """One message as the call shows it: what will be repeated. Numeric ids of people, chats and files stay in custody;
    names as Telegram showed them say who posted it here (``sender``) and, on a forward, whose words they first were
    (``forward_origin``)."""
    shown: Dict[str, Any] = {"message_id": int(message_id)}
    for key, value in snapshot.items():
        if key in ("v", "album", "media", "forward_origin", "confirmed_media_send", "mention_targets"):
            continue
        shown[key] = ({k: v for k, v in value.items() if k != "id"} if key == "sender" and isinstance(value, dict)
                      else value)
    if snapshot.get("forward_origin"):
        shown["forward_origin"] = origin_facts(snapshot["forward_origin"])
    if snapshot.get("media"):
        shown["media"] = [{key: value for key, value in item.items() if key != "file_unique_id"}
                          for item in snapshot["media"]]
    if snapshot.get("album"):
        shown["album_member"] = True
    shown["revision"] = revision_id
    return shown


def caption_change(mode: str, caption: Optional[str]) -> Optional[Dict[str, str]]:
    """What a copy does with captions: ``None`` (omitted) keeps them, "" removes them, any other text replaces them."""
    if mode != "copy":
        return None
    if caption is None:
        return {"action": "keep"}
    return {"action": "remove"} if caption == "" else {"action": "replace", "text": caption}


def assess(account_id: str, from_chat_id: str, from_topic_id: str, message_ids: Sequence[int],
           records: Mapping[int, Optional[Mapping[str, Any]]], *, mode: str = "forward",
           caption: Optional[str] = None) -> Dict[str, Any]:
    """The ``source`` a call must show for these exact messages, from this bot's retained records; raises
    ``ForwardRefused`` when any of them cannot be repeated as asked. Nothing is ever left out or added: a request with
    one unusable message is refused whole, and an album's other members are only named, never taken. Several messages
    are repeated together only as chosen parts of one album, never as a merger of separate posts.

    ``records[id]`` is custody's forward_sources entry: ``topic_id``, ``snapshot`` (``None`` when there is no current
    description), ``edits`` (``settled``, ``changing`` or ``unknown``) and ``album_known`` (the album's members this
    bot knows, its own id included).
    """
    unknown = [mid for mid in message_ids if not records.get(mid) or records[mid].get("snapshot") is None]
    if unknown:
        raise ForwardRefused(
            "source_unknown",
            f"This bot has no current record of message(s) {_ids(unknown)} in chat {from_chat_id}: it never received "
            "them, they arrived before forwarding was added (0.15.0), an older version replaced their record, or an "
            "ignored edit (from outside the allowed senders) made it stale. To repost such a message, have it "
            "forwarded or sent to this bot first, then repost that one.",
            message_ids=unknown)
    wanted = str(from_topic_id or "")
    elsewhere = {mid: str(records[mid]["topic_id"] or "") for mid in message_ids
                 if str(records[mid]["topic_id"] or "") != wanted}
    if elsewhere:
        mid, topic = next(iter(elsewhere.items()))
        where = f"topic {topic}" if topic else "the chat outside any forum topic"
        raise ForwardRefused(
            "source_topic_mismatch",
            f"Message {mid} is in {where} of chat {from_chat_id}; pass from_topic_id={topic or 'nothing'}. Messages "
            "repeated together come from one topic.", message_ids=sorted(elsewhere))
    albums = {str(records[mid]["snapshot"].get("album") or "") for mid in message_ids}
    if len(message_ids) > 1 and (len(albums) != 1 or "" in albums):
        raise ForwardRefused(
            "not_one_album",
            f"Messages {_ids(message_ids)} are not parts of one album: one repost repeats one post, or chosen parts of "
            "one album together. Repost separate posts in separate calls.", message_ids=list(message_ids))
    changing = [mid for mid in message_ids if records[mid].get("edits") == "changing"]
    if changing:
        raise ForwardRefused(
            "source_changing",
            f"This bot's edit of message(s) {_ids(changing)} is still being sent, so what Telegram holds is about to "
            "change; ask again once that edit has its receipt.", message_ids=changing)
    unsure = [mid for mid in message_ids if records[mid].get("edits") == "unknown"]
    if unsure:
        raise ForwardRefused(
            "source_content_unknown",
            f"An edit of message(s) {_ids(unsure)} ended without this version recording its result, so their current "
            "content is unknown here. A confirmed edit records it again; otherwise repost the original from where it was "
            "first sent.", message_ids=unsure)
    protected = [mid for mid in message_ids if records[mid]["snapshot"].get("protected") is True]
    if protected:
        raise ForwardRefused(
            "source_protected",
            f"Telegram marks message(s) {_ids(protected)} as protected: they cannot be forwarded, copied or saved, by "
            "this bot or anyone, and none of the chosen messages is repeated without them.",
            message_ids=protected)
    change = caption_change(mode, caption)
    if change is not None and change["action"] != "keep":
        captionless = [mid for mid in message_ids if records[mid]["snapshot"].get("is_rich_message") is True
                       or not CAPTIONED & _snapshot_media_kinds(records[mid]["snapshot"])]
        if change["action"] == "replace" and len(message_ids) != 1:
            raise ForwardRefused(
                "caption_per_message",
                "Telegram replaces a caption only when one message is copied (copyMessage); copyMessages can keep or "
                "remove captions. Copy one message at a time to give each a new caption, or pass caption=\"\" to "
                "remove them.")
        if (len(captionless) == len(message_ids)
                or any(records[mid]["snapshot"].get("is_rich_message") is True for mid in captionless)):
            raise ForwardRefused(
                "no_caption",
                f"Message(s) {_ids(captionless)} carry no media with a caption, so there is no caption to replace or "
                "remove; omit caption to copy them as they are.", message_ids=captionless)
    parts = []
    for mid in message_ids:
        record = records[mid]
        parts.append(_shown(mid, record["snapshot"],
                            revision(account_id, from_chat_id, mid, wanted, record["snapshot"])))
    source: Dict[str, Any] = {"messages": parts, "revision": _digest([part["revision"] for part in parts])}
    albums = {}
    for mid in message_ids:
        known = sorted(int(x) for x in records[mid].get("album_known") or ())
        if records[mid]["snapshot"].get("album") and known:
            albums[records[mid]["snapshot"]["album"]] = known
    if albums:
        # Only named: the call repeats exactly message_ids. Not part of the revision (a late member never voids it).
        source["album_members_known"] = [{"message_ids": known,
                                          "chosen": [mid for mid in message_ids if mid in known]}
                                         for known in albums.values()]
    return source


def _ids(values: Sequence[int]) -> str:
    return ", ".join(str(value) for value in values)


def same_parts(stored: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """Whether the outbox may still call: every chosen message still has the description the call was checked with."""
    def revisions(source: Mapping[str, Any]) -> List[Any]:
        return [(part.get("message_id"), part.get("revision")) for part in source.get("messages") or ()]
    return bool(stored.get("revision")) and stored.get("revision") == current.get("revision") and (
        revisions(stored) == revisions(current))


def provider_method(payload: Mapping[str, Any]) -> str:
    ids = payload.get("message_ids") or ()
    many = len(ids) > 1
    if payload.get("mode") == "copy":
        return "copyMessages" if many else "copyMessage"
    return "forwardMessages" if many else "forwardMessage"


def provider_fields(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The exact Bot API fields of the row's one call: its destination and the source's ids, and for a copy only its
    caption change. Nothing else of the source (author, words, files) is sent: Telegram already holds it."""
    ids = [int(mid) for mid in payload.get("message_ids") or ()]
    fields: Dict[str, Any] = {"chat_id": str(payload["chat_id"]), "from_chat_id": str(payload["from_chat_id"])}
    if payload.get("topic_id") not in (None, ""):
        fields["message_thread_id"] = int(payload["topic_id"])
    if len(ids) > 1:
        fields["message_ids"] = ids
    else:
        fields["message_id"] = ids[0]
    change = payload.get("caption") if payload.get("mode") == "copy" else None
    if isinstance(change, Mapping):
        if change.get("action") == "remove":
            if len(ids) > 1:
                fields["remove_caption"] = True
            else:
                fields["caption"] = ""
        elif change.get("action") == "replace":
            fields["caption"] = str(change.get("text") or "")
    return fields


def answer_end(payload: Mapping[str, Any], stored: Any) -> tuple:
    """What a stored answer decides, read as the called method answers: forwardMessage and copyMessage one Message or
    MessageId, forwardMessages and copyMessages an array of MessageId, at most one per chosen message and each message
    once. ``("delivered", messages)``; ``("partial", messages)`` (Telegram confirmed fewer than asked: it skips messages
    it cannot find or repeat, and does not say which); ``("none", [])`` (it repeated none); or ``("uncertain", None)``
    (an answer of another shape, or one that repeats a message or does not name what it created)."""
    from .delivery import names_message

    asked = len(payload.get("message_ids") or ())
    if asked == 1:
        return ("delivered", [stored]) if isinstance(stored, Mapping) and names_message(stored) else ("uncertain", None)
    if asked < 1 or not isinstance(stored, list) or not all(names_message(answer) for answer in stored):
        return "uncertain", None
    ids = [answer["message_id"] for answer in stored]
    if len(ids) > asked or len(set(ids)) != len(ids):
        return "uncertain", None
    if len(ids) == asked:
        return "delivered", list(stored)
    return ("partial", list(stored)) if stored else ("none", [])


def confirmed_messages(payload: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The messages the row's stored answer names, each once, whatever that answer decides (answer_end)."""
    from .delivery import names_message

    stored = payload.get("_sent_media")
    answers = stored if isinstance(stored, list) else [stored] if stored is not None else []
    seen, messages = set(), []
    for answer in answers:
        if names_message(answer) and answer["message_id"] not in seen:
            seen.add(answer["message_id"])
            messages.append(answer)
    return messages


def own_words(payload: Mapping[str, Any]) -> str:
    """The words of a repost that are this bot's own: a copy's new caption. Everything else is its senders'."""
    change = payload.get("caption") if payload.get("mode") == "copy" else None
    return str(change.get("text") or "") if isinstance(change, Mapping) and change.get("action") == "replace" else ""


def refused_words(payload: Mapping[str, Any]) -> str:
    refusal = payload.get(REFUSED_KEY) if isinstance(payload.get(REFUSED_KEY), Mapping) else {}
    return (f"Not sent: Telegram refused the {refusal.get('method') or provider_method(payload)} "
            f"({refusal.get('error_code')}): {refusal.get('description') or ''}")


def outcome_words(payload: Mapping[str, Any], state: str, confirmed: int) -> str:
    asked = len(payload.get("message_ids") or ())
    verb = "copied" if payload.get("mode") == "copy" else "forwarded"
    if state == "none":
        return (f"Telegram {verb} none of the {asked} messages: it skips messages it cannot find or repeat, such as "
                "deleted or protected ones. Nothing is sent again.")
    return (f"Telegram {verb} {confirmed} of the {asked} messages and skipped the rest without naming them (it skips "
            "messages it cannot find or repeat); the returned messages are not matched to the chosen ones by position. "
            "Nothing is sent again.")


def recorded_end(payload: Mapping[str, Any], *, call_open: bool) -> tuple[str, Any]:
    """Interpret a repost's stored evidence for both the worker and a terminal receipt after rollback."""
    end, messages = answer_end(payload, payload["_sent_media"]) if "_sent_media" in payload else ("", None)
    if end == "uncertain":
        return "uncertain", f"Telegram {provider_method(payload)} did not return a usable answer. Nothing is sent again."
    if call_open:
        return "uncertain", f"No answer was recorded for the open {provider_method(payload)} call. Nothing is sent again."
    if REFUSED_KEY in payload:
        return "failed", refused_words(payload)
    if end == "delivered":
        return "delivered", forward_receipt(payload, [receipt_message(message) for message in messages])
    if end:
        return "failed", outcome_words(payload, end, len(messages))
    return "", None


def receipt_message(answer: Mapping[str, Any], *, words: bool = False,
                    snapshot: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """One message a repeat created, as Telegram's answer names it: its id, and from a whole Message (forwardMessage)
    its time, album, forward_origin (origin_facts) and media, never a file id; with ``words``, also what it says
    (``repeated``: its words, entities and other content, which are its origin's). copyMessage(s) and forwardMessages
    answer only ids, so nothing more is known of what they created."""
    message: Dict[str, Any] = {"message_id": answer["message_id"]}
    if not is_full_message(answer):
        return message
    if snapshot is None:  # A separate read of a stored provider answer; the live delivery already has its snapshot.
        snapshot = snapshot_from_message(answer, "", FORWARDED)
    message["date"] = answer["date"]
    if snapshot.get("forward_origin"):
        message["forward_origin"] = origin_facts(snapshot["forward_origin"])
    if snapshot.get("album"):
        message["media_group_id"] = snapshot["album"]
    if snapshot.get("is_rich_message") is True:
        message["is_rich_message"] = True
    if snapshot.get("media"):
        message["media"] = [{key: value for key, value in item.items() if key != "file_unique_id"}
                            for item in snapshot["media"]]
    if words:
        message["repeated"] = {key: snapshot[key] for key in ("text", "entities", "other_content", "contact")
                               if key in snapshot}
    return message


def report_message(payload: Mapping[str, Any], reposted: Optional[Mapping[str, Any]], part_id: Any) -> Dict[str, Any]:
    """A repeat's ``message`` in a Host delivery report (delivery.delivery_report): what Telegram's answer says appeared,
    and nothing else. ``kind`` forward and its mode; the new message (receipt_message): a single forward's whole Message
    with what it says and whose words they are, a bare MessageId (a copy, several messages) only its id; a copy's
    caption action; and for several chosen messages how many were chosen and how many Telegram confirmed, which are
    not matched to each other. The chosen messages' own words, senders and addresses stay in custody."""
    mode = str(payload.get("mode") or "forward")
    message: Dict[str, Any] = {"kind": FORWARD_KIND, "mode": mode}
    if reposted is not None:
        message.update(reposted)
    change = payload.get("caption")
    if mode == "copy" and isinstance(change, Mapping) and change.get("action"):
        message["caption"] = {"action": str(change["action"])}
    asked = len(payload.get("message_ids") or ())
    if asked > 1 and str(part_id).isdecimal():
        message.update(chosen_parts=asked, confirmed_parts=len(confirmed_messages(payload)))
    return message


def forward_receipt(payload: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The local provider receipt of a repeat: projected messages without their repeated words."""
    source = payload.get(SOURCE_KEY) if isinstance(payload.get(SOURCE_KEY), Mapping) else {}
    receipt: Dict[str, Any] = {
        "kind": FORWARD_KIND,
        "mode": str(payload.get("mode") or "forward"),
        "chat_id": str(payload.get("chat_id") or ""),
        **({"topic_id": str(payload["topic_id"])} if payload.get("topic_id") not in (None, "") else {}),
        "messages": [{key: value for key, value in message.items() if key != "repeated"} for message in messages],
        "repeated_from": {
            "chat_id": str(payload.get("from_chat_id") or ""),
            **({"topic_id": str(payload["from_topic_id"])} if payload.get("from_topic_id") not in (None, "") else {}),
            "message_ids": list(payload.get("message_ids") or ()),
            "revision": str(source.get("revision") or ""),
        },
    }
    if isinstance(payload.get("caption"), Mapping):
        receipt["caption"] = dict(payload["caption"])
    return receipt
