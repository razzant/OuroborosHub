"""The owner's optional list of Telegram people who may wake Ouroboros through this connector.

It is saved in the connector's settings.json, which the separate bot and the owner's own bot in groups share:
``sender_filter_mode`` "all" with an empty ``allowed_sender_ids``, or "allowlist" with numeric Telegram user IDs.
Both keys absent is the default: everyone, as before. Any other shape, and a settings file that cannot be read, is
never guessed: intake, handoff and answers to this connector's events wait visibly until the setting is saved again,
or the file that cannot be read is restored (PolicyUnreadable, SettingsUnreadable).

The sender is the one Telegram itself names for an update: the user of a message or its edit, or the user of a
reaction. A chat speaking as itself (an anonymous admin, a channel, a linked channel's automatic forward), a bot, a
channel post, a reaction in a channel or an anonymous reaction count names no person and is outside every list. A listed person's own reply,
quote or forward is theirs, with whatever it quotes. The person is proven from the update as Telegram sent it and kept
beside the stored event, never in it (custody's inbox ``sender_proof``), whatever the setting was then: the event's own
actor facts are normalized by the parser and prove nothing alone. A reaction's sender is the person reacting; the
message reacted to has its own author, judged on its own wherever an answer quotes or targets it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional

MODE_KEY = "sender_filter_mode"
IDS_KEY = "allowed_sender_ids"
MODES = ("all", "allowlist")
# A Telegram user ID as the owner writes it: ASCII digits, no sign, no leading zero.
_USER_ID = re.compile(r"[1-9][0-9]{0,19}")
# The ID of an event either bot of this skill received (events.py); other connectors' Telegram IDs are longer.
SKILL_EVENT_ID = re.compile(r"telegram:(?:[0-9]+|unknown):[0-9]+")
# The person the update as Telegram sent it proved ("" none). This version keeps it beside the stored event (custody's
# inbox ``sender_proof``), so an earlier version reading the same row after a rollback finds its event unchanged. Under
# this key it lives only in memory, on a copy that is never stored or sent; a record that already holds it is read too.
PROOF = "_sender"
# On a tool's row: the Telegram event of this turn that it answers (this chat, or its sender's direct chat).
ANSWERS = "_answers_event"
# On an automatic answer: the event of the message it replies to, when that is not the event it answers.
ANCHOR = "_anchor_event"
# An inbox row from a sender outside the list: it never reaches Ouroboros and is not counted as a failure.
SENDER_FILTERED = "sender_not_allowed"
NOT_ALLOWED = ("Not sent: it answers a Telegram message from someone outside the allowed senders, or one whose sender "
               "cannot be proven.")
# A held answer says how its hold ends: Settings can save a damaged list again, but it cannot save over a file it
# cannot read (the other settings in it would be lost), so that file is restored first.
UNREADABLE = ("Held: the allowed Telegram senders saved in settings.json are not valid; save them again in the "
              "connector's Settings.")
UNREADABLE_FILE = ("Held: the Telegram connector's settings.json cannot be read; restore a valid copy of it, for "
                   "example from a backup. Settings cannot save over it until then.")


class PolicyUnreadable(RuntimeError):
    """settings.json, or the sender list in it, cannot be read as saved; nothing is admitted or answered on a guess."""


class SettingsUnreadable(PolicyUnreadable):
    """settings.json itself cannot be read or holds no settings object: only restoring it ends this."""


class SenderNotAllowed(RuntimeError):
    """The list does not name the event's sender, or the event's record proves no person: it is not handed over."""


def unreadable_hold(exc: PolicyUnreadable) -> str:
    """The hold of an answer while the list cannot be read, with the step that ends it."""
    return UNREADABLE_FILE if isinstance(exc, SettingsUnreadable) else UNREADABLE


def read_settings(state_dir: Any) -> Dict[str, Any]:
    """The saved settings, strictly: ``{}`` before the first save; a file that cannot be read raises."""
    path = Path(state_dir) / "settings.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise SettingsUnreadable(f"Telegram settings.json cannot be read ({type(exc).__name__}); nothing is "
                                 "received or answered until a valid copy of it is restored") from None
    if not isinstance(value, dict):
        raise SettingsUnreadable("Telegram settings.json holds no settings object; nothing is received or answered "
                                 "until a valid copy of it is restored")
    return value


def parse_ids(value: Any) -> List[str]:
    """The IDs as the form sends them (text, one per line) or as a list of strings, in order, each once. An error
    names the line, never its text."""
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("Allowed senders must be numeric Telegram user IDs, one per line")
    ids: List[str] = []
    seen = set()
    for line, item in enumerate(value, start=1):
        text = item.strip()
        if not text:
            continue
        if _USER_ID.fullmatch(text) is None:
            raise ValueError(f"Line {line} is not a numeric Telegram user ID")
        if text not in seen:
            seen.add(text)
            ids.append(text)
    return ids


def normalize_policy(mode: Any, ids: Any) -> Dict[str, Any]:
    """The complete setting to save; a partial or contradictory one raises ValueError."""
    if mode not in MODES:
        raise ValueError("Choose everyone or only the listed people")
    listed = parse_ids(ids)
    if mode == "all" and listed:
        raise ValueError("Everyone is chosen while IDs are listed: clear the list, or choose only the listed people")
    if mode == "allowlist" and not listed:
        raise ValueError("List at least one Telegram user ID, or choose everyone")
    return {MODE_KEY: mode, IDS_KEY: listed}


def policy_of(settings: Dict[str, Any]) -> Optional[FrozenSet[str]]:
    """The listed IDs, or ``None`` when everyone may wake Ouroboros. A saved setting that is partial, contradictory
    or not exactly as the form saves it raises PolicyUnreadable: it is never read as another list."""
    if MODE_KEY not in settings and IDS_KEY not in settings:
        return None
    ids = settings.get(IDS_KEY)
    try:
        saved = normalize_policy(settings.get(MODE_KEY), ids)
    except ValueError:
        # What the file holds is not repeated here: it reaches statuses and logs.
        raise PolicyUnreadable("The allowed Telegram senders in settings.json are not valid; nothing is received or "
                               "answered until they are saved again in the connector's Settings") from None
    if saved[IDS_KEY] != ids:
        raise PolicyUnreadable("The allowed Telegram senders in settings.json are not in the saved form; nothing is "
                               "received or answered until they are saved again in the connector's Settings")
    return frozenset(saved[IDS_KEY]) if saved[MODE_KEY] == "allowlist" else None


def read_policy(state_dir: Any) -> Optional[FrozenSet[str]]:
    return policy_of(read_settings(state_dir))


# What the status says of the saved choice (policy_state); only the last two wait for the owner.
POLICY_STATES = ("all", "allowlist", "invalid_list", "unreadable_file")


def policy_state(state_dir: Any) -> str:
    """The saved choice as the status reports it, read now, so it shows while nothing arrives: ``all``, ``allowlist``,
    ``invalid_list`` (the file reads, the list in it is not valid: saving it again ends this) or ``unreadable_file``
    (settings.json itself cannot be read: only restoring it does)."""
    try:
        allowed = read_policy(state_dir)
    except SettingsUnreadable:
        return "unreadable_file"
    except PolicyUnreadable:
        return "invalid_list"
    return "all" if allowed is None else "allowlist"


def _person(user: Any) -> str:
    if not isinstance(user, dict) or user.get("is_bot") is not False:
        return ""
    user_id = user.get("id")
    return str(user_id) if type(user_id) is int and user_id > 0 else ""


def raw_sender(update: Dict[str, Any]) -> str:
    """The person Telegram names as the cause of this update, else ``""``."""
    message = update.get("message")
    if not isinstance(message, dict):
        message = update.get("edited_message")
    if isinstance(message, dict):
        chat = message.get("chat")
        if (message.get("sender_chat") is not None or message.get("is_automatic_forward")
                or not isinstance(chat, dict) or chat.get("type") == "channel"):
            return ""
        return _person(message.get("from"))
    reaction = update.get("message_reaction")
    if isinstance(reaction, dict) and reaction.get("actor_chat") is None:
        # As for a message: a reaction in a channel (or with no chat named) is the channel's, never a listed person's.
        chat = reaction.get("chat")
        if not isinstance(chat, dict) or chat.get("type") == "channel":
            return ""
        return _person(reaction.get("user"))
    return ""


def edited_message(update: Dict[str, Any]) -> Optional[tuple]:
    """``(chat_id, message_id, edit_date)`` of the message an edit update changes, else ``None``. ``edit_date`` is
    Telegram's own time of that edit (``None`` when it gives none); nothing else of the update is read."""
    for key in ("edited_message", "edited_channel_post"):
        message = update.get(key)
        if isinstance(message, dict):
            chat_id = (message.get("chat") or {}).get("id") if isinstance(message.get("chat"), dict) else None
            message_id = message.get("message_id")
            if type(chat_id) is int and type(message_id) is int:
                edit_date = message.get("edit_date")
                return str(chat_id), message_id, edit_date if type(edit_date) is int and edit_date > 0 else None
    return None


def event_sender(event: Dict[str, Any], proof: Optional[str] = None) -> str:
    """The person a stored event came from, else ``""``. Anything in the record that names a bot, a chat or no one
    rules it out. Then an event stored by this version needs the person ``raw_sender`` proved for it: ``proof``, kept
    beside the event (custody's inbox ``sender_proof``; PROOF on an in-memory copy). One stored before has none: a
    Places record proves its user by its own is_bot false (with its facts, no sender_chat); one without Places only in a
    direct chat, which is its one person's. An old group record without Places proves no one."""
    actor, message, conversation = event.get("actor"), event.get("message"), event.get("conversation")
    if not (isinstance(actor, dict) and isinstance(message, dict) and isinstance(conversation, dict)):
        return ""
    actor_id = str(actor.get("platform_actor_id") or "")
    facts = event.get("facts")
    direct = conversation.get("chat_type") == "private" and str(event.get("conversation_id") or "") == actor_id
    # 0.3.0 recorded only ordinary non-bot messages, without event_kind. A matching private chat still identifies
    # the user. Never infer a sender for an untyped group event or for a reaction from its target.
    legacy_dm = (direct and "event_kind" not in message and "reaction" not in message and "facts" not in event
                 and proof is None and PROOF not in event and conversation.get("chat_id") == actor_id
                 and type(message.get("message_id")) is int)
    if (_USER_ID.fullmatch(actor_id) is None or "sender_chat" in actor or actor.get("kind", "user") != "user"
            or actor.get("is_bot", False) is not False or actor.get("authenticated", True) is not True
            or (isinstance(facts, list) and "from_bot" in facts)
            or (not legacy_dm and message.get("event_kind") not in ("message", "edited_message", "message_reaction"))
            or message.get("is_automatic_forward") or conversation.get("chat_type") == "channel"):
        return ""
    if proof is None and PROOF in event:
        proof = event[PROOF]
    if proof is not None:
        return actor_id if proof == actor_id else ""
    places = isinstance(facts, list) and actor.get("is_bot") is False
    return actor_id if places or direct else ""


def host_event(event: Dict[str, Any], allowed: Optional[FrozenSet[str]], *,
               author_is_person: bool = True) -> Dict[str, Any]:
    """The event as Ouroboros receives it: without this connector's private keys and, under a list, without the
    retained author and words of a reacted-to message unless they are this bot's own or a listed person's (its topic
    stays). A record kept before the list, or one naming no author, is read the same way. ``author_is_person`` false:
    this bot recorded that message as a bot's or a chat's, so its author is no listed person whatever ID the list
    names (custody.message_author)."""
    event = {key: value for key, value in event.items() if not key.startswith("_")}
    message = event.get("message")
    reaction = message.get("reaction") if isinstance(message, dict) else None
    if allowed is None or not isinstance(reaction, dict):
        return event
    target = reaction.get("target") if isinstance(reaction.get("target"), dict) else {}
    author = target.get("author") if isinstance(target.get("author"), dict) else {}
    if author.get("is_self") is True or (author_is_person and str(author.get("platform_actor_id") or "") in allowed):
        return event
    if not ({"author", "excerpt"} & set(target) or "target_lookup" in message):
        return event
    message = {key: value for key, value in message.items() if key != "target_lookup"}
    if target:
        message["reaction"] = {**reaction, "target": {key: value for key, value in target.items()
                                                      if key not in ("author", "excerpt")}}
    return {**event, "message": message}


def normalized_chat(chat_id: Any) -> str:
    """A numeric chat ID as Telegram writes it (the tools accept leading zeroes: ``-0100500`` is chat ``-100500``);
    ``""`` for zero. Anything that is not a number is returned as given, stripped."""
    chat = str(chat_id or "").strip()
    if re.fullmatch(r"-?[0-9]+", chat) is None:
        return chat
    sign, digits = ("-", chat[1:]) if chat.startswith("-") else ("", chat)
    digits = digits.lstrip("0")
    return sign + digits if digits else ""


def linked_event(chat_id: Any, event: Dict[str, Any]) -> bool:
    """Whether a tool's row to ``chat_id`` answers this Telegram event: it goes to the event's chat (any topic) or to
    its sender's direct chat. Other destinations are independent of it."""
    # Compare the numeric address, not its spelling.
    chat = normalized_chat(chat_id)
    actor = event.get("actor") if isinstance(event.get("actor"), dict) else {}
    return bool(chat) and chat in {str(event.get("conversation_id") or ""), str(actor.get("platform_actor_id") or "")}
