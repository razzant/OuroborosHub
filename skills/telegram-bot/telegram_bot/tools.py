"""Model-selected Telegram actions using the existing durable outbox."""

from __future__ import annotations

from dataclasses import dataclass
import pathlib
import re
import sqlite3
import stat
import time
from typing import Any, Callable, Optional

from . import forwarding, outbox_files
from .api import CLOUD_PHOTO_UPLOAD_LIMIT, CLOUD_UPLOAD_LIMIT, MEDIA_METHODS
from .custody import CustodyStore
from .delivery import BLANK_CAPTION, blank_caption, has_visible_text, names_message, tool_origin
from .formatting import prepare_caption
from .senders import ANSWERS, SKILL_EVENT_ID, linked_event, normalized_chat
from .owner_feed import (
    SOURCE_OWNER_BOT,
    SOURCE_STANDALONE,
    canonical_bot_id,
    normalize_place_binding,
    owner_state_dir,
    owner_store_exists,
    owner_store_path,
)


SEND_KINDS = ("message", *MEDIA_METHODS, "album")
# sendMediaGroup takes these; photos and videos mix, audio and documents group only with their own kind.
ALBUM_KINDS = ("photo", "video", "audio", "document")
# Telegram plays a voice message from OGG/Opus, MP3 or M4A (https://core.telegram.org/bots/api#sendvoice).
_VOICE_SUFFIXES = (".ogg", ".oga", ".opus", ".mp3", ".m4a")
ACCOUNT_ID_SCHEMA = {
    "type": "string",
    "description": (
        "Optional exact numeric Telegram bot account ID. Required when acting through the connected "
        "owner-bot group feed so the Host guard checks that exact place; omit for legacy standalone bot calls."
    ),
}


# A send answers with what became of its message when that is known this soon.
OUTCOME_WAIT_SECONDS = 10.0
_ENDS = ("delivered", "failed", "uncertain")
COMES_BACK = ("Queued; its outcome is not known yet. If it fails, or nobody can tell, that comes back here while this "
              "work runs, later to its room or its result.")


def _in_this_chat(store: CustodyStore, ctx: Any, conversation: str) -> str:
    """What other work of Ouroboros cannot see when it writes to a chat (``conversation``: its key with this bot): a turn
    begun there that may still write, and messages not settled yet. Nothing for the chat's own turn (own_turn): its
    later messages reach it. Work that grew out of such a turn is told like any other."""
    if own_turn(ctx).get("conversation_key") == conversation:
        return ""
    messages, since, unfinished = store.chat_now(conversation)
    return " ".join(filter(None, (
        "A turn that a message of this chat began has not reported its end: it may still write there." if unfinished else "",
        "" if not messages else f"1 message of this chat, received {since}, is not settled yet: a turn may still answer it."
        if messages == 1 else f"{messages} messages of this chat, the oldest received {since}, are not settled yet: "
                              "a turn may still answer them.")))


def with_outcome(operation: str, facts: dict, store: CustodyStore, ctx: Any, *, queued: bool, account_id: Any = "",
                 topic_id: Any = "") -> dict[str, Any]:
    """A send's answer (``facts`` name the message): what became of its saved row, looked up five times a second. A row
    still open after the wait is marked, so a bad end goes back to who sent it (CustodyStore.owe_bad_end); COMES_BACK
    says so only when the row does: it met its bot under an Ouroboros that returns such messages
    (runtime._resolved_reporting). No wait in a live call, where a person listens, or for a request ID used before.
    ``in_this_chat`` says what else goes on where the message went (_in_this_chat): with ``account_id``, the bot it
    left from, once that is known."""
    delivery_id = f"telegram-{operation}:{facts['request_id']}"
    metadata = getattr(ctx, "task_metadata", None) or {}
    until = time.monotonic() + (OUTCOME_WAIT_SECONDS if queued and metadata.get("execution_transport") is None else 0)

    def ask(question: Callable[[str], Any], unanswered: Any) -> Any:
        try:
            return question(delivery_id)
        except (OSError, sqlite3.Error, ValueError):
            return unanswered  # The message is saved, whatever the store says now: never an error that reads as unsent.

    unread = {"state": "saved"}
    while (row := ask(store.delivery_receipt, unread))["state"] not in _ENDS and time.monotonic() < until:
        time.sleep(0.2)
    marked = ask(store.owe_bad_end, None) if queued and row["state"] not in _ENDS else None
    if marked is False:
        row = ask(store.delivery_receipt, unread)  # it ended after the last look
    state, sent = row["state"], row.get("provider_receipt") or {}
    ids = [part["message_id"] for part in row.get("confirmed_messages") or sent.get("messages") or [sent.get("message")]
           if names_message(part)]
    notes = [] if queued else ["Nothing new was queued; this is about the message saved before under this request_id."]
    if 0 < len(ids) < row.get("parts", 0):
        notes.append(f"Telegram confirmed {len(ids)} of its {row['parts']} parts.")
    if state == "failed":
        notes.append("It is not tried again: a corrected message needs a new request_id.")
    elif state == "uncertain":
        notes.append("It may already have reached the person.")
    elif marked and row.get("delivery_reporting", {}).get("undelivered_return") == 1 and getattr(ctx, "task_id", None):
        notes.append(COMES_BACK)
    elif state != "delivered":
        lookup = ", ".join(f"{key}={value!r}" for key, value in {"operation": operation, **facts}.items()
                           if key in ("operation", "request_id", "account_id"))
        notes.append(("The message is saved, but its state could not be read now" if row is unread else
                      "Telegram has not confirmed it yet; it goes out by itself when it can")
                     + f": telegram_receipt({lookup}) reads what Telegram did.")
    try:
        there = _in_this_chat(store, ctx, f"telegram:{account_id}:{facts['chat_id']}:{topic_id or 0}") if account_id else ""
    except (OSError, sqlite3.Error, ValueError):
        there = ""  # it could not be read now: the send's own answer stands
    return {
        "ok": state not in ("failed", "uncertain"),
        "state": {"pending": "queued", "leased": "queued"}.get(state, state),
        **({"note": " ".join(notes)} if notes else {}), **({"in_this_chat": there} if there else {}), **facts,
        **({"confirmed_message_ids": ids} if ids else {}),
        **({"error": row["error"]} if state in ("failed", "uncertain") else
           {"reason": row["error"]} if state == "held" else {}),
    }


class SendRefused(ValueError):
    """A typed refusal: nothing was queued, and ``code`` says which Bot API rule the request breaks."""

    def __init__(self, code: str, message: str, **facts: Any):
        super().__init__(message)
        self.code = code
        self.facts = facts

    def answer(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "error": str(self), **self.facts}


@dataclass(frozen=True)
class ToolSource:
    """Resolved target profile for one tool call (standalone B or owner-bot group feed A)."""

    source: str
    state_dir: pathlib.Path
    store_path: pathlib.Path
    account_id: str
    explicit: bool
    group_only: bool
    turn_bound: bool = False

    @property
    def expose_account(self) -> bool:
        """A legacy call through B keeps its response shape even when its queued row pins the bot."""
        return self.source == SOURCE_OWNER_BOT or self.explicit

    @property
    def pin_account(self) -> bool:
        return self.expose_account or self.turn_bound


def _persisted_owner_account(root: pathlib.Path) -> str:
    if not owner_store_exists(root):
        return ""
    try:
        record = CustodyStore.shared(owner_store_path(root)).confirmed_owner_bot()
    except Exception:
        return ""
    return canonical_bot_id(record.get("account_id") if isinstance(record, dict) else "")


def _turn_event(ctx: Any) -> dict[str, Any]:
    metadata = getattr(ctx, "task_metadata", None) or {}
    event = (metadata.get("presence") or {}).get("event") or {} if isinstance(metadata, dict) else {}
    return event if isinstance(event, dict) and event.get("provider") == "telegram" else {}


def own_turn(ctx: Any) -> dict[str, Any]:
    """The Host's facts of the conversation (``focus``) when this call comes from the very turn a message woke, else
    ``{}``. Work that grew out of such a turn keeps its ``focus`` and even its event, but never its ``wake_cause``."""
    metadata = getattr(ctx, "task_metadata", None) or {}
    focus = metadata.get("focus") if isinstance(metadata, dict) else None
    return focus if isinstance(focus, dict) and metadata.get("wake_cause") == "focus" else {}


def _turn_account_id(ctx: Any) -> str:
    return canonical_bot_id(_turn_event(ctx).get("account_id"))


def _owner_turn(root: pathlib.Path, ctx: Any) -> Optional[bool]:
    """Whether this turn's event came through the owner's own bot: its event is in that bot's own store (every event
    there keeps its place binding). An unreadable store leaves the source unknown."""
    source = str(_turn_event(ctx).get("source_event_id") or "")
    if not source:
        return False
    try:
        if not owner_store_exists(root):
            return False
        return CustodyStore.shared(owner_store_path(root)).inbox_place_binding(source) is not None
    except Exception:
        return None


@dataclass(frozen=True)
class TurnTarget:
    """This turn's own event, when a call acts on it: the store that holds it (``source``), the bot it came through
    and, for the owner's bot, the exact place connection it arrived under (``binding``)."""

    source: str
    account_id: str
    binding: Optional[dict[str, Any]] = None


def _turn_source_unavailable() -> SendRefused:
    return SendRefused(
        "turn_source_unavailable",
        "Could not verify the source of this Telegram turn's action. Nothing was done; try again when its history can be read.",
    )


def turn_target(root: pathlib.Path, ctx: Any, chat_id: Any, *, topic_id: Any = None,
                message_id: Any = None) -> Optional[TurnTarget]:
    """This turn's own event when the call acts in that event's own chat and topic (a send, typing) or on that event's
    own message (``message_id``: a reaction, a deletion); else ``None``. Read from the store that kept the event, so the
    answer keeps the bot and connection the event arrived under, whichever bots are active now."""
    event = _turn_event(ctx)
    source_id, chat = str(event.get("source_event_id") or ""), normalized_chat(chat_id)
    if not source_id or not chat or str(event.get("conversation_id") or "") != chat:
        return None
    target = message_id if message_id is not None else topic_id
    address = str(target).strip() if target not in (None, "") else ""

    def address_of(payload: dict[str, Any]) -> Any:
        if message_id is None:
            return payload.get("thread_id")
        message = payload.get("message")
        return message.get("message_id") if isinstance(message, dict) else None

    for kind, path in ((SOURCE_OWNER_BOT, owner_store_path(root)), (SOURCE_STANDALONE, root / "custody.sqlite3")):
        try:
            if not path.is_file():
                continue
            record = CustodyStore.shared(path).inbox_event(source_id)
        except (OSError, sqlite3.Error, ValueError) as exc:
            # The Host event can rule out this target, but only readable custody can choose its bot/connection.
            declared = address_of(event)
            if declared is not None and str(declared) != address:
                return None
            raise _turn_source_unavailable() from exc
        if record is None:
            continue
        payload, binding = record
        if str(address_of(payload) or "") != address:
            return None
        account = canonical_bot_id(payload.get("account_id"))
        if not account:
            raise _turn_source_unavailable()
        if kind == SOURCE_STANDALONE:
            return TurnTarget(kind, account)
        thread = str(payload.get("thread_id") or "")
        binding = normalize_place_binding(binding, account_id=account, conversation_id=chat, thread_id=thread)
        if binding is None:
            raise _turn_source_unavailable()
        return TurnTarget(kind, account, binding)
    return None


def answered_event(ctx: Any, chat_id: Any) -> Optional[str]:
    """What a tool's row to ``chat_id`` answers (senders.ANSWERS). This turn's own event ID when the event came through
    a bot of this skill and the row goes to its chat (any topic) or its sender's direct chat (senders.linked_event):
    the outbox sends such a row only while it finds that event and its sender is allowed. ``""`` when the row goes to
    another chat and the event names both its chat and its sender: it demonstrably answers no event of these bots, so
    it is sent even while the list cannot be read or the event's record is gone. ``None`` leaves the row unmarked, as
    rows of earlier versions are, and the outbox judges it by its origin (tool_origin) and the event kept for that:
    a turn with no event of these bots (proactive work, another connector's turn) is then never the list's, and a turn
    whose event cannot tell is checked as a possible answer."""
    event = _turn_event(ctx)
    source_id = str(event.get("source_event_id") or "")
    if SKILL_EVENT_ID.fullmatch(source_id) is None:
        return None
    if linked_event(chat_id, event):
        return source_id
    actor = event.get("actor") if isinstance(event.get("actor"), dict) else {}
    named = str(event.get("conversation_id") or "") and str(actor.get("platform_actor_id") or "")
    return "" if named and re.fullmatch(r"-?[1-9][0-9]*", normalized_chat(chat_id)) else None


def mark_answered(payload: dict[str, Any], answered: Optional[str]) -> dict[str, Any]:
    """Store what the row answers (answered_event), ``""`` included; ``None`` leaves the row unmarked."""
    if answered is not None:
        payload[ANSWERS] = answered
    return payload


def _not_this_turns_route(account: str) -> SendRefused:
    return SendRefused(
        "account_not_active",
        f"The bot this turn came through ({account}) is not your connected bot for it now. Nothing was queued; this "
        "conversation is not continued through another bot.",
    )


def resolve_tool_source(
    root_state_dir: Any,
    *,
    account_id: Any = "",
    ctx: Any = None,
    standalone_account: Callable[[], str] = lambda: "",
    owner_account: Callable[[], str] = lambda: "",
    standalone_configured: Optional[Callable[[], bool]] = None,
    turn: Optional[TurnTarget] = None,
) -> ToolSource:
    """Resolve explicit A vs standalone B without ever selecting A behind the Host guard.

    - Explicit ``account_id`` must match confirmed A or confirmed B (never falls back to another bot).
    - A call acting on this turn's own event (``turn``, see ``turn_target``) that names the bot the event came
      through keeps that event's route: the owner bot's store for an owner-bot event, the standalone one's for its
      own, whatever role that bot has now; otherwise it is refused.
    - Omitted ``account_id`` never routes to A: if the turn came from A, or A is active without standalone B,
      refuses with ``account_id_required`` so callers pass explicit ``account_id`` at the Host guard.
    - An omitted standalone B account retains the bot of its exact turn target, if known; other legacy B calls
      remain unpinned.
    """
    root = pathlib.Path(root_state_dir)
    raw = str(account_id or "").strip() if account_id is not None else ""
    if raw and not canonical_bot_id(raw):
        raise SendRefused("invalid_account_id", "account_id must be a positive numeric Telegram bot id")
    req = canonical_bot_id(raw) if raw else ""

    bot_b = canonical_bot_id(standalone_account())
    bot_a = canonical_bot_id(owner_account()) or _persisted_owner_account(root)

    def _source_a() -> ToolSource:
        return ToolSource(
            source=SOURCE_OWNER_BOT,
            state_dir=owner_state_dir(root),
            store_path=owner_store_path(root),
            account_id=bot_a,
            explicit=True,
            group_only=True,
        )

    def _source_b(resolved_id: str, *, explicit: bool, turn_bound: bool = False) -> ToolSource:
        return ToolSource(
            source=SOURCE_STANDALONE,
            state_dir=root,
            store_path=root / "custody.sqlite3",
            account_id=resolved_id,
            explicit=explicit,
            group_only=False,
            turn_bound=turn_bound,
        )

    turn_account = _turn_account_id(ctx)
    owner_turn = turn.source == SOURCE_OWNER_BOT if turn is not None else _owner_turn(root, ctx)
    if req:
        if turn is not None:
            # This turn's own event, through the bot it came through: only that event's own route. A bot that now
            # has the other role (or another bot in this one) is never a way to continue it.
            if req != turn.account_id:
                raise SendRefused(
                    "turn_account_mismatch",
                    f"This action belongs to the bot that received the message ({turn.account_id}). Nothing was queued.",
                )
            if owner_turn and req == bot_a:
                return _source_a()
            if not owner_turn and req == bot_b:
                return _source_b(bot_b, explicit=True, turn_bound=True)
            raise _not_this_turns_route(req)
        if bot_a and req == bot_a and req != bot_b:
            return _source_a()
        if bot_b and req == bot_b:
            return _source_b(bot_b, explicit=True)
        if owner_turn and req == turn_account:
            # The owner's bot this turn came through is not the one connected now: its conversation is not moved to
            # another bot.
            raise _not_this_turns_route(req)
        active = sorted({acc for acc in (bot_a, bot_b) if acc})
        known = ", ".join(active) if active else "none confirmed yet"
        raise SendRefused(
            "unknown_account_id",
            f"account_id {req} does not match an active Telegram bot in this skill (active: {known}).",
        )

    # An omitted account_id is refused only for a turn that came through the owner's bot (its event is in that bot's
    # store, whichever bot is active now: the hint names the turn's own bot, never the current one), or while only the
    # owner's bot is set up. A standalone-B turn and any call while a standalone token is set keep the 0.13.1 path,
    # also before getMe confirmed that bot.
    if owner_turn or (turn is None and turn_account and bot_a and turn_account == bot_a and turn_account != bot_b):
        raise SendRefused(
            "account_id_required",
            f"Pass explicit account_id='{turn_account}' when acting through the owner bot so the Host guard checks that exact place.",
        )
    if turn is not None and turn.source == SOURCE_STANDALONE:
        if (bot_b and bot_b != turn.account_id) or (bot_a == turn.account_id and not bot_b):
            raise _not_this_turns_route(turn.account_id)
        return _source_b(turn.account_id, explicit=False, turn_bound=True)
    b_configured = bool(standalone_configured()) if callable(standalone_configured) else bool(bot_b)
    if bot_a and not b_configured and not bot_b:
        raise SendRefused(
            "account_id_required",
            f"Pass explicit account_id='{bot_a}' when acting through the owner bot so the Host guard checks that exact place.",
        )
    return _source_b(bot_b, explicit=False)


def enforce_source_chat_policy(source: ToolSource, chat_id: str) -> None:
    """Owner-bot group feed tools only target negative numeric group/supergroup chat IDs."""
    if source.group_only and re.fullmatch(r"-[0-9]+", str(chat_id or "").strip()) is None:
        raise SendRefused(
            "owner_bot_group_only",
            "The connected owner bot only acts in numeric Telegram group or supergroup chats (negative chat_id); "
            "private chats stay on the built-in owner bridge.",
        )


def bind_owner_place_or_refuse(
    source: ToolSource,
    chat_id: str,
    *,
    topic_id: Any = "",
    owner_place_binder: Optional[Callable[[str, str, str], dict[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """Obtain and validate the exact wire-v2 ``owner_bot`` place binding before queueing or copying files.

    Returns ``None`` for standalone B (unchanged). For owner-bot A, refuses with a typed ``SendRefused``
    whenever the exact ``owner_bot`` place is not connected, auth-blocked, or unavailable.
    """
    if source.source != SOURCE_OWNER_BOT:
        return None
    if not callable(owner_place_binder):
        raise SendRefused(
            "place_binding_unavailable",
            "Owner-bot place binder is unavailable. Nothing was queued.",
        )
    thread = str(topic_id).strip() if topic_id not in (None, "") else ""
    if thread and re.fullmatch(r"[1-9][0-9]*", thread) is None:
        raise SendRefused("invalid_topic_id", "topic_id must be a positive numeric forum topic id")
    verdict = owner_place_binder(source.account_id, str(chat_id).strip(), thread)
    if not isinstance(verdict, dict):
        raise SendRefused(
            "place_binding_unavailable",
            "Presence Host did not return a valid owner-bot place binding. Nothing was queued.",
        )
    binding = normalize_place_binding(
        verdict.get("binding"),
        account_id=source.account_id,
        conversation_id=str(chat_id).strip(),
        thread_id=thread,
    )
    state = str(verdict.get("state") or "").strip()
    if binding is not None and (verdict.get("allowed") is True or state in {"active", "silent", "paused"}):
        return binding
    code = str(verdict.get("code") or "").strip() or "place_not_connected"
    error = str(verdict.get("error") or "").strip() or (
        "Connect this group chat for the owner bot in Places first. Nothing was queued."
        if code == "place_not_connected"
        else f"Could not bind owner-bot place ({code}). Nothing was queued."
    )
    raise SendRefused(code, error)


def turn_place_or_bind(
    source: ToolSource,
    turn: Optional[TurnTarget],
    chat_id: str,
    *,
    topic_id: Any = "",
    owner_place_binder: Optional[Callable[[str, str, str], dict[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """The place connection an owner-bot call acts under. A call on this turn's own event (its chat and topic, or its
    message), through the owner's bot that event came through, keeps the connection the event arrived under: it is never
    bound again to a newer one, and if that connection has ended the row ends unsent. Any other call is bound now."""
    thread = str(topic_id).strip() if topic_id not in (None, "") else ""
    if source.source == SOURCE_OWNER_BOT and turn is not None:
        if (turn.binding is None or turn.binding["conversation_id"] != str(chat_id).strip()
                or turn.binding["thread_id"] != thread):
            raise SendRefused(
                "turn_topic_mismatch",
                "Use the chat and topic of the original Telegram message. Nothing was queued.",
            )
        return turn.binding
    return bind_owner_place_or_refuse(source, chat_id, topic_id=topic_id, owner_place_binder=owner_place_binder)


def _upload_limit(kind: str) -> int:
    return CLOUD_PHOTO_UPLOAD_LIMIT if kind == "photo" else CLOUD_UPLOAD_LIMIT


def upload_path(kind: str, file_path: Any) -> str:
    """An existing file within the cloud Bot API's upload limit for ``kind``; refused, never cut."""
    path = pathlib.Path(str(file_path or "")).expanduser()
    if not path.is_file():
        raise SendRefused("file_missing", "file_path must name an existing file")
    size, limit = path.stat().st_size, _upload_limit(kind)
    if size > limit:
        raise SendRefused("file_too_large", f"{path.name} is {size:,} bytes; the Bot API accepts a {kind} of at most "
                          f"{limit // (1024 * 1024)} MB from a bot. Not queued.", size_bytes=size, limit_bytes=limit)
    if kind == "voice" and not path.name.lower().endswith(_VOICE_SUFFIXES):
        raise SendRefused("voice_format", "Telegram plays a voice message from OGG/Opus, MP3 or M4A; send this file "
                          "as audio or document. Not queued.")
    return str(path.resolve())


def queue_file(kind: str, source: str, state_dir: Any) -> dict[str, Any]:
    """Keep a copy of the bytes of ``source`` now: the row sends that copy, never this path.

    ``source`` is what ``upload_path`` returned for ``kind``: the name the caller gave was checked there, once, and
    this is the file it resolves to. The copy holds the upload limit on the bytes it reads. Returns the row's
    ``_frozen`` record ({path, sha256, size, source}); ``path`` keeps the resolved file's name, which Telegram shows
    for a document, as 0.12.0 sent it. Refused, with nothing kept, when the file cannot be copied.
    """
    limit = _upload_limit(kind)
    try:
        return outbox_files.keep(pathlib.Path(source), state_dir, limit)
    except outbox_files.CopyTooLarge as exc:
        raise SendRefused("file_too_large", f"{exc}; the Bot API accepts a {kind} of at most "
                          f"{limit // (1024 * 1024)} MB from a bot. Not queued.", limit_bytes=limit) from exc
    except OSError as exc:
        raise SendRefused("file_copy_failed", f"{pathlib.Path(source).name} could not be copied for sending "
                          f"({type(exc).__name__}: {exc.strerror or exc}). Not queued.") from exc


def discard_files(records: list[dict[str, Any]], state_dir: Any) -> None:
    """Remove the copies this call kept when it queued nothing (refused, or its request_id was already queued)."""
    outbox_files.discard(records, state_dir)


def discard_unqueued(records: list[dict[str, Any]], state_dir: Any, store: Any, delivery_id: str) -> None:
    """After an enqueue that raised, remove this call's copies only if the row cannot name them.

    SQLite may have committed the row before the error reached this call, and then the copy is that row's only bytes.
    So they are removed only when no store was opened, or the store, read back, has no row ``delivery_id`` naming
    them; they stay when the row names them or the store cannot be read to say.
    """
    if not records:
        return
    if store is not None:
        try:
            named = {str(record["path"]) for record in outbox_files.records(store.outbox_payload(delivery_id))}
        except Exception:
            return  # whether the row was queued is unknown: its only copy stays
        if any(str(record.get("path")) in named for record in records):
            return
    outbox_files.discard(records, state_dir)


def frozen_caption(caption: str, markdown: bool) -> dict[str, str]:
    try:
        return prepare_caption(caption, markdown=markdown)
    except ValueError as exc:
        raise SendRefused("caption_too_long", str(exc)) from exc


def send_caption(caption: str, markdown: bool) -> dict[str, str]:
    rendered = frozen_caption(caption.replace("\x00", ""), markdown)
    if blank_caption(caption, rendered):
        raise SendRefused("text_blank", BLANK_CAPTION + " Nothing was queued.")
    return rendered


def album_items(items: Any, caption: str, markdown: bool,
                state_dir: Any = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """The album as queued, as it will be sent, after Telegram's composition rules (sendMediaGroup), and the copies.

    With ``state_dir`` each file is copied once every check has passed, and both lists name the copies; without it
    the files are only checked and no copy is kept.
    """
    if not isinstance(items, list) or not 2 <= len(items) <= 10:
        raise SendRefused("album_size", "an album has 2 to 10 items. Not queued.")
    if any(not isinstance(item, dict) for item in items):
        raise SendRefused("album_item", "each album item is {kind, file_path, caption}. Not queued.")
    kinds = [str(item.get("kind") or "") for item in items]
    other = next((kind for kind in kinds if kind not in ALBUM_KINDS), None)
    if other is not None:
        raise SendRefused("album_kind", f"an album holds photo, video, audio or document items; send {other or 'that'} "
                          "on its own. Not queued.")
    if not (set(kinds) <= {"photo", "video"} or len(set(kinds)) == 1):
        raise SendRefused("album_mixed", "Telegram groups photos with videos, audio only with audio and documents only "
                          "with documents. Not queued.")
    captions = [str(item.get("caption") or "") for item in items]
    if caption and any(captions):
        raise SendRefused("album_caption", "give the album one caption, or captions on its items, not both. Not queued.")
    captions[0] = captions[0] or caption
    paths = [upload_path(kind, item.get("file_path")) for kind, item in zip(kinds, items)]
    rendered = [send_caption(text, markdown) for text in captions]
    kept: list[dict[str, Any]] = []
    if state_dir is not None:
        try:
            for kind, path in zip(kinds, paths):
                kept.append(queue_file(kind, path, state_dir))
        except BaseException:
            discard_files(kept, state_dir)
            raise
        paths = [record["path"] for record in kept]
    queued = [{"kind": kind, "file_path": path, "caption": text} for kind, path, text in zip(kinds, paths, captions)]
    return queued, [{**item, "caption": frozen} for item, frozen in zip(queued, rendered)], kept


TELEGRAM_TYPING_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "account_id": ACCOUNT_ID_SCHEMA,
        "chat_id": {"type": "string", "description": "This turn's own Telegram chat ID, as in the event."},
        "topic_id": {"type": "integer", "description": "This turn's forum topic, as in the event; omit outside a forum topic."},
    },
    "required": ["chat_id"],
}


def make_typing_tool(
    api: Any,
    *,
    standalone_account: Callable[[], str] = lambda: "",
    owner_account: Callable[[], str] = lambda: "",
    standalone_configured: Optional[Callable[[], bool]] = None,
    owner_place_binder: Optional[Callable[[str, str, str], dict[str, Any]]] = None,
):
    """Ask the runtime to show "typing…" for the calling turn. The call records a request and contacts no one, so it
    answers ``requested``. Not speech: no outbox row, no receipt, no delivery report."""
    def telegram_typing(
        ctx: Any = None, *, chat_id: str, topic_id: int | None = None, account_id: str = "",
    ) -> dict[str, Any]:
        metadata = getattr(ctx, "task_metadata", None) or {}
        event = (metadata.get("presence") or {}).get("event") or {} if isinstance(metadata, dict) else {}
        turn = str(getattr(ctx, "task_id", "") or "").strip()
        own_chat, own_topic = str(event.get("conversation_id") or ""), str(event.get("thread_id") or "")
        own_account = canonical_bot_id(event.get("account_id"))
        if event.get("provider") != "telegram" or not turn or not own_chat:
            return {"ok": False, "code": "no_turn", "error": "typing shows only during a Telegram Presence turn, in "
                    "its own chat. Nothing was shown."}
        if str(chat_id or "").strip() != own_chat or (topic_id not in (None, "") and str(topic_id) != own_topic):
            where = f"chat {own_chat}" + (f", topic {own_topic}" if own_topic else "")
            return {"ok": False, "code": "other_conversation", "error": f"typing shows only in this turn's {where}. "
                    "Nothing was shown."}
        raw_account = str(account_id or "").strip()
        if raw_account and own_account and raw_account != own_account:
            return {"ok": False, "code": "other_conversation",
                    "error": f"typing shows only under this turn's bot account {own_account}. Nothing was shown."}
        try:
            root = pathlib.Path(api.get_state_dir())
            own = turn_target(root, ctx, own_chat, topic_id=own_topic)
            source = resolve_tool_source(
                root,
                account_id=raw_account,
                ctx=ctx,
                standalone_account=standalone_account,
                owner_account=owner_account,
                standalone_configured=standalone_configured,
                turn=own,
            )
            enforce_source_chat_policy(source, own_chat)
            store = CustodyStore.shared(source.store_path, owner_bot=source.source == SOURCE_OWNER_BOT)
            source_event_id = str(event.get("source_event_id") or "")
            if not store.turn_live(source_event_id, turn):
                return {"ok": False, "code": "turn_ended", "error": "this turn is no longer live here. Nothing was shown."}
            place_binding: Optional[dict[str, Any]] = None
            if source.source == SOURCE_OWNER_BOT:
                # The turn's own event decides: its bot and the place connection it arrived under, never the bot or
                # place active now.
                if own is None or own.binding is None or own.account_id != source.account_id:
                    return {"ok": False, "code": "turn_place_unknown",
                            "error": "this turn's own bot and place connection are not the ones connected here now. "
                                     "Nothing was shown."}
                place_binding = own.binding
        except SendRefused as refusal:
            return refusal.answer()
        # The forum topic of the turn's event, never a reply chain (events.py keeps that as reply_chain_id).
        store.request_typing(
            chat_id=own_chat,
            topic_id=own_topic,
            turn_ref=turn,
            source_event_id=source_event_id,
            place_binding=place_binding,
        )
        return {
            "ok": True,
            "typing": "requested",
            **({"account_id": source.account_id} if source.expose_account else {}),
            "chat_id": own_chat,
            **({"topic_id": int(own_topic)} if own_topic else {}),
            "note": "Nothing was sent yet. The transport shows it while this turn runs and this place may act, until "
                    "your next message here is delivered (one already queued counts: ask again after it), the turn's "
                    "end or about 2 minutes. It is not speech and does not replace a reply.",
        }

    return telegram_typing


MODERATION_SCHEMA = {
    "type": "object",
    "properties": {
        "account_id": ACCOUNT_ID_SCHEMA,
        "action": {
            "type": "string",
            "enum": ["delete_message", "restrict_member", "ban_member", "unban_member"],
        },
        "chat_id": {
            "type": "string",
            "description": "Exact Telegram chat ID from the event facts or an explicitly selected target.",
        },
        "message_id": {
            "type": "integer",
            "description": "Exact message ID for delete_message.",
        },
        "user_id": {
            "type": "integer",
            "description": "Exact actor ID for member operations.",
        },
        "permissions": {
            "type": "object",
            "additionalProperties": {"type": "boolean"},
            "description": "Telegram ChatPermissions for restrict_member; true permissions can lift a restriction.",
        },
        "until_date": {
            "type": "integer",
            "description": "Optional Unix timestamp for ban/restrict expiry. Zero means indefinite; Telegram also treats durations below 30 seconds or over 366 days as indefinite.",
        },
        "revoke_messages": {
            "type": "boolean",
            "description": "Delete the banned member's messages; Telegram always does so in supergroups/channels.",
        },
        "request_id": {
            "type": "string",
            "description": "Stable caller ID; reuse for retries of the same operation.",
        },
    },
    "required": ["action", "chat_id", "request_id"],
}


TELEGRAM_OPERATION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "account_id": ACCOUNT_ID_SCHEMA,
        "method": {"type": "string", "enum": ["editMessageText", "editMessageCaption", "setMessageReaction"],
                   "description": "editMessageText changes a text message; editMessageCaption changes or removes the caption of this bot's own photo, video, document, audio, voice or animation message, without a new post (the owner's group-feed bot cannot)."},
        "chat_id": {"type": "string", "description": "Exact numeric Telegram chat ID."},
        "message_id": {"type": "integer", "description": "Exact provider message ID."},
        "text": {"type": "string", "description": "Replacement text for editMessageText; for editMessageCaption the whole new caption (up to 1024 UTF-16 units after formatting), the only words the Host sees."},
        "parse_mode": {"type": "string", "enum": ["HTML", "MarkdownV2"],
                       "description": "Optional text formatting for editMessageText; omit for plain text. Not for editMessageCaption: it uses markdown."},
        "clear_caption": {"type": "boolean", "default": False,
                          "description": "editMessageCaption only: remove the caption. Leave text out; an empty text alone is refused."},
        "markdown": {"type": "boolean", "default": True,
                     "description": "editMessageCaption only: render standard Markdown, as telegram_send does; false keeps punctuation literal."},
        "topic_id": {"type": "integer", "description": "Known forum topic of the target. Checked against this topic's place and used for local ordering and history; never sent to Telegram. A reaction in a forum needs it unless the message is in General."},
        "reaction": {"type": "array", "maxItems": 1, "items": {"type": "object", "additionalProperties": True}, "description": "At most one Telegram reaction: {\"type\":\"emoji\",\"emoji\":...} or {\"type\":\"custom_emoji\",\"custom_emoji_id\":...}. It replaces this bot's earlier reaction; [] removes it. Paid reactions are not available to bots."},
        "is_big": {"type": "boolean", "default": False},
        "original_delivery_id": {"type": "string", "description": "Optional prior durable send identity retained as a source reference."},
        "request_id": {"type": "string", "description": "Stable operation identity; reuse only for the same logical mutation."},
    },
    "required": ["method", "chat_id", "message_id", "request_id"],
}


def _positive_id(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    parsed = int(value)
    if parsed <= 0 or str(parsed) != str(value).strip():
        raise ValueError(f"{name} must be a positive integer")
    return parsed


def make_moderation_tool(
    api: Any,
    *,
    standalone_account: Callable[[], str] = lambda: "",
    owner_account: Callable[[], str] = lambda: "",
    standalone_configured: Optional[Callable[[], bool]] = None,
    owner_place_binder: Optional[Callable[[str, str, str], dict[str, Any]]] = None,
):
    def telegram_moderate(
        ctx: Any = None,
        *,
        action: str,
        chat_id: str,
        request_id: str,
        account_id: str = "",
        message_id: int = 0,
        user_id: int = 0,
        permissions: dict[str, bool] | None = None,
        until_date: int = 0,
        revoke_messages: bool = False,
    ) -> dict[str, Any]:
        try:
            root = pathlib.Path(api.get_state_dir())
            # Deleting this turn's own message acts on that event, under the bot and connection it came through.
            turn = turn_target(root, ctx, chat_id, message_id=message_id) if action == "delete_message" else None
            source = resolve_tool_source(
                root,
                account_id=account_id,
                ctx=ctx,
                standalone_account=standalone_account,
                owner_account=owner_account,
                standalone_configured=standalone_configured,
                turn=turn,
            )
            target = str(chat_id).strip()
            if re.fullmatch(r"-?[0-9]+", target) is None:
                raise ValueError("chat_id must be an exact numeric Telegram id")
            enforce_source_chat_policy(source, target)
            if not str(request_id).strip():
                raise ValueError("request_id is required for a retryable operation")
            parameters: dict[str, Any] = {"chat_id": target}
            if action == "delete_message":
                parameters["message_id"] = _positive_id(message_id, "message_id")
            elif action in {"restrict_member", "ban_member", "unban_member"}:
                parameters["user_id"] = _positive_id(user_id, "user_id")
                if action == "restrict_member":
                    if (
                        not isinstance(permissions, dict)
                        or not permissions
                        or any(
                            type(value) is not bool for value in permissions.values()
                        )
                    ):
                        raise ValueError(
                            "permissions must be a nonempty Telegram ChatPermissions object of boolean values"
                        )
                    parameters.update(
                        permissions=dict(permissions),
                        use_independent_chat_permissions=True,
                    )
                if action in {"restrict_member", "ban_member"}:
                    if isinstance(until_date, bool) or int(until_date) < 0:
                        raise ValueError(
                            "until_date must be a nonnegative Unix timestamp"
                        )
                    parameters["until_date"] = int(until_date)
                if action == "ban_member":
                    parameters["revoke_messages"] = bool(revoke_messages)
                if action == "unban_member":
                    parameters["only_if_banned"] = True
            else:
                raise ValueError("unsupported Telegram moderation action")
            store = CustodyStore.shared(source.store_path, owner_bot=source.source == SOURCE_OWNER_BOT)
            # Deleting a known message acts in its own topic's place; member actions act on the whole group, so they
            # need the group's own place (no topic).
            local_topic = ""
            if source.source == SOURCE_OWNER_BOT and action == "delete_message":
                if turn is not None and turn.binding is not None and turn.account_id == source.account_id:
                    local_topic = turn.binding["thread_id"]
                else:
                    known = store.reaction_target(source.account_id, target, parameters["message_id"])
                    if known.get("retained") and known.get("topic_id"):
                        local_topic = str(known["topic_id"])
            place_binding = turn_place_or_bind(
                source,
                turn,
                target,
                topic_id=local_topic,
                owner_place_binder=owner_place_binder,
            )
        except SendRefused as refusal:
            return refusal.answer()
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        receipt = str(request_id).strip()
        payload: dict[str, Any] = {
            "kind": "moderation",
            "chat_id": target,
            "action": action,
            "parameters": parameters,
        }
        if source.pin_account:
            payload["account_id"] = source.account_id
        if local_topic:
            payload["topic_id"] = local_topic
        if place_binding is not None:
            payload["_place_binding"] = place_binding
        inserted = store.enqueue_outbox(
            f"telegram-moderate:{receipt}",
            payload,
        )
        return {
            "ok": True,
            "state": "queued" if inserted else "already_queued",
            "request_id": receipt,
            "action": action,
            **({"account_id": source.account_id} if source.expose_account else {}),
        }

    return telegram_moderate


TELEGRAM_FORWARD_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "account_id": {
            "type": "string",
            "description": (
                "Exact numeric Telegram id of the separate bot that knows the chosen messages and repeats them. "
                "A call without it queues and shows nothing and answers with it in retry_arguments."
            ),
        },
        "chat_id": {"type": "string", "description": "Exact numeric Telegram chat ID to repeat the messages into."},
        "topic_id": {"type": "integer", "description": "Forum topic of chat_id to repeat them into; omit for none."},
        "from_chat_id": {"type": "string", "description": "Exact numeric Telegram chat ID the chosen messages are in."},
        "from_topic_id": {
            "type": "integer",
            "description": "Forum topic the chosen messages are in, as this bot recorded it (retry_arguments names it).",
        },
        "message_ids": {
            "type": "array",
            "minItems": 1,
            "maxItems": forwarding.MAX_MESSAGES,
            "items": {"type": "integer"},
            "description": (
                "Exact IDs of the messages to repeat, all in one chat and topic: one post, or chosen parts of one "
                "album. Separate posts are refused (one call each); other parts of an album are never added."
            ),
        },
        "mode": {
            "type": "string",
            "enum": list(forwarding.MODES),
            "default": "forward",
            "description": (
                "forward (default): Telegram repeats them under its \"Forwarded from\" header. copy: without that "
                "header; only when a copy was asked for. Neither is ever used in place of the other."
            ),
        },
        "caption": {
            "type": "string",
            "description": (
                "copy only. Omit to keep captions; \"\" removes them; any other text, sent as plain text up to 1024 "
                "characters, replaces the caption of one copied media message."
            ),
        },
        "source": {
            "type": "object",
            "description": (
                "The chosen messages as this bot recorded them: pass retry_arguments.source unchanged. It is given "
                "only to a call naming this bot and where the messages are, and checked against this bot's records "
                "now and again before Telegram is asked."
            ),
        },
        "request_id": {
            "type": "string",
            "description": (
                "Stable identity of this repost; reuse it only to ask for the same repost again."
            ),
        },
    },
    "required": ["chat_id", "from_chat_id", "message_ids", "request_id"],
}
# What makes two calls the same repost: the bot, both ends and the exact messages, the mode and its caption. Where the
# messages are (from_topic_id) and their description follow from these.
_FORWARD_IDENTITY = ("account_id", "chat_id", "topic_id", "from_chat_id", "message_ids", "mode", "caption")
_BLANK_COPY = 'The caption is blank. Pass "" to remove captions or provide visible text. Nothing was queued.'


def _numeric_chat(value: Any, name: str) -> str:
    text = "" if value is None or isinstance(value, bool) else str(value).strip()
    if re.fullmatch(r"-?[0-9]+", text) is None or int(text) == 0:
        raise ValueError(f"{name} must be an exact numeric Telegram chat id")
    return str(int(text))


def _optional_topic(value: Any, name: str) -> str:
    return "" if value in (None, "") else str(_positive_id(value, name))


def _forward_message_ids(message_ids: Any) -> list[int]:
    if not isinstance(message_ids, list) or not message_ids:
        raise ValueError("message_ids must list 1 to 10 exact Telegram message IDs")
    if len(message_ids) > forwarding.MAX_MESSAGES:
        raise SendRefused(
            "too_many_messages",
            f"One repost repeats at most {forwarding.MAX_MESSAGES} messages (an album's size). Nothing was queued.",
        )
    ids = [_positive_id(value, "message_ids") for value in message_ids]
    if len(set(ids)) != len(ids):
        raise ValueError("message_ids names a message twice")
    # Telegram repeats several messages in increasing ID order (forwardMessages, copyMessages).
    return sorted(ids)


def _forward_caption(mode: str, caption: Any) -> Optional[str]:
    if mode not in forwarding.MODES:
        raise ValueError("mode must be forward or copy")
    if caption is None:
        return None
    if not isinstance(caption, str):
        raise ValueError("caption must be a string")
    if mode == "forward":
        raise SendRefused(
            "caption_needs_copy",
            "A forward repeats every message exactly as its sender made it, captions included; omit caption. Only a "
            "copy (mode=copy, when a copy was asked for) can keep, remove or replace captions. Nothing was queued.",
        )
    if caption and not caption.strip():
        raise SendRefused("caption_blank", _BLANK_COPY)
    if caption:
        try:
            prepare_caption(caption, markdown=False)
        except ValueError as exc:
            raise SendRefused("caption_too_long", f"{exc}. Nothing was queued.") from exc
    return caption


def _owner_bot_cannot_repost() -> SendRefused:
    return SendRefused(
        "owner_bot_cannot_repost",
        "The owner's bot (its group feed) does not repost messages; the separate bot does, for messages it knows "
        "itself, in chats it reaches. Nothing was queued.",
    )


def _forward_facts(receipt: str, request: dict[str, Any]) -> dict[str, Any]:
    return {
        "request_id": receipt,
        "account_id": request["account_id"],
        "chat_id": request["chat_id"],
        "mode": request["mode"],
        "message_ids": list(request["message_ids"]),
    }


def make_forward_tool(
    api: Any,
    *,
    standalone_account: Callable[[], str] = lambda: "",
    owner_account: Callable[[], str] = lambda: "",
    standalone_configured: Optional[Callable[[], bool]] = None,
    owner_place_binder: Optional[Callable[[str, str, str], dict[str, Any]]] = None,
):
    """telegram_forward: repeat exact messages this separate bot knows, by Telegram's own forward (or copy, asked for).

    A call that does not name the canonical bot and conversations queues nothing and shows nothing of the messages: it
    answers ``needs_arguments`` with them in ``retry_arguments``. A call naming them but not the chosen messages'
    recorded description (``source``) is answered with it, so the Host checks the repost with what it repeats and where
    it is read from. A call naming all of them queues one row bound to that description; the outbox repeats the
    messages only while it still holds. The owner's bot (group feed) never reposts.
    """
    del owner_place_binder  # The owner's bot is refused before any place is bound.

    def telegram_forward(
        ctx: Any = None,
        *,
        chat_id: str,
        from_chat_id: str,
        message_ids: list,
        request_id: str,
        account_id: str = "",
        topic_id: Any = None,
        from_topic_id: Any = None,
        mode: str = "forward",
        caption: Optional[str] = None,
        source: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        try:
            receipt = str(request_id or "").strip()
            if not receipt:
                raise ValueError("request_id is required: it names this repost for its receipt and any retry")
            chat = _numeric_chat(chat_id, "chat_id")
            topic = _optional_topic(topic_id, "topic_id")
            origin_chat = _numeric_chat(from_chat_id, "from_chat_id")
            origin_topic = _optional_topic(from_topic_id, "from_topic_id")
            ids = _forward_message_ids(message_ids)
            selected_mode = str(mode or "forward").strip()
            new_caption = _forward_caption(selected_mode, caption)
            root = pathlib.Path(api.get_state_dir())
            turn = turn_target(root, ctx, chat, topic_id=topic)
            try:
                route = resolve_tool_source(
                    root,
                    account_id=account_id,
                    ctx=ctx,
                    standalone_account=standalone_account,
                    owner_account=owner_account,
                    standalone_configured=standalone_configured,
                    turn=turn,
                )
            except SendRefused as refusal:
                if turn is not None and turn.source == SOURCE_OWNER_BOT and refusal.code in (
                        "account_id_required", "turn_account_mismatch"):
                    # This turn's own chat under the owner's bot is answered only through that bot: it never reposts.
                    raise _owner_bot_cannot_repost() from None
                if refusal.code != "account_id_required":
                    raise
                separate = canonical_bot_id(standalone_account())
                raise SendRefused(
                    "account_id_required",
                    "Reposts go through the separate bot, never the owner's bot. "
                    + (f"Pass account_id='{separate}' if that bot knows these messages. " if separate else "")
                    + "Nothing was queued.",
                ) from None
            if route.source == SOURCE_OWNER_BOT:
                raise _owner_bot_cannot_repost()
            account = route.account_id
            if not account:
                raise SendRefused(
                    "bot_unconfirmed",
                    "The separate bot is not running or has not confirmed its identity with Telegram yet (it does when "
                    "it starts with its token), so its records cannot be read. Nothing was queued; try again once it "
                    "is running.",
                )
            if getattr(ctx, "owner_dm_condition", None) is not None:
                raise SendRefused(
                    "owner_dm_not_for_reposts",
                    "This call's direct-chat condition belongs to plain text replies; a repost is checked as itself. "
                    "Nothing was queued.",
                )
            answered = answered_event(ctx, chat)
        except SendRefused as refusal:
            return refusal.answer()
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": f"{exc}. Nothing was queued."}

        request: dict[str, Any] = {
            "account_id": account, "chat_id": chat, "topic_id": topic, "from_chat_id": origin_chat,
            "message_ids": ids, "mode": selected_mode,
        }
        if new_caption is not None:
            request["caption"] = new_caption
        delivery_id = f"telegram-forward:{receipt}"
        try:
            store = CustodyStore.shared(route.store_path)
            saved = store.outbox_request_record(delivery_id)
            if saved is not None:
                # This request ID already names a queued repost: the same one is answered from it, never queued again,
                # whatever happened to its messages since; another one is refused.
                held = saved[0].get(forwarding.REQUEST_KEY) if isinstance(saved[0], dict) else None
                if not isinstance(held, dict) or any(held.get(key) != request.get(key) for key in _FORWARD_IDENTITY):
                    return {"ok": False, "code": "request_id_conflict", "request_id": receipt,
                            "error": "This request ID belongs to a different saved request. Nothing was queued; use a "
                                     "new request_id for a new repost."}
                return with_outcome("forward", _forward_facts(receipt, held), store, ctx, queued=False,
                                    account_id=held["account_id"], topic_id=held.get("topic_id"))
            # Older versions admitted invisible labels. Only a new copy has to pass the stronger check.
            if new_caption and not has_visible_text(new_caption):
                return SendRefused("caption_blank", _BLANK_COPY).answer()
            records = store.forward_sources(account, origin_chat, ids)
        except (OSError, sqlite3.Error, ValueError):
            return {"ok": False, "code": "source_records_unavailable",
                    "error": "Could not read this bot's records of the chosen messages. Nothing was queued; try again."}

        # Where the messages are is what this bot recorded: a call naming another topic is answered with it.
        topics = {str(records[mid]["topic_id"] or "") for mid in ids if records.get(mid)}
        recorded_topic = next(iter(topics)) if len(topics) == 1 else origin_topic
        retry: dict[str, Any] = {
            "account_id": account, "chat_id": chat, **({"topic_id": int(topic)} if topic else {}),
            "from_chat_id": origin_chat, **({"from_topic_id": int(recorded_topic)} if recorded_topic else {}),
            "message_ids": ids, "mode": selected_mode, **({"caption": new_caption} if new_caption is not None else {}),
            "request_id": receipt,
        }
        given_account = str(account_id or "").strip() if account_id is not None else ""
        named = {
            "chat_id": str(chat_id).strip(), "topic_id": topic_id, "from_chat_id": str(from_chat_id).strip(),
            "from_topic_id": from_topic_id, "message_ids": message_ids,
        }
        canonical_places = (named["chat_id"] == chat and named["from_chat_id"] == origin_chat
                            and named["topic_id"] == retry.get("topic_id") and named["from_topic_id"] == retry.get(
                                "from_topic_id") and named["message_ids"] == ids)
        if given_account != account or not canonical_places:
            # The Host checks a call by the bot and places it names: what the messages say is read and shown only in a
            # call that names this bot and where they are, never with the correction of either.
            return {
                "ok": False,
                "status": "needs_arguments",
                "account_id": account,
                "code": "canonical_account_required" if given_account != account else "canonical_conversation_required",
                "message": "Retry with the bot and conversations below; the chosen messages' recorded description "
                           "comes in the answer to that call. Nothing was queued.",
                "retry_arguments": retry,
            }
        try:
            current = forwarding.assess(account, origin_chat, recorded_topic, ids, records,
                                        mode=selected_mode, caption=new_caption)
        except forwarding.ForwardRefused as refusal:
            return {"ok": False, "code": refusal.code, "error": f"{refusal} Nothing was queued.", **refusal.facts}
        if not (isinstance(source, dict) and forwarding.snapshot_json(source) == forwarding.snapshot_json(current)):
            return {
                "ok": False,
                "status": "needs_arguments",
                "account_id": account,
                "code": "canonical_content_required",
                "message": "Retry with the chosen messages' recorded description below; nothing was queued.",
                "retry_arguments": {**retry, "source": current},
            }

        request["from_topic_id"] = recorded_topic
        payload: dict[str, Any] = {
            "kind": forwarding.FORWARD_KIND,
            "account_id": account,
            "chat_id": chat,
            "from_chat_id": origin_chat,
            "message_ids": ids,
            "mode": selected_mode,
            forwarding.SOURCE_KEY: current,
            forwarding.REQUEST_KEY: request,
            "_reporting": {"version": -1, "origin": tool_origin(ctx), "account_id": account},
        }
        mark_answered(payload, answered)
        if topic:
            payload["topic_id"] = topic
        if recorded_topic:
            payload["from_topic_id"] = recorded_topic
        change = forwarding.caption_change(selected_mode, new_caption)
        if change is not None:
            payload["caption"] = change
        try:
            inserted = store.enqueue_outbox(delivery_id, payload)
        except (OSError, sqlite3.Error):
            return {"ok": False, "code": "queue_unavailable",
                    "error": "Could not queue the repost. Read telegram_receipt(operation=\"forward\") for this "
                             "request_id before asking again with it."}
        if not inserted:
            # Another call with this request ID queued first: the same repost is answered from it, never twice.
            saved = store.outbox_request_record(delivery_id)
            held = saved[0].get(forwarding.REQUEST_KEY) if saved and isinstance(saved[0], dict) else None
            if not isinstance(held, dict) or any(held.get(key) != request.get(key) for key in _FORWARD_IDENTITY):
                return {"ok": False, "code": "request_id_conflict", "request_id": receipt,
                        "error": "This request ID belongs to a different saved request. Nothing was queued."}
            return with_outcome("forward", _forward_facts(receipt, held), store, ctx, queued=False,
                                account_id=held["account_id"], topic_id=held.get("topic_id"))
        return with_outcome("forward", _forward_facts(receipt, request), store, ctx, queued=True,
                            account_id=request["account_id"], topic_id=topic)

    return telegram_forward


# Each is the delivery_id prefix ``telegram-<operation>:`` its tool queues under.
RECEIPT_OPERATIONS = ("send", "moderate", "operation", "forward")


def _report_account(record: dict[str, Any]) -> str:
    """The bot named by a request or its report, including the key used by an older worker."""
    reporting = record.get("delivery_reporting", record.get("_reporting"))
    return canonical_bot_id(record.get("account_id")) or canonical_bot_id(
        reporting.get("account_id") if isinstance(reporting, dict) else "")


def recorded_account(record: dict[str, Any]) -> str:
    """An unnamed send could retain a held attempt's reporting bot even after another bot sent it."""
    bot = _report_account(record)
    if not bot or record.get("account_id"):
        return bot
    receipt = record.get("provider_receipt") or {}
    sent = (record.get("_sent_media") or record.get("_sent_messages") or record.get("confirmed_messages")
            or receipt.get("message") or receipt.get("messages"))
    for message in sent if isinstance(sent, list) else [sent]:
        sender = message.get("from") if isinstance(message, dict) else None
        if isinstance(sender, dict) and canonical_bot_id(sender.get("id")) not in ("", bot):
            return ""  # Contradictory evidence cannot satisfy an explicit bot lookup.
    return bot


def used_in_other_role(root: pathlib.Path, role: str, account_id: str, delivery_id: str,
                       standalone_account: Callable[[], str]) -> Optional[bool]:
    """Whether this skill's other store holds this ID for the same bot, which had that role before, or for one nobody
    can name. The Host knows a message by its bot and ID, whatever the role, and would refuse a second one's report. A
    row that names no bot is sent by today's separate bot. An unreadable store returns None. Initial queueing proceeds.
    When changing bots, the worker keeps the saved reporting key and retries the check within the usual attempt limit."""
    path = owner_store_path(root) if role == SOURCE_STANDALONE else root / "custody.sqlite3"
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        receipt = CustodyStore.shared(path).delivery_receipt(delivery_id)
        if receipt["state"] == "not_found":
            return False
        bot = _report_account(receipt) or standalone_account()
    except (OSError, sqlite3.Error, ValueError):
        return None
    return not bot or not account_id or bot == account_id


def make_receipt_tool(api: Any):
    def telegram_receipt(ctx=None, *, request_id: str, operation: str = "send", account_id: str = "") -> dict[str, Any]:
        if operation not in RECEIPT_OPERATIONS:
            return {"ok": False, "error": "operation must be send, moderate, operation or forward"}
        root = pathlib.Path(api.get_state_dir())
        delivery_id = f"telegram-{operation}:{str(request_id).strip()}"
        standalone_store = root / "custody.sqlite3"
        raw_account = str(account_id or "").strip() if account_id is not None else ""
        if not raw_account:
            owner_turn = _owner_turn(root, ctx)
            if owner_turn is None:
                return {"ok": False, "code": "receipt_source_unavailable",
                        "error": "Could not verify this Telegram turn's bot. Pass the known account_id."}
            if owner_turn:
                # A retained turn in this store knows its own bot, even if the same request_id exists in B.
                account = _turn_account_id(ctx)
                receipt = CustodyStore.shared(owner_store_path(root)).delivery_receipt(delivery_id)
                return receipt if account and recorded_account(receipt) == account else {"state": "not_found"}
            # Ordinary lookups keep the legacy standalone default, also for rows that named no bot.
            receipt = CustodyStore.shared(standalone_store).delivery_receipt(delivery_id)
            if receipt.get("state") == "not_found" and owner_store_exists(root):
                receipt = CustodyStore.shared(owner_store_path(root)).delivery_receipt(delivery_id)
            return receipt
        req = canonical_bot_id(raw_account)
        if not req:
            return {"ok": False, "code": "invalid_account_id", "error": "account_id must be a positive numeric Telegram bot id"}

        # The exact receipt must identify the bot; current roles cannot disambiguate historical rows.
        matches = []
        try:
            for path in (standalone_store, owner_store_path(root)):
                if path.is_file():
                    receipt = CustodyStore.shared(path).delivery_receipt(delivery_id)
                    if recorded_account(receipt) == req:
                        matches.append(receipt)
        except (OSError, sqlite3.Error, ValueError):
            return {"ok": False, "code": "receipt_source_unavailable",
                    "error": "Could not verify the source of this receipt. Try reading it again when the delivery history is available."}
        if len(matches) > 1:
            return {"ok": False, "code": "receipt_source_ambiguous",
                    "error": "This account and request ID match receipts in both Telegram roles. No receipt was selected."}
        return matches[0] if matches else {"state": "not_found"}

    return telegram_receipt


def _reaction_values_or_refuse(reaction: Any) -> list[dict[str, Any]]:
    """Telegram's own limits for a bot's reaction; which emoji a chat allows stays Telegram's answer."""
    if not isinstance(reaction, list) or any(not isinstance(item, dict) for item in reaction):
        raise ValueError("reaction must be a list of Telegram reaction objects")
    if len(reaction) > 1:
        raise ValueError("a Telegram bot can set at most one reaction per message; [] removes it")
    for item in reaction:
        if item.get("type") == "paid":
            raise ValueError("Telegram does not let bots set paid reactions")
        if not (item.get("type") == "emoji" and item.get("emoji")) and not (
                item.get("type") == "custom_emoji" and item.get("custom_emoji_id")):
            raise ValueError("a reaction is {type: emoji, emoji} or {type: custom_emoji, custom_emoji_id}")
    return [dict(item) for item in reaction]


def _reaction_conversation(known: dict[str, Any], chat_id: str, message_id: int,
                           topic_id: int | None) -> tuple[str, str]:
    """(topic, target resolution), or a refusal that says exactly what is missing.

    The guard saw ``topic_id`` as given, so a forum reaction without its topic would have been
    allowed by the whole chat's permission instead of that topic's. Explicit topics are only
    checked here and stay local. A positive chat id is a private chat, one conversation unless
    its retained messages have shown topics; since a private chat's records cannot show that it
    has none, an explicit topic there stays possible and unproven.
    """
    given = str(topic_id) if topic_id is not None else ""
    private = not chat_id.startswith("-")
    if known.get("unconfirmed"):
        # No record can be read as this bot's, including those that would prove a private chat's conversation.
        if given or private:
            return given, "unresolved"
        raise ValueError(f"forum_topic_unknown: this bot's identity is unconfirmed for the current token, so its "
                         f"records of chat {chat_id} cannot be read and the topic of message {message_id} is unknown; "
                         "pass the topic_id from the event if you have it, or retry once the transport status shows "
                         "the bot. Not sent.")
    if known["retained"]:
        if given != known["topic_id"]:
            where = f"topic {known['topic_id']}" if known["topic_id"] else "this chat's General conversation"
            raise ValueError(f"forum_topic_mismatch: message {message_id} is in {where}; "
                             f"pass topic_id={known['topic_id'] or 'nothing'}")
        return given, "resolved"
    if known["forum"] == 0 or (known["forum"] is None and private):
        if given and not private:
            raise ValueError("this chat has no topics; omit topic_id")
        return given, "unresolved" if given else "resolved"
    if not given:
        what = ("has shown topics and message" if private else "is a forum and message" if known["forum"] == 1
                else "may be a forum (not observed yet) and message")
        raise ValueError(f"forum_topic_unknown: chat {chat_id} {what} {message_id} is not retained here, so its "
                         "topic is unknown; pass the topic_id from the event if you have it. Not sent.")
    return given, "unresolved"


def _owner_bot_cannot_edit_caption() -> SendRefused:
    return SendRefused(
        "owner_bot_cannot_edit_caption",
        "The owner's group-feed bot reaches Telegram through the Host's relay, which offers no editMessageCaption. "
        "Only the separate bot edits a caption, of its own message. Nothing was queued.",
    )


def _caption_before(known: dict[str, Any]) -> dict[str, Any]:
    """What this bot's records show of the caption being replaced, or that they cannot: never guessed."""
    snapshot = known.get("snapshot")
    media = snapshot or known.get("send_media") or {}
    shown: dict[str, Any] = {"previous_media": [str(item.get("kind") or "file") for item in media.get("media") or []]}
    if snapshot is not None and known.get("edits") == "settled":
        shown["previous_caption"] = str(snapshot.get("text") or "")
    else:
        shown["previous_caption_unknown"] = True  # an edit of it is unconfirmed, so the recorded words may be stale
    return shown


def make_operation_tool(
    api: Any,
    confirmed_account: Callable[[], str] = lambda: "",
    *,
    owner_account: Callable[[], str] = lambda: "",
    standalone_configured: Optional[Callable[[], bool]] = None,
    owner_place_binder: Optional[Callable[[str, str, str], dict[str, Any]]] = None,
):
    def caption_edit(
        ctx: Any, *, chat_id: str, message_id: int, request_id: str, account_id: str, text: str, parse_mode: str,
        topic_id: int | None, original_delivery_id: str, clear_caption: Any, markdown: Any,
    ) -> dict[str, Any]:
        """Change or remove the caption of a media message this bot recorded putting into a chat: one outbox row, one
        Telegram call. The caption is rendered and its UTF-16 length checked now, then frozen in the row. Whatever the
        bot's records cannot show to be its own, captioned media (not forwarded) is refused, never tried; nothing falls
        back to a new post."""
        try:
            if parse_mode:
                raise SendRefused("parse_mode_not_for_captions", "A caption is formatted with markdown (true by default; "
                                  "false keeps it literal), not parse_mode. Nothing was queued.")
            if not isinstance(markdown, bool) or not isinstance(clear_caption, bool):
                raise ValueError("markdown and clear_caption must be booleans")
            words = str(text or "")
            if clear_caption and words:
                raise SendRefused("caption_clear_with_text", "clear_caption removes the caption: leave text out, or "
                                  "drop clear_caption to replace it. Nothing was queued.")
            target = str(chat_id).strip()
            if re.fullmatch(r"-?[0-9]+", target) is None:
                raise ValueError("chat_id must be an exact numeric Telegram id")
            message = _positive_id(message_id, "message_id")
            receipt = str(request_id or "").strip()
            if not receipt:
                raise ValueError("request_id is required for a retryable operation")
            local_topic: int | None = _positive_id(topic_id, "topic_id") if topic_id is not None else None
            rendered = {"text": "", "parse_mode": ""} if clear_caption else frozen_caption(words.replace("\x00", ""), markdown)
            blank = None
            if not clear_caption and not has_visible_text(rendered["text"], rendered["parse_mode"]):
                blank = SendRefused("caption_blank", "The rendered caption is blank. To remove it pass clear_caption=true; "
                                    "to replace it give the new caption. Nothing was queued.")
                if not forwarding.caption_visible(rendered["text"], rendered["parse_mode"]).strip():
                    raise blank  # Always invalid, even before the visibility check.
            root = pathlib.Path(api.get_state_dir())
            turn = turn_target(root, ctx, target, message_id=message)
            try:
                source = resolve_tool_source(
                    root, account_id=account_id, ctx=ctx, standalone_account=confirmed_account,
                    owner_account=owner_account, standalone_configured=standalone_configured, turn=turn)
            except SendRefused as refusal:
                if turn is not None and turn.source == SOURCE_OWNER_BOT and refusal.code in (
                        "account_id_required", "turn_account_mismatch"):
                    raise _owner_bot_cannot_edit_caption() from None
                if refusal.code == "account_id_required":
                    separate = canonical_bot_id(confirmed_account())
                    if not separate:
                        if not standalone_configured or not standalone_configured():
                            raise _owner_bot_cannot_edit_caption() from None
                        raise SendRefused("bot_unconfirmed", "The separate bot must first confirm its identity. "
                                          "Nothing was queued.") from None
                    raise SendRefused("account_id_required", f"Caption edits use the separate bot. Pass "
                                      f"account_id='{separate}' if it sent the post. Nothing was queued.") from None
                raise
            if source.source == SOURCE_OWNER_BOT:
                raise _owner_bot_cannot_edit_caption()
            account = source.account_id
            if not account:
                raise SendRefused("bot_unconfirmed", "The separate bot is not running or has not confirmed its identity "
                                  "with Telegram yet, so its records of the message cannot be read. Nothing was queued; "
                                  "try again once it is running.")
            parameters: dict[str, Any] = {"chat_id": target, "message_id": message, "caption": rendered["text"]}
            if rendered["parse_mode"]:
                parameters["parse_mode"] = rendered["parse_mode"]
            delivery_id = f"telegram-operation:{receipt}"
            original = str(original_delivery_id or "")
            given_topic = str(local_topic or "")
            if str(account_id or "").strip() != account:
                retry = {"method": "editMessageCaption", "chat_id": target, "message_id": message, "account_id": account,
                         **({"topic_id": local_topic} if local_topic else {}), "request_id": receipt,
                         **({"original_delivery_id": original_delivery_id} if original_delivery_id else {}),
                         **({"clear_caption": True} if clear_caption else {"text": words, "markdown": markdown})}
                return {"ok": False, "status": "needs_arguments", "code": "canonical_account_required",
                        "account_id": account, "retry_arguments": retry,
                        "message": "Retry with the bot named here, so the Host checks that exact place. Nothing was queued."}
            store = CustodyStore.shared(source.store_path)
            try:
                saved = store.outbox_request_record(delivery_id)
                if saved is None and blank:
                    return blank.answer()
                known = store.caption_edit_target(account, target, message,
                                                  original_delivery_id=original) if saved is None else None
            except (OSError, sqlite3.Error, ValueError):
                raise SendRefused("source_records_unavailable", "Could not read this bot's records of the message. "
                                  "Nothing was queued; try again.") from None
            result = {"ok": True, "request_id": receipt, "method": "editMessageCaption",
                      "chat_id": target, "message_id": message, "account_id": account}

            def replay(held: Any) -> dict[str, Any]:
                if (not isinstance(held, dict) or held.get("method") != "editMessageCaption"
                        or held.get("account_id") != account
                        or str(held.get("topic_id") or "") != given_topic or held.get("parameters") != parameters
                        or held.get("text") != words
                        or str(held.get("original_delivery_id") or "") != original):
                    raise SendRefused("request_id_conflict", "This request ID belongs to a different saved request. "
                                      "Nothing was queued; use its exact arguments or a new request_id.", request_id=receipt)
                return {**result, "state": "already_queued", **(held.get("_caption_before") or {})}

            if saved is not None:
                return replay(saved[0])
            assert known is not None
            if not known["retained"]:
                raise SendRefused("message_not_recorded", "This bot has no record of the message. Nothing was queued.")
            # Read no caption for a different topic than the one the Host just checked.
            held_topic, _ = _reaction_conversation(known, target, message, local_topic)
            refusal = forwarding.caption_target_refusal(known)
            if refusal:
                code, reason = refusal
                raise SendRefused(code, f"{reason} Nothing was queued.")
            if original and not known.get("send_media"):
                raise SendRefused("original_delivery_mismatch", "The supplied delivery is not the ordinary send of "
                                  "this bot's exact media message and topic. Nothing was queued.")
            if known["edits"] == "changing":
                raise SendRefused("edit_pending", "An earlier edit of this message is still queued or being sent. Read "
                                  "its telegram_receipt, then ask again. Nothing was queued.")
            place_binding = turn_place_or_bind(source, turn, target, topic_id=held_topic)
            answered = answered_event(ctx, target)
            before = _caption_before(known)
            payload: dict[str, Any] = {
                "kind": "operation", "chat_id": target, "method": "editMessageCaption", "parameters": parameters,
                "text": words, "account_id": account, "_caption_before": before,
                "_caption_revision": forwarding.revision(account, target, message, held_topic,
                                                         known["snapshot"] or known["send_media"]),
                "_caption_edit_state": known["edits"],
                "_reporting": {"version": -1, "origin": tool_origin(ctx), "account_id": account},
            }
            mark_answered(payload, answered)
            if place_binding is not None:
                payload["_place_binding"] = place_binding
            if original:
                payload["original_delivery_id"] = original
            if held_topic:
                payload["topic_id"] = int(held_topic)
            if store.enqueue_outbox(delivery_id, payload):
                return {**result, "state": "queued", **before}
            # Another writer won the ID between our read and insert. Repeat the same identity check, not the edit.
            saved = store.outbox_request_record(delivery_id)
            return replay(saved[0] if saved else {})
        except SendRefused as refusal:
            return refusal.answer()
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    def telegram_operation(
        ctx: Any = None,
        *, method: str, chat_id: str, message_id: int, request_id: str,
        account_id: str = "",
        text: str = "", parse_mode: str = "", topic_id: int | None = None,
        reaction: list[dict[str, Any]] | None = None, is_big: bool = False,
        original_delivery_id: str = "", clear_caption: bool = False, markdown: bool = True,
    ) -> dict[str, Any]:
        if method == "editMessageCaption":
            return caption_edit(
                ctx, chat_id=chat_id, message_id=message_id, request_id=request_id, account_id=account_id,
                text=text, parse_mode=parse_mode, topic_id=topic_id, original_delivery_id=original_delivery_id,
                clear_caption=clear_caption, markdown=markdown)
        if clear_caption:
            return {"ok": False, "code": "clear_caption_requires_caption_edit",
                    "error": "clear_caption is only for editMessageCaption. Nothing was queued."}
        try:
            root = pathlib.Path(api.get_state_dir())
            # Actions on the turn's own message keep its bot and connection. An edit of another message is bound now.
            turn = turn_target(root, ctx, chat_id, message_id=message_id)
            source = resolve_tool_source(
                root,
                account_id=account_id,
                ctx=ctx,
                standalone_account=confirmed_account,
                owner_account=owner_account,
                standalone_configured=standalone_configured,
                turn=turn,
            )
            if method not in {"editMessageText", "setMessageReaction"}:
                raise ValueError("unsupported Telegram operation")
            target = str(chat_id).strip()
            if re.fullmatch(r"-?[0-9]+", target) is None:
                raise ValueError("chat_id must be an exact numeric Telegram id")
            enforce_source_chat_policy(source, target)
            message = _positive_id(message_id, "message_id")
            receipt = str(request_id or "").strip()
            if not receipt:
                raise ValueError("request_id is required for a retryable operation")
            parameters: dict[str, Any] = {"chat_id": target, "message_id": message}
            local_topic_id: Any = _positive_id(topic_id, "topic_id") if topic_id is not None else None
            store = CustodyStore.shared(source.store_path, owner_bot=source.source == SOURCE_OWNER_BOT)
            reaction_target, album = None, ""
            if method == "editMessageText":
                if not str(text or "").strip():
                    raise ValueError("text is required for editMessageText")
                parameters["text"] = str(text)
                if parse_mode:
                    parameters["parse_mode"] = str(parse_mode)
                if source.source == SOURCE_OWNER_BOT:
                    # The owner's bot edits a known message under the place of the topic it is in, never another's.
                    known = store.reaction_target(source.account_id, target, message)
                    if known.get("retained"):
                        held_topic = str(known.get("topic_id") or "")
                        if local_topic_id is not None and str(local_topic_id) != held_topic:
                            where = f"topic {held_topic}" if held_topic else "this chat's General conversation"
                            raise ValueError(f"forum_topic_mismatch: message {message} is in {where}; "
                                             f"pass topic_id={held_topic or 'nothing'}")
                        local_topic_id = held_topic or None
            else:
                parameters["reaction"] = _reaction_values_or_refuse(reaction)
                parameters["is_big"] = bool(is_big)
                account = source.account_id
                known = store.reaction_target(account, target, message) if account else {"unconfirmed": True}
                local_topic_id, resolution = _reaction_conversation(known, target, message, local_topic_id)
                reaction_target = {"message_id": str(message), "resolution": resolution}
                album = known.get("media_group_id", "")
            place_binding = turn_place_or_bind(
                source,
                turn,
                target,
                topic_id=local_topic_id,
                owner_place_binder=owner_place_binder,
            )
            answered = answered_event(ctx, target)
        except SendRefused as refusal:
            return refusal.answer()
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        origin = tool_origin(ctx)
        reporting: dict[str, Any] = {"version": -1, "origin": origin}
        if source.pin_account:
            reporting["account_id"] = source.account_id
        payload = mark_answered({
            "kind": "operation", "chat_id": target, "method": method,
            "parameters": parameters, "text": str(text or ""),
            "_reporting": reporting,
        }, answered)
        if source.pin_account:
            payload["account_id"] = source.account_id
        if place_binding is not None:
            payload["_place_binding"] = place_binding
        if reaction_target:
            payload["_reaction_target"] = reaction_target
        if album:
            payload["_reaction_album"] = album
        if original_delivery_id:
            payload["original_delivery_id"] = str(original_delivery_id)
        if local_topic_id not in (None, ""):
            # Telegram's edit and reaction endpoints address the message directly;
            # keep the known topic only as a local ordering and history fact, never
            # as an unsupported Bot API argument.
            payload["topic_id"] = local_topic_id
        delivery_id = f"telegram-operation:{receipt}"
        inserted = store.enqueue_outbox(delivery_id, payload)
        if not inserted and store.outbox_payload(delivery_id).get("method") == "editMessageCaption":
            return SendRefused("request_id_conflict", "This request ID belongs to a saved caption edit. "
                               "Nothing was queued; use a new request_id.", request_id=receipt).answer()
        return {
            "ok": True,
            "state": "queued" if inserted else "already_queued",
            "request_id": receipt,
            "method": method,
            "chat_id": target,
            "message_id": message,
            **({"account_id": source.account_id} if source.expose_account else {}),
        }

    return telegram_operation


TELEGRAM_REACT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "account_id": ACCOUNT_ID_SCHEMA,
        "action": {"type": "string", "enum": ["set", "clear"],
                   "description": "set puts this bot's one reaction on the message, replacing its earlier one; clear removes it."},
        "chat_id": {"type": "string", "description": "Exact numeric Telegram chat ID."},
        "message_id": {"type": "integer", "description": "Exact provider message ID of the message reacted to."},
        "topic_id": {"type": "integer", "description": "Known forum topic of the target, as in the event. Checked against this topic's place and kept local; never sent to Telegram. A reaction in a forum needs it unless the message is in General."},
        "emoji": {"type": "string", "description": "For set: one emoji Telegram offers for reactions, such as 👍 or 👀."},
        "custom_emoji_id": {"type": "string", "description": "For set, instead of emoji: a custom emoji ID."},
        "is_big": {"type": "boolean", "default": False},
        "request_id": {"type": "string", "description": "Stable operation identity; reuse only for the same logical reaction. Its receipt is telegram_receipt(operation=operation)."},
    },
    "required": ["action", "chat_id", "message_id", "request_id"],
}


def make_react_tool(operation: Any):
    """``telegram_operation(method=setMessageReaction)`` with set/clear arguments: the same checks, outbox and receipt."""
    def telegram_react(
        ctx: Any = None,
        *, action: str, chat_id: str, message_id: int, request_id: str,
        account_id: str = "",
        topic_id: int | None = None, emoji: str = "", custom_emoji_id: str = "", is_big: bool = False,
    ) -> dict[str, Any]:
        emoji, custom = str(emoji or "").strip(), str(custom_emoji_id or "").strip()
        if action == "set":
            if bool(emoji) == bool(custom):
                return {"ok": False, "error": "set takes exactly one of emoji or custom_emoji_id"}
            reaction = [{"type": "emoji", "emoji": emoji} if emoji else {"type": "custom_emoji", "custom_emoji_id": custom}]
        elif action == "clear":
            if emoji or custom:
                return {"ok": False, "error": "clear removes this bot's reaction; omit emoji and custom_emoji_id"}
            reaction = []
        else:
            return {"ok": False, "error": "action must be set or clear"}
        kwargs: dict[str, Any] = {
            "method": "setMessageReaction",
            "chat_id": chat_id,
            "message_id": message_id,
            "request_id": request_id,
            "topic_id": topic_id,
            "reaction": reaction,
            "is_big": is_big,
        }
        if account_id:
            kwargs["account_id"] = account_id
        return operation(ctx, **kwargs)

    return telegram_react
