"""The people Ouroboros itself stopped hearing in their private chat with the separate bot.

Only Ouroboros decides it, in the turn that private chat woke (hearing.py); nothing here judges, and no count ever
decides anything. One row is one decision and stays as its record. While it holds, an update of that chat is dropped in
the commit that would have stored it (custody.commit_update): nothing of it is kept, fetched or handed over, only how
many came and when the last one did. Nothing goes out to that chat either (runtime._answers_allowed).

A chat is a bot's account and the private chat's ID, which is the person's own user ID, with all its topics. The same
person in a group, and everybody else, are other addresses. Every function takes the caller's open connection, so a
decision, its check, the rows it closes and the line owed to Main share one transaction.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from .senders import edited_message

TABLE = """
CREATE TABLE IF NOT EXISTS unheard(
    decision_id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    name TEXT NOT NULL,
    username TEXT NOT NULL,
    reason TEXT NOT NULL,
    since REAL NOT NULL,
    until REAL,
    ended_at REAL,
    ended_by TEXT NOT NULL DEFAULT '',
    dropped INTEGER NOT NULL DEFAULT 0,
    dropped_at REAL,
    line TEXT NOT NULL,
    line_at REAL,
    line_due REAL NOT NULL DEFAULT 0,
    line_tries INTEGER NOT NULL DEFAULT 0,
    line_error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS unheard_chat ON unheard(account_id, chat_id)"""

# On a row that would have gone to such a chat.
NOT_HEARD = ("Not sent: Ouroboros stopped hearing this person, and nothing goes to them until they are heard again "
             "(telegram_hear_again, or the connector's Settings).")
# What this connector takes from a private chat (api.py allowed_updates): what the person wrote or marked, which counts,
# and that they opened or blocked the bot, which does not.
_CONTENT = ("message", "edited_message", "message_reaction", "message_reaction_count")
_KINDS = (*_CONTENT, "my_chat_member")
_HOLDS = "ended_at IS NULL AND (until IS NULL OR until>:now)"
_HERE = "account_id=:account AND chat_id=:chat"
# Until Main has the line: a minute, then twice as long each time, at most six hours; or never again.
_LINE_PAUSE, _LINE_PAUSE_MAX, _NEVER = 60.0, 6 * 3600.0, 1e18


class PrivateUpdate(NamedTuple):
    """Where an update of a private chat belongs, and nothing of what it says."""

    account: str
    chat: str
    counts: bool
    edited: Optional[Tuple[Any, ...]]  # the message it edits, as custody._forget_message takes it


def private_update(update: Dict[str, Any], account: str) -> Optional[PrivateUpdate]:
    for kind in _KINDS:
        item = update.get(kind)
        if isinstance(item, dict):
            chat = item.get("chat")
            if not isinstance(chat, dict) or chat.get("type") != "private" or type(chat.get("id")) is not int:
                return None
            edited = edited_message(update)
            return PrivateUpdate(account, str(chat["id"]), kind in _CONTENT, (account, *edited) if edited else None)
    return None


def dropped(conn: sqlite3.Connection, update: PrivateUpdate, now: float) -> bool:
    """Whether this update's person is not heard now; then it is counted here and the caller stores nothing of it."""
    return conn.execute(
        f"UPDATE unheard SET dropped=dropped+:one, dropped_at=CASE WHEN :one THEN :now ELSE dropped_at END "
        f"WHERE {_HERE} AND {_HOLDS}",
        {"account": update.account, "chat": update.chat, "now": now, "one": int(update.counts)}).rowcount > 0


def decision(conn: sqlite3.Connection, decision_id: int) -> Dict[str, Any]:
    return dict(conn.execute("SELECT * FROM unheard WHERE decision_id=?", (decision_id,)).fetchone())


def current(conn: sqlite3.Connection, now: float, account: Optional[str] = None,
            chat: Optional[str] = None) -> List[Dict[str, Any]]:
    """The decisions that hold now, newest first: all of them, or one chat's."""
    where = _HOLDS if chat is None else f"{_HERE} AND {_HOLDS}"
    return [dict(row) for row in conn.execute(
        f"SELECT * FROM unheard WHERE {where} ORDER BY decision_id DESC",
        {"account": account, "chat": chat, "now": now})]


def people(conn: sqlite3.Connection, now: float) -> int:
    return int(conn.execute(f"SELECT COUNT(DISTINCT chat_id) FROM unheard WHERE {_HOLDS}", {"now": now}).fetchone()[0])


def ended(conn: sqlite3.Connection, now: float, limit: int) -> List[Dict[str, Any]]:
    """The newest decisions that hold no more: somebody ended them, or their term is over."""
    return [dict(row) for row in conn.execute(
        f"SELECT * FROM unheard WHERE NOT ({_HOLDS}) ORDER BY decision_id DESC LIMIT :limit",
        {"now": now, "limit": limit})]


def withheld(conn: sqlite3.Connection, account: str, chat: str, delivery_id: str, now: float) -> bool:
    """Whether nothing may go out to this chat now, or not this row of the outbox: what was queued before the person was
    heard again stays unsent."""
    return conn.execute(f"SELECT 1 FROM unheard WHERE {_HERE} AND (({_HOLDS}) OR IFNULL(ended_at, until)>("
                        "SELECT created_at FROM outbox WHERE delivery_id=:row)) LIMIT 1",
                        {"account": account, "chat": chat, "now": now, "row": delivery_id}).fetchone() is not None


def owner_returned(conn: sqlite3.Connection, account: str, chat: str) -> Optional[float]:
    """When the owner brought this person back, if that is how their last decision ended."""
    row = conn.execute(f"SELECT ended_by, ended_at FROM unheard WHERE {_HERE} ORDER BY decision_id DESC LIMIT 1",
                       {"account": account, "chat": chat}).fetchone()
    return row["ended_at"] if row is not None and row["ended_by"] == "owner" else None


def stop(conn: sqlite3.Connection, *, account: str, chat: str, source_event_id: str, name: str, username: str,
         reason: str, line: str, until: Optional[float], now: float) -> int:
    return int(conn.execute(
        "INSERT INTO unheard(account_id, chat_id, source_event_id, name, username, reason, line, since, until) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (account, chat, source_event_id, name, username, reason, line, now, until)).lastrowid)


def end(conn: sqlite3.Connection, account: Optional[str], chat: str, by: str, now: float) -> List[Dict[str, Any]]:
    """Hear this person again: what holds for the chat ends now, with this bot or (``None``) with any. What ended."""
    held = [row for row in current(conn, now) if row["chat_id"] == chat and account in (None, row["account_id"])]
    for row in held:
        conn.execute("UPDATE unheard SET ended_at=?, ended_by=? WHERE decision_id=?", (now, by, row["decision_id"]))
    return held


def owed_line(conn: sqlite3.Connection, now: float) -> Optional[Dict[str, Any]]:
    """The oldest line Main does not have yet and may be tried now. An owner who brought the person back knows already."""
    row = conn.execute("SELECT * FROM unheard WHERE line_at IS NULL AND ended_by<>'owner' AND line_due<=? "
                       "ORDER BY line_due, decision_id LIMIT 1", (now,)).fetchone()
    return dict(row) if row is not None else None


def line_state(row: Dict[str, Any]) -> str:
    """What became of a decision's line to Main, for a reader."""
    if row["line_at"] is not None:
        return "written"
    return f"not written{'' if row['line_due'] >= _NEVER else ' yet'}: {row['line_error'] or 'Main has not answered'}"


def line_tried(conn: sqlite3.Connection, decision_id: int, error: str, final: bool, now: float) -> None:
    """Main has the line (no ``error``), or why it has not, and when to try again (``final``: it is not tried again)."""
    if not error:
        conn.execute("UPDATE unheard SET line_at=?, line_error='' WHERE decision_id=?", (now, decision_id))
        return
    conn.execute("UPDATE unheard SET line_error=?, line_tries=line_tries+1, "
                 "line_due=?+MIN(?, ?*(1<<MIN(line_tries, 10))) WHERE decision_id=?",
                 (error[:300], _NEVER if final else now, _LINE_PAUSE_MAX, _LINE_PAUSE, decision_id))
