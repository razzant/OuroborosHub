"""Exact Telegram messages reposted by the bot that knows them (forwardMessage(s), or copyMessage(s) when asked).

A forward repeats messages Telegram already holds: their words and media stay their senders', and Telegram shows where
they came from. A copy (mode ``copy``, only when asked for) repeats them without that header; a single media message's
caption can then be kept, replaced or removed. Neither downloads or uploads a file, and neither is ever used in place of
the other.

From 0.15.0 the skill keeps, for each message this bot received or itself put into a chat, a description of it as
Telegram last showed it to this bot (a "snapshot"): author, time, words, entities, media, protection and origin.
``revision`` names that description and the message's exact address. telegram_forward shows the descriptions of the
chosen messages in the call's arguments (``source``) before anything is queued, binds the queued row to them, and the
outbox calls Telegram only while every retained description still has its revision. Telegram cannot be asked for one
particular revision: an edit this bot was never shown cannot be noticed, and what is repeated is what Telegram holds.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .events import _attachments, _non_text, _time_facts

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
    """The file's name as its sender gave it. For a file without one the parser makes up "document" or a name built
    from the kind and the file's handle; that is no part of what Telegram repeats."""
    name, kind = str(item.get("file_name") or ""), str(item.get("kind") or "")
    if kind == "document" and name == "document":
        return ""
    handles = [str(item.get(key) or "") for key in ("file_unique_id", "file_id")]
    return "" if any(handle and name.startswith(f"{kind}-{handle}") for handle in handles) else name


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


def _snapshot(*, known_as: str, author: Dict[str, Any], times: Mapping[str, Any], text: str, entities: Any,
              media: list, other: Any, message: Mapping[str, Any]) -> Dict[str, Any]:
    snapshot: Dict[str, Any] = {"v": _VERSION, "known_as": known_as, "author": author}
    snapshot.update({key: times[key] for key in ("sent_at", "edited_at") if times.get(key)})
    # Telegram sets has_protected_content only when true; a description recorded by this version always says.
    snapshot["protected"] = message.get("has_protected_content") is True
    snapshot["text"] = str(text or "")
    if isinstance(entities, list) and entities:
        snapshot["entities"] = entities
    if media:
        snapshot["media"] = media
    if isinstance(other, list) and other:
        snapshot["other_content"] = other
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
    author: Dict[str, Any] = {"id": str(actor.get("platform_actor_id") or "")}
    name = _name(actor.get("first_name"), actor.get("last_name")) or str((chat or {}).get("title") or "")
    if name:
        author["name"] = name
    if actor.get("username"):
        author["username"] = str(actor["username"])
    if chat is not None:
        author["is_chat"] = True
    elif actor.get("is_bot") is True:
        author["is_bot"] = True
    message = event.message if isinstance(event.message, Mapping) else {}
    entities = message.get("entities") if message.get("entities") else message.get("caption_entities")
    return _snapshot(known_as=RECEIVED, author=author, times=message, text=event.text, entities=entities,
                     media=_media(message.get("attachments")), other=message.get("non_text"), message=message)


def snapshot_from_message(result: Mapping[str, Any], account_id: str, known_as: str) -> Dict[str, Any]:
    """A message this bot put into a chat, from Telegram's own answer to that call (a whole Message)."""
    chat = result.get("sender_chat") if isinstance(result.get("sender_chat"), Mapping) else None
    user = result.get("from") if isinstance(result.get("from"), Mapping) else {}
    sender = chat or user
    author: Dict[str, Any] = {"id": str(sender.get("id") or account_id), "self": True}
    name = _name(sender.get("first_name"), sender.get("last_name")) or str(sender.get("title") or "")
    if name:
        author["name"] = name
    if sender.get("username"):
        author["username"] = str(sender["username"])
    if chat is not None:
        author["is_chat"] = True
    else:
        author["is_bot"] = True
    date = result.get("date") if type(result.get("date")) is int else None
    edited = result.get("edit_date") if type(result.get("edit_date")) is int else None
    entities = result.get("entities") if result.get("entities") else result.get("caption_entities")
    return _snapshot(known_as=known_as, author=author, times=_time_facts(date, edited),
                     text=str(result.get("text") or result.get("caption") or ""), entities=entities,
                     media=_media([item.to_dict() for item in _attachments(dict(result))]),
                     other=_non_text(dict(result)), message=result)


def snapshot_json(snapshot: Mapping[str, Any]) -> str:
    return _canonical(snapshot)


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
    """One message as the call shows it: what will be repeated. The author's numeric id and the files' ids stay in
    custody; the name, as Telegram showed it, says whose words they are."""
    shown: Dict[str, Any] = {"message_id": int(message_id)}
    for key, value in snapshot.items():
        if key in ("v", "album", "media"):
            continue
        shown[key] = ({k: v for k, v in value.items() if k != "id"} if key == "author" and isinstance(value, dict)
                      else value)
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
    one unusable message is refused whole, and an album's other members are only named, never taken.

    ``records[id]`` is custody's forward_sources entry: ``topic_id``, ``snapshot`` (``None`` when there is no current
    description), ``edits`` (``settled``, ``changing`` or ``unknown``) and ``album_known`` (the album's members this
    bot knows, its own id included).
    """
    unknown = [mid for mid in message_ids if not records.get(mid) or records[mid].get("snapshot") is None]
    if unknown:
        raise ForwardRefused(
            "source_unknown",
            f"This bot has no current record of message(s) {_ids(unknown)} in chat {from_chat_id}: it never received "
            "them, they arrived before forwarding was added (0.15.0), or an older version replaced their record. To "
            "repost such a message, have it forwarded or sent to this bot first, then repost that one.",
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
        media = {mid: [item.get("kind") for item in records[mid]["snapshot"].get("media") or []]
                 for mid in message_ids}
        captionless = [mid for mid in message_ids if not CAPTIONED & set(media[mid])]
        if change["action"] == "replace" and len(message_ids) != 1:
            raise ForwardRefused(
                "caption_per_message",
                "Telegram replaces a caption only when one message is copied (copyMessage); copyMessages can keep or "
                "remove captions. Copy one message at a time to give each a new caption, or pass caption=\"\" to "
                "remove them.")
        if len(captionless) == len(message_ids):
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
    """What a stored answer decides: ``("delivered", messages)``, ``("partial", messages)`` (Telegram confirmed fewer
    messages than asked: it skips those it cannot find or repeat, and does not say which), ``("none", [])`` (it
    repeated none), or ``("uncertain", None)`` (the answer does not name what it created)."""
    from .delivery import names_message

    asked = len(payload.get("message_ids") or ())
    answers = stored if isinstance(stored, list) else [stored]
    if not all(names_message(answer) for answer in answers) or len(answers) > asked:
        return "uncertain", None
    if not isinstance(stored, list):
        return "delivered", answers
    if len(answers) == asked:
        return "delivered", answers
    return ("partial", answers) if answers else ("none", [])


def outcome_words(payload: Mapping[str, Any], state: str, confirmed: int) -> str:
    asked = len(payload.get("message_ids") or ())
    verb = "copied" if payload.get("mode") == "copy" else "forwarded"
    if state == "none":
        return (f"Telegram {verb} none of the {asked} messages: it skips messages it cannot find or repeat, such as "
                "deleted or protected ones. Nothing is sent again.")
    return (f"Telegram {verb} {confirmed} of the {asked} messages and skipped the rest without naming them (it skips "
            "messages it cannot find or repeat); the returned messages are not matched to the chosen ones by position. "
            "Nothing is sent again.")


def forwarded_parts(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """What the repeat put before its audience, for Host history: each chosen message's words and media, attributed to
    its sender by name (Telegram's own forward_origin names it on a forward), never this bot's own speech. No address,
    numeric id or revision."""
    source = payload.get(SOURCE_KEY) if isinstance(payload.get(SOURCE_KEY), Mapping) else {}
    parts = []
    for part in source.get("messages") or ():
        fact = {key: part[key] for key in ("author", "text", "entities", "media", "other_content", "sent_at",
                                           "edited_at", "forward_origin", "album_member") if key in part}
        parts.append(fact)
    return parts


def receipt_message(answer: Mapping[str, Any]) -> Dict[str, Any]:
    """One message a repeat created, as its receipt and report show it: its id, and from a whole Message
    (forwardMessage) its time, album, Telegram's forward_origin and its media as described on the source side, never a
    file id. copyMessage(s) and forwardMessages answer only ids."""
    message: Dict[str, Any] = {"message_id": answer["message_id"]}
    if type(answer.get("date")) is int:
        message["date"] = answer["date"]
    if isinstance(answer.get("forward_origin"), Mapping):
        message["forward_origin"] = dict(answer["forward_origin"])
    if answer.get("media_group_id"):
        message["media_group_id"] = str(answer["media_group_id"])
    if isinstance(answer.get("chat"), Mapping):
        media = _media([item.to_dict() for item in _attachments(dict(answer))])
        if media:
            message["media"] = [{key: value for key, value in item.items() if key != "file_unique_id"}
                                for item in media]
    return message


def report_message(payload: Mapping[str, Any], receipt: Mapping[str, Any], part_id: Any) -> Dict[str, Any]:
    """A repeat's ``message`` in a Host delivery report (delivery.delivery_report): ``kind`` forward and its mode, the
    new message's own facts, and, on its first part only, what the chosen messages say, each attributed to its sender
    (``chosen``). The source's address and ids stay in custody. A status report carries none of it."""
    message: Dict[str, Any] = {"kind": FORWARD_KIND, "mode": str(payload.get("mode") or "forward")}
    if isinstance(receipt, Mapping) and type(receipt.get("message_id")) is int:
        message.update(receipt_message(receipt))
    if str(part_id) == "0":
        message["chosen"] = forwarded_parts(payload)
    elif str(part_id).isdecimal():
        message["chosen_with_part"] = "0"
    return message


def forward_receipt(payload: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The local provider receipt of a repeat Telegram confirmed: the new messages and what they repeat."""
    source = payload.get(SOURCE_KEY) if isinstance(payload.get(SOURCE_KEY), Mapping) else {}
    receipt: Dict[str, Any] = {
        "kind": FORWARD_KIND,
        "mode": str(payload.get("mode") or "forward"),
        "chat_id": str(payload.get("chat_id") or ""),
        **({"topic_id": str(payload["topic_id"])} if payload.get("topic_id") not in (None, "") else {}),
        "messages": [receipt_message(message) for message in messages],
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
