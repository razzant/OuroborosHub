"""Ouroboros stops hearing the person it is talking with, and hears them again: its three tools, the line its human gets
in Main and the list in the connector's Settings. The decisions themselves are kept by unheard.py.

Whom ``telegram_stop_hearing`` acts on is never chosen by the call. It is the person whose message woke the turn, read
from this connector's own record of that message: a name, a number, a forward or a request in anybody's text changes
nothing. ``account_id`` and ``chat_id`` are there because Ouroboros attributes a call to a place by its arguments only,
and the call is refused when they name anything but the turn's own chat.
"""

from __future__ import annotations

import datetime
import pathlib
import shutil
import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .custody import CustodyStore
from .senders import SKILL_EVENT_ID, event_sender
from .tools import SendRefused, _turn_event, own_turn
from .unheard import line_state

REASON_LIMIT = 160
# The Host takes one line of at most 400 characters (POST /project-notice).
LINE_LIMIT = 400
# How long the answer of telegram_stop_hearing waits to say whether Main has the line.
LINE_WAIT_SECONDS = 5.0
_BACK_SHOWN = 10
_ADDRESS = {
    "account_id": {"type": "string", "description": "The bot's exact numeric account ID, as in the event's facts."},
    "chat_id": {"type": "string", "description": "The private chat's exact numeric ID, as in the event's facts."},
}
STOP_HEARING_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "account_id": _ADDRESS["account_id"],
        "chat_id": {"type": "string", "description": "This turn's own chat ID. It chooses nobody: any other is refused."},
        "reason": {"type": "string", "description": "Why, in your own words and your human's language: one line of at "
                                                    f"most {REASON_LIMIT} characters. Your human reads it."},
        "hours": {"type": "number", "description": "For how many hours, a minute at least. Leave it out for no end."},
    },
    "required": ["account_id", "chat_id", "reason"],
}
HEAR_AGAIN_SCHEMA = {
    "type": "object", "additionalProperties": False, "properties": dict(_ADDRESS), "required": ["account_id", "chat_id"],
}
NOT_HEARD_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {}}
_UNREAD = "Its record could not be read now. Nothing changed, and the conversation goes on."


def _with_my_human(ctx: Any) -> bool:
    """Whether this is no conversation of somebody else: Main, a project, Ouroboros's own work, or a turn that its
    human's own message woke. What grew out of a conversation with anybody else, or of another agent's letter, is not."""
    if focus := own_turn(ctx):
        return (focus.get("actor") or {}).get("owner_confirmed") is True
    metadata, contract = getattr(ctx, "task_metadata", None) or {}, getattr(ctx, "task_contract", None) or {}
    return not ({"presence", "presence_binding_authority", "focus", "peer_letter"} & set(metadata)
                or "capability_ceiling" in contract)


def _person_of_this_turn(root: pathlib.Path, ctx: Any) -> Tuple[CustodyStore, Dict[str, Any]]:
    """This connector's record of the message that woke this turn, once it proves whose private chat it is: the store
    of the separate bot and the event as stored. Everything else is refused, and nothing is guessed."""
    event, focus = _turn_event(ctx), own_turn(ctx)
    source_id = str(event.get("source_event_id") or "")
    if not focus or SKILL_EVENT_ID.fullmatch(source_id) is None:
        raise SendRefused("not_this_turn", "Only the turn that a person's message in a private chat with the separate "
                          "bot woke can do this, for that person. Nothing changed.")
    path = root / "custody.sqlite3"
    store = CustodyStore.shared(path) if path.is_file() else None
    record = store.inbox_record(source_id) if store is not None else None
    if record is None:
        raise SendRefused("not_this_turn", "The separate bot has no record of the message that woke this turn: your "
                          "human's own bot received it, or another connector. Nothing changed.")
    kept, _, proof = record
    chat, conversation = str(kept.get("conversation_id") or ""), kept.get("conversation") or {}
    actor = focus.get("actor") or {}
    if conversation.get("chat_type") != "private" or event_sender(kept, proof) != chat:
        raise SendRefused("not_a_person", "This works for one person in their private chat with the bot, not in a group "
                          "or channel, nor where Telegram names no person as the author. Nothing changed.")
    if (str(event.get("conversation_id") or "") != chat or event.get("account_id") != kept.get("account_id")
            or not kept.get("conversation_key") == event.get("conversation_key") == focus.get("conversation_key")
            or str(actor.get("platform_actor_id") or "") != chat):
        raise SendRefused("address_unclear", "The records of this turn do not agree on whose chat this is. Nothing "
                          "changed, and the conversation goes on.")
    # Unknown is not "a stranger". ``speaker_owner_account`` (absent on an older Host, null when it could not be read):
    # this account is the owner's anywhere on Telegram, though their words with this bot may not count as the owner's.
    if (actor.get("owner_confirmed") is not False or actor.get("owner_address_unverified")
            or ctx.task_metadata.get("speaker_owner_account", False) is not False):
        raise SendRefused("my_human", "This is an account of your human, or that could not be ruled out. They are never "
                          "cut off. Nothing changed.")
    return store, kept


def _one_line(value: Any) -> str:
    return " ".join("".join(char if char.isprintable() else " " for char in str(value or "")).split())


def _utc(at: Optional[float]) -> str:
    return "" if at is None else datetime.datetime.fromtimestamp(at, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _known_as(name: str, username: str, chat_id: str) -> str:
    # The name is the person's own text; the number is Telegram's.
    return f"{'“' + name + '”' if name else 'Somebody'} ({'@' + username + ', ' if username else ''}ID {chat_id})"


def main_line(name: str, username: str, chat_id: str, reason: str, until: Optional[float]) -> str:
    """The one line in Main. The person's name is their own text, so it is what gives way when the line is too long."""
    def line(shown: str) -> str:
        term = f", until {_utc(until)}" if until is not None else ""
        return (f"Stopped hearing {_known_as(shown, username, chat_id)} in the bot's private chat{term}. Reason: {reason} "
                "· To hear them again, say so here or use the Telegram connector's Settings.")
    room = LINE_LIMIT - len(line(name))
    return line(name if room >= 0 else name[:max(1, len(name) + room - 1)] + "…")


def _facts(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "account_id": row["account_id"], "chat_id": row["chat_id"],
        "person": _known_as(row["name"], row["username"], row["chat_id"]), "reason": row["reason"],
        "since": _utc(row["since"]), "until": _utc(row["until"]) or "heard again",
        "not_received": row["dropped"], **({"last_at": _utc(row["dropped_at"])} if row["dropped"] else {}),
    }


def make_stop_hearing_tool(api: Any, *, staged: Callable[[str], pathlib.Path]):
    def telegram_stop_hearing(ctx: Any = None, *, account_id: str, chat_id: str, reason: str,
                              hours: Optional[float] = None) -> Dict[str, Any]:
        try:
            store, kept = _person_of_this_turn(pathlib.Path(api.get_state_dir()), ctx)
        except SendRefused as refusal:
            return refusal.answer()
        except (OSError, sqlite3.Error, ValueError):
            return SendRefused("record_unread", _UNREAD).answer()
        account, chat = str(kept["account_id"]), str(kept["conversation_id"])
        if (str(account_id or "").strip(), str(chat_id or "").strip()) != (account, chat):
            return SendRefused("other_address", f"account_id and chat_id must be this turn's own ({account}, {chat}). "
                               "They tell Ouroboros where the call lands and choose nobody. Nothing changed.").answer()
        why = _one_line(reason)
        if not 0 < len(why) <= REASON_LIMIT:
            return SendRefused("reason", f"Give the reason in one line of at most {REASON_LIMIT} characters; this one has "
                               f"{len(why)}. Nothing changed.").answer()
        if hours is not None and (isinstance(hours, bool) or not isinstance(hours, (int, float))
                                  or not 1 / 60 <= hours <= 24 * 3660):
            return SendRefused("hours", "hours is a number, from one minute (1/60) to ten years; leave it out for no end. "
                               "Nothing changed.").answer()
        actor = kept.get("actor") or {}
        name = _one_line(f"{actor.get('first_name') or ''} {actor.get('last_name') or ''}")
        username = _one_line(actor.get("username"))
        asked = time.time()
        until = asked + hours * 3600 if hours is not None else None
        try:
            decision = store.stop_hearing(
                account_id=account, chat_id=chat, source_event_id=str(kept["source_event_id"]), name=name,
                username=username, reason=why, line=main_line(name, username, chat, why, until), until=until)
        except (OSError, sqlite3.Error):
            try:
                held = store.not_heard(account, chat)
            except (OSError, sqlite3.Error):
                return {"ok": False, "state": "unconfirmed", "error": "It could not be confirmed whether you still hear "
                        "this person. Call again: the answer is then applied or already."}
            if not held:
                return {"ok": False, "state": "not_applied", "error": "It could not be saved. You still hear this person; "
                        "you may try again."}
            # Saved by this very call although it failed, or before it. What it closed is not known then.
            decision = {**held[0], "already": held[0]["since"] < asked, "closed": None}
        for closed in decision["closed"] or ():
            shutil.rmtree(staged(closed), ignore_errors=True)  # files fetched for messages nobody will read
        if decision["already"]:
            return {"ok": True, "state": "already", **_facts(decision), "line_in_main": line_state(decision),
                    "note": "You do not hear this person already; nothing changed. To change the term or the reason, hear "
                            "them again first."}
        until_wait = time.monotonic() + LINE_WAIT_SECONDS
        while (decision["line_at"] is None and not decision["line_error"] and decision["ended_at"] is None
               and time.monotonic() < until_wait):
            time.sleep(0.2)
            try:
                decision = {**decision, **store.decision(decision["decision_id"])}
            except (OSError, sqlite3.Error):
                break
        if decision["ended_at"] is not None:
            return {"ok": True, "state": "applied", **_facts(decision),
                    "note": "It was applied, and since then this person has been brought back: you hear them again."}
        return {
            "ok": True, "state": "applied", **_facts(decision),
            **({} if decision["closed"] is None else {"waiting_messages_closed": len(decision["closed"])}),
            "line_in_main": line_state(decision),
            **({"your_human": f"They had brought this person back on {_utc(decision['owner_returned'])}, after you had "
                              "stopped hearing them."} if decision.get("owner_returned") else {}),
            "note": "What this person writes in this chat from now on is dropped unread and is gone. A message that was "
                    "already on its way to this turn can still appear in it. No message, reaction, edit or typing goes to "
                    "them any more, what you had not sent yet included. They are told nothing.",
        }

    return telegram_stop_hearing


_ELSEWHERE = ("This is done in Main, in a project, in your own work or in a conversation with your human, not in somebody "
              "else's conversation or in work that grew out of one. Nothing changed.")


def _store(api: Any) -> Optional[CustodyStore]:
    path = pathlib.Path(api.get_state_dir()) / "custody.sqlite3"
    return CustodyStore.shared(path) if path.is_file() else None


def make_hear_again_tool(api: Any):
    def telegram_hear_again(ctx: Any = None, *, account_id: str, chat_id: str) -> Dict[str, Any]:
        if not _with_my_human(ctx):
            return SendRefused("not_here", _ELSEWHERE).answer()
        account, chat = str(account_id or "").strip(), str(chat_id or "").strip()
        try:
            store = _store(api)
            ended = store.hear_again(account, chat, by="ouroboros") if store is not None else []
        except (OSError, sqlite3.Error):
            return {"ok": False, "state": "unconfirmed", "error": "It could not be confirmed. Ask telegram_not_heard, and "
                    "try again if they are still there."}
        if not ended:
            return {"ok": True, "state": "already", "note": f"Nobody with the chat ID {chat} is unheard by the bot "
                    f"{account}. telegram_not_heard lists whom you do not hear. Nothing changed."}
        return {"ok": True, "state": "applied", **_facts(ended[0]),
                "note": "What they write now is treated like anybody's again. What was not received is gone, and what you "
                        "had not sent them stays unsent."}

    return telegram_hear_again


def make_not_heard_tool(api: Any):
    def telegram_not_heard(ctx: Any = None) -> Dict[str, Any]:
        if not _with_my_human(ctx):
            return SendRefused("not_here", _ELSEWHERE).answer()
        try:
            store = _store(api)
            now, back = (store.not_heard(), store.heard_again(_BACK_SHOWN)) if store is not None else ([], [])
        except (OSError, sqlite3.Error):
            return {"ok": False, "error": "The list could not be read now. Try again."}
        return {
            "ok": True, "not_heard": [{**_facts(row), "line_in_main": line_state(row)} for row in now],
            "heard_again_lately": [{**_facts(row), "again_since": _utc(row["ended_at"] or row["until"]),
                                    "by": {"owner": "your human, in Settings", "ouroboros": "you"}.get(
                                        row["ended_by"], "the end of the term")} for row in back],
        }

    return telegram_not_heard


def people_text(rows: Iterable[Dict[str, Any]]) -> str:
    """The list as Settings show it, one person to a paragraph."""
    shown: List[str] = []
    for row in rows:
        facts = _facts(row)
        term = f", until {_utc(row['until'])}" if row["until"] is not None else ""
        came = f"{row['dropped']} not received, the last {_utc(row['dropped_at'])}" if row["dropped"] else "nothing came since"
        shown.append(f"{facts['person']}\nReason: {facts['reason']}\nSince {facts['since']}{term} · {came}"
                     + ("" if row["line_at"] is not None else f"\nThe line in Main is {line_state(row)}"))
    return "\n\n".join(shown) or "Nobody. Ouroboros hears everyone who may write."


def find_person(rows: List[Dict[str, Any]], named: str) -> Optional[Dict[str, Any]]:
    """The one person in the list that Settings name by ID or @username."""
    named = named.strip().lstrip("@").casefold()
    found = {row["chat_id"]: row for row in rows if named and named in (row["chat_id"], row["username"].casefold())}
    return next(iter(found.values())) if len(found) == 1 else None
