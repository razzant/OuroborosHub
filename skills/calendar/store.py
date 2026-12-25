"""SQLite store for the calendar skill (schema v1, plan 0.2 §1.4).

One file in the skill state dir is shared by the per-call child and the
companion; WAL + busy_timeout + short transactions keep them out of each
other's way, and intent leases (not a lock manager) coordinate one external
operation between them.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Union

from model import (
    DEFAULT_LOCAL_CALENDAR_ID, DEFAULT_LOCAL_CALENDAR_NAME, INTENT_DONE, INTENT_PENDING, LOCAL_ACCOUNT_ID, PROVIDER_LOCAL, CALDAV_PROVIDERS, DAV_REPLACED, has_recurrence, iso_utc, new_id, now_utc, parse_stored,
)

SCHEMA_VERSION = 1
DB_FILENAME = "calendar.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, provider TEXT NOT NULL, alias TEXT NOT NULL DEFAULT '', login TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok', last_sync TEXT, last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calendars (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, provider TEXT NOT NULL,
    external_id TEXT NOT NULL DEFAULT '', href TEXT NOT NULL DEFAULT '', name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', tz TEXT NOT NULL DEFAULT '',
    writable INTEGER NOT NULL DEFAULT 1, access_role TEXT NOT NULL DEFAULT 'owner',
    role_visible INTEGER NOT NULL DEFAULT 1, role_busy INTEGER NOT NULL DEFAULT 1, role_publish INTEGER NOT NULL DEFAULT 0,
    publish_mode TEXT NOT NULL DEFAULT 'full', sort_order INTEGER NOT NULL DEFAULT 0, is_default INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, calendar_id TEXT NOT NULL, uid TEXT NOT NULL DEFAULT '', external_id TEXT NOT NULL DEFAULT '',
    href TEXT NOT NULL DEFAULT '', etag TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL DEFAULT 'shown', availability TEXT NOT NULL DEFAULT 'busy', is_primary INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '',
    start_utc TEXT NOT NULL, end_utc TEXT NOT NULL, tz TEXT NOT NULL DEFAULT '', time_kind TEXT NOT NULL DEFAULT '', all_day INTEGER NOT NULL DEFAULT 0,
    rrule TEXT NOT NULL DEFAULT '', rdates TEXT NOT NULL DEFAULT '', exdates TEXT NOT NULL DEFAULT '',
    recurrence_id TEXT NOT NULL DEFAULT '', master_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'confirmed', organizer TEXT NOT NULL DEFAULT '', attendees_json TEXT NOT NULL DEFAULT '[]',
    my_response TEXT NOT NULL DEFAULT '', reminders_json TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL DEFAULT 'local', link_group_id TEXT NOT NULL DEFAULT '', link_state TEXT NOT NULL DEFAULT 'following', sync_state TEXT NOT NULL DEFAULT 'synced',
    raw_payload TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT,
    kept_master TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_events_window ON events(calendar_id, start_utc, end_utc);
CREATE INDEX IF NOT EXISTS idx_events_uid ON events(uid);
CREATE INDEX IF NOT EXISTS idx_events_link ON events(link_group_id);
CREATE INDEX IF NOT EXISTS idx_events_master ON events(master_id);
CREATE TABLE IF NOT EXISTS intents (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, account_id TEXT NOT NULL, calendar_id TEXT NOT NULL, event_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'this', payload_json TEXT NOT NULL DEFAULT '{}', expected_etag TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT,
    lease_until TEXT, lease_owner TEXT NOT NULL DEFAULT '', result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_intents_state ON intents(state, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_intents_event ON intents(event_id);
CREATE INDEX IF NOT EXISTS idx_intents_kind ON intents(kind, created_at);
CREATE TABLE IF NOT EXISTS reminders (
    id TEXT PRIMARY KEY, event_id TEXT NOT NULL, occurrence_start_utc TEXT NOT NULL,
    recurrence_id TEXT NOT NULL DEFAULT '', offset_min INTEGER NOT NULL,
    fire_at_utc TEXT NOT NULL, notice_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL DEFAULT 'scheduled',
    sent_at TEXT, detail TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_reminders_fire ON reminders(state, fire_at_utc);
CREATE INDEX IF NOT EXISTS idx_reminders_event ON reminders(event_id, occurrence_start_utc, offset_min);
CREATE TABLE IF NOT EXISTS sync_state (
    calendar_id TEXT PRIMARY KEY, cursor TEXT NOT NULL DEFAULT '', cursor_kind TEXT NOT NULL DEFAULT '',
    window_start TEXT, window_end TEXT, last_ok_at TEXT, last_error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
"""

EVENT_COLUMNS = (
    "id", "calendar_id", "uid", "external_id", "href", "etag", "visibility", "availability", "is_primary", "title",
    "description", "location", "start_utc", "end_utc", "tz", "time_kind", "all_day", "rrule", "rdates", "exdates", "recurrence_id",
    "master_id", "status", "organizer", "attendees_json", "my_response", "reminders_json", "origin", "link_group_id",
    "link_state", "sync_state", "raw_payload", "created_at", "updated_at", "deleted_at", "kept_master",
)


def _ts() -> str:
    return iso_utc(now_utc())


def require_intent(payload, predecessor):
    """Keep a second prerequisite without replacing the first (e.g. a pending birth)."""
    first = payload.setdefault('after_intent_id', predecessor)
    if first != predecessor and predecessor not in payload.get('prior_intent_ids', []):
        payload['prior_intent_ids'] = [*payload.get('prior_intent_ids', []), predecessor]


def moves_occurrence_address(payload):
    desired = payload.get('desired') or {}
    if desired.get('master_id'):
        old = payload.get('previous_recurrence_id')
        return bool(payload.get('relocated_from_master') or old and old != desired.get('recurrence_id'))
    return any(row['id'] == desired.get('id') and has_recurrence(row) and row['start_utc'] != desired.get('start_utc')
               for row in payload.get('restore_rows', []))


def depends_on_caldav_address(payload, predecessor):
    desired = payload.get('desired') or {}
    resource = payload.get('resource_id')
    if not desired.get('master_id') or resource != desired['master_id'] or resource != predecessor.get('resource_id'):
        return False
    before = predecessor.get('desired') or {}
    return moves_occurrence_address(predecessor) and (not before.get('master_id') or
            desired['recurrence_id'] in (before.get('recurrence_id'), predecessor.get('previous_recurrence_id')))


class Store:
    def __init__(self, state_dir: str):
        os.makedirs(state_dir, exist_ok=True)
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, DB_FILENAME)
        self._transaction_connection = None
        self._init()

    # ── connection / schema ─────────────────────────────────────────

    @contextmanager
    def _conn(self):
        if self._transaction_connection is not None:
            yield self._transaction_connection
            return
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_conn(self):
        """Join a bound command transaction, or own one short write transaction."""
        with self._conn() as c:
            if self._transaction_connection is None:
                c.execute('BEGIN IMMEDIATE')
            yield c

    @contextmanager
    def transaction(self):
        """An explicit local-only view: helpers share its connection, not this Store.

        The caller stages a whole command and exits before contacting providers.
        Other threads/processes using the ordinary Store keep independent connections.
        """
        with self._write_conn() as c:
            local = object.__new__(Store)
            local.state_dir, local.path = self.state_dir, self.path
            local._transaction_connection = c
            yield local

    @contextmanager
    def read_snapshot(self):
        """Keep all reads of one calendar projection on one SQLite snapshot."""
        if self._transaction_connection is not None:
            yield self
            return
        with self._conn() as c:
            c.execute('PRAGMA query_only=ON')
            c.execute('BEGIN')
            local = object.__new__(Store)
            local.state_dir, local.path = self.state_dir, self.path
            local._transaction_connection = c
            yield local

    @classmethod
    @contextmanager
    def read_cache(cls, state_dir):
        """A tool probe reads the existing cache without bootstrapping/migrating it."""
        path = Path(state_dir).absolute() / DB_FILENAME
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN')
            local = object.__new__(cls)
            local.state_dir, local.path = state_dir, str(path)
            local._transaction_connection = conn
            yield local

    def _init(self) -> None:
        with self._conn() as c:
            legacy = self._is_prototype_schema(c)
            if legacy:
                self._migrate_prototype(c)
            c.executescript(_SCHEMA)
            if 'description' not in {r[1] for r in c.execute('PRAGMA table_info(calendars)')}:
                c.execute("ALTER TABLE calendars ADD COLUMN description TEXT NOT NULL DEFAULT ''")
            event_columns = {r[1] for r in c.execute('PRAGMA table_info(events)')}
            if 'link_state' not in event_columns:
                c.execute("ALTER TABLE events ADD COLUMN link_state TEXT NOT NULL DEFAULT 'following'")
            if 'kept_master' not in event_columns:
                # A Google date received without its series, once that series is stored here: its series' local ID.
                c.execute("ALTER TABLE events ADD COLUMN kept_master TEXT NOT NULL DEFAULT ''")
            if 'time_kind' not in event_columns:
                # Unknown legacy parsing provenance never licenses rewriting anchors or queued work.
                c.execute("ALTER TABLE events ADD COLUMN time_kind TEXT NOT NULL DEFAULT ''")
            # Every stored copy of one provider ID, and the dates bound to a series, without a scan of all events.
            c.execute("CREATE INDEX IF NOT EXISTS idx_events_external ON events(calendar_id, external_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_events_kept ON events(kept_master)")
            cols = {r[1] for r in c.execute("PRAGMA table_info(reminders)").fetchall()}
            if "attempts" not in cols:
                c.execute("ALTER TABLE reminders ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "recurrence_id" not in cols:
                c.execute("ALTER TABLE reminders ADD COLUMN recurrence_id TEXT NOT NULL DEFAULT ''")
            row = c.execute("SELECT version FROM schema_version").fetchone()
            if row is None:
                c.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
            self._ensure_local(c)
            if legacy:
                self._import_prototype_rows(c)

    @staticmethod
    def _is_prototype_schema(c: sqlite3.Connection) -> bool:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "schema_version" in tables or "events" not in tables:
            return False
        cols = {r[1] for r in c.execute("PRAGMA table_info(events)").fetchall()}
        return "remind_min" in cols and "start_utc" not in cols

    def _migrate_prototype(self, c: sqlite3.Connection) -> None:
        """Keep the owner's prototype data: back the file up, park old tables as legacy_*."""
        backup_dir = os.path.join(self.state_dir, "backup")
        os.makedirs(backup_dir, exist_ok=True)
        stamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
        try:
            shutil.copy2(self.path, os.path.join(backup_dir, f"calendar-prototype-{stamp}.sqlite3"))
        except OSError:
            pass
        for table in ("events", "calendars", "meta"):
            exists = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if exists:
                c.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
        for idx in ("idx_events_start",):
            c.execute(f"DROP INDEX IF EXISTS {idx}")

    def _import_prototype_rows(self, c: sqlite3.Connection) -> None:
        """Local prototype events become events of the default local calendar.

        The Yandex cache is NOT imported: external events stay the provider's
        and are re-read after the account is connected again.
        """
        try:
            rows = c.execute("SELECT * FROM legacy_events WHERE source = 'local'").fetchall()
        except sqlite3.DatabaseError:
            return
        ts = _ts()
        for r in rows:
            r = dict(r)
            try:
                start = datetime.fromisoformat(str(r.get("start")))
                end = datetime.fromisoformat(str(r.get("end")))
            except ValueError:
                continue
            reminders = [int(r["remind_min"])] if int(r.get("remind_min") or 0) > 0 else []
            c.execute(
                "INSERT OR IGNORE INTO events (id, calendar_id, uid, title, description, location, start_utc, end_utc, tz, all_day,"
                " reminders_json, origin, raw_payload, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'local', '', ?, ?)",
                (
                    str(r.get("id") or new_id("evt")), DEFAULT_LOCAL_CALENDAR_ID, str(r.get("uid") or ""),
                    str(r.get("title") or ""), str(r.get("description") or ""), str(r.get("location") or ""),
                    iso_utc(start), iso_utc(end), "", 1 if r.get("all_day") else 0, json.dumps(reminders),
                    str(r.get("created") or ts), str(r.get("updated") or ts),
                ),
            )
        c.execute("INSERT OR REPLACE INTO settings (key, value_json) VALUES ('migrated_from_prototype', ?)", (json.dumps(ts),))

    def _ensure_local(self, c: sqlite3.Connection) -> None:
        ts = _ts()
        c.execute(
            "INSERT OR IGNORE INTO accounts (id, provider, alias, login, status, created_at, updated_at) VALUES (?, 'local', 'Уроборос', '', 'ok', ?, ?)",
            (LOCAL_ACCOUNT_ID, ts, ts),
        )
        c.execute(
            "INSERT OR IGNORE INTO calendars (id, account_id, provider, external_id, name, writable, role_visible, role_busy, role_publish, is_default, updated_at)"
            " VALUES (?, ?, 'local', 'personal', ?, 1, 1, 1, 0, 1, ?)",
            (DEFAULT_LOCAL_CALENDAR_ID, LOCAL_ACCOUNT_ID, DEFAULT_LOCAL_CALENDAR_NAME, ts),
        )

    # ── settings ────────────────────────────────────────────────────

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._conn() as c:
            row = c.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except ValueError:
            return default

    def delete_setting(self, key: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM settings WHERE key = ?", (key,))

    def pop_setting(self, key: str):
        """Consume an issued OAuth transaction once, before any provider request."""
        with self._write_conn() as c:
            row = c.execute('SELECT value_json FROM settings WHERE key=?', (key,)).fetchone()
            c.execute('DELETE FROM settings WHERE key=?', (key,))
        return json.loads(row[0]) if row else None

    def set_setting(self, key: str, value: Any) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO settings (key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                      (key, json.dumps(value, ensure_ascii=False)))

    def all_settings(self) -> Dict[str, Any]:
        with self._conn() as c:
            rows = c.execute("SELECT key, value_json FROM settings").fetchall()
        out: Dict[str, Any] = {}
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value_json"])
            except ValueError:
                pass
        return out

    # ── accounts / calendars ────────────────────────────────────────

    def upsert_account(self, account: Dict[str, Any]) -> None:
        ts = _ts()
        with self._conn() as c:
            c.execute(
                "INSERT INTO accounts (id, provider, alias, login, status, last_sync, last_error, created_at, updated_at)"
                " VALUES (:id, :provider, :alias, :login, :status, :last_sync, :last_error, :ts, :ts)"
                " ON CONFLICT(id) DO UPDATE SET alias=excluded.alias, login=excluded.login, status=excluded.status, updated_at=excluded.updated_at",
                {"id": account["id"], "provider": account["provider"], "alias": account.get("alias") or "",
                 "login": account.get("login") or "", "status": account.get("status") or "ok",
                 "last_sync": account.get("last_sync"), "last_error": account.get("last_error") or "", "ts": ts},
            )

    def set_account_status(self, account_id: str, status: str, error: str = "", synced: bool = False) -> None:
        with self._conn() as c:
            if synced:
                c.execute("UPDATE accounts SET status=?, last_error=?, last_sync=?, updated_at=? WHERE id=?",
                          (status, error, _ts(), _ts(), account_id))
            else:
                c.execute("UPDATE accounts SET status=?, last_error=?, updated_at=? WHERE id=?", (status, error, _ts(), account_id))

    def list_accounts(self, provider: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._conn() as c:
            if provider:
                rows = c.execute("SELECT * FROM accounts WHERE provider=? ORDER BY id", (provider,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM accounts ORDER BY provider, id").fetchall()
        return [dict(r) for r in rows]

    def get_account(self, account_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        return dict(row) if row else None

    def delete_account(self, account_id: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM reminders WHERE state IN ('scheduled','no_channel') AND event_id IN"
                      " (SELECT e.id FROM events e JOIN calendars c ON c.id=e.calendar_id WHERE c.account_id=?)", (account_id,))
            c.execute("UPDATE calendars SET deleted_at=? WHERE account_id=? AND deleted_at IS NULL", (_ts(), account_id))
            c.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    def upsert_calendar(self, cal: Dict[str, Any], *, restore: bool = False) -> None:
        """Insert a calendar or refresh its provider-owned facts; owner roles are kept.

        A retired calendar stays retired, so an ordinary refresh never revives it. restore=True is for
        a calendar observed by a connected account's discovery; it lifts a disconnect's retirement,
        never a deletion the owner made with cal_manage: that deletion's done receipt decides, not the
        second-precision times of the deletion, disconnect and reconnect. The accounts gate makes a
        late discovery for a disconnected account a no-op either way.
        """
        ts = _ts()
        with self._conn() as c:
            c.execute(
                "INSERT INTO calendars (id, account_id, provider, external_id, href, name, description, tz, writable, access_role,"
                " role_visible, role_busy, role_publish, publish_mode, sort_order, is_default, deleted_at, updated_at)"
                " SELECT :id, :account_id, :provider, :external_id, :href, :name, :description, :tz, :writable, :access_role,"
                " :role_visible, :role_busy, :role_publish, :publish_mode, :sort_order, :is_default, NULL, :ts"
                " WHERE EXISTS (SELECT 1 FROM accounts WHERE id=:account_id)"
                " ON CONFLICT(id) DO UPDATE SET external_id=excluded.external_id, href=excluded.href, name=excluded.name, description=excluded.description,"
                " tz=excluded.tz, writable=excluded.writable, access_role=excluded.access_role,"
                " deleted_at=CASE WHEN :restore AND NOT EXISTS (SELECT 1 FROM intents i WHERE i.kind='calendar' AND i.state='done'"
                " AND i.calendar_id=:id AND json_extract(i.payload_json,'$.request.action')='delete') THEN NULL ELSE deleted_at END,"
                " updated_at=excluded.updated_at",
                {
                    "id": cal["id"], "account_id": cal["account_id"], "provider": cal["provider"],
                    "external_id": cal.get("external_id") or "", "href": cal.get("href") or "", "name": cal.get("name") or cal["id"],
                    'description': cal.get('description') or '',
                    "tz": cal.get("tz") or "", "writable": 1 if cal.get("writable", True) else 0,
                    "access_role": cal.get("access_role") or "owner",
                    "role_visible": 1 if cal.get("role_visible", True) else 0,
                    "role_busy": 1 if cal.get("role_busy", True) else 0,
                    "role_publish": 1 if cal.get("role_publish", False) else 0,
                    "publish_mode": cal.get("publish_mode") or ("full" if cal["provider"] == PROVIDER_LOCAL else "busy"), "sort_order": int(cal.get("sort_order") or 0),
                    "is_default": 1 if cal.get("is_default") else 0, "ts": ts, "restore": 1 if restore else 0,
                },
            )

    def update_calendar(self, calendar_id: str, fields: Dict[str, Any]) -> None:
        allowed = {"name", "description", "role_visible", "role_busy", "role_publish", "publish_mode", "sort_order", "is_default", "tz", "deleted_at"}
        data = {k: v for k, v in fields.items() if k in allowed}
        if not data:
            return
        data["updated_at"] = _ts()
        sets = ", ".join(f"{k}=:{k}" for k in data)
        data["id"] = calendar_id
        with self._conn() as c:
            c.execute(f"UPDATE calendars SET {sets} WHERE id=:id", data)

    def list_calendars(self, include_deleted: bool = False, provider: Optional[str] = None, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        clauses, args = [], []
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        if provider:
            clauses.append("provider=?")
            args.append(provider)
        if account_id:
            clauses.append("account_id=?")
            args.append(account_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._conn() as c:
            rows = c.execute(f"SELECT * FROM calendars{where} ORDER BY provider, sort_order, name", args).fetchall()
        return [dict(r) for r in rows]

    def get_calendar(self, calendar_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM calendars WHERE id=?", (calendar_id,)).fetchone()
        return dict(row) if row else None

    def deleted_calendars(self) -> Set[str]:
        """Calendars whose deletion through cal_manage was confirmed; a disconnect only retires the local row."""
        with self._conn() as c:
            return {row[0] for row in c.execute("SELECT calendar_id FROM intents WHERE kind='calendar' AND state='done'"
                                                " AND json_extract(payload_json,'$.request.action')='delete'")}

    def calendar_connection(self, calendar_id):
        """The current source account record, independent of visibility, auth errors or sync status."""
        with self._conn() as c:
            row = c.execute("SELECT c.id AS calendar_id, a.id AS account_id, a.created_at"
                            " FROM calendars c JOIN accounts a ON a.id=c.account_id"
                            " WHERE c.id=? AND c.deleted_at IS NULL", (calendar_id,)).fetchone()
        return dict(row) if row else None

    def connection_is_current(self, connection):
        return bool(connection) and self.calendar_connection(connection['calendar_id']) == connection

    def default_calendar(self) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM calendars WHERE is_default=1 AND deleted_at IS NULL ORDER BY provider LIMIT 1").fetchone()
            if row is None and c.execute("SELECT 1 FROM calendars WHERE is_default=1 LIMIT 1").fetchone() is None:
                row = c.execute("SELECT * FROM calendars WHERE id=? AND deleted_at IS NULL", (DEFAULT_LOCAL_CALENDAR_ID,)).fetchone()
        return dict(row) if row else None

    # ── events ──────────────────────────────────────────────────────

    def insert_event(self, ev: Dict[str, Any]) -> Dict[str, Any]:
        ts = _ts()
        row = {k: ev.get(k) for k in EVENT_COLUMNS}
        row.setdefault("id", None)
        row["id"] = row["id"] or new_id("evt")
        row["created_at"] = row.get("created_at") or ts
        row["updated_at"] = ts
        for key, default in (("uid", ""), ("external_id", ""), ("href", ""), ("etag", ""), ("visibility", "shown"), ("is_primary", 1),
                             ("availability", "busy"), ("title", ""), ("description", ""), ("location", ""), ("tz", ""), ("time_kind", ""), ("all_day", 0),
                             ("rrule", ""), ("rdates", ""), ("exdates", ""), ("recurrence_id", ""), ("master_id", ""), ("status", "confirmed"),
                             ("organizer", ""), ("attendees_json", "[]"), ("my_response", ""), ("reminders_json", "[]"), ("origin", "local"),
                             ("link_group_id", ""), ("link_state", "following"), ("sync_state", "synced"), ("raw_payload", ""), ("kept_master", "")):
            if row.get(key) is None:
                row[key] = default
        row["all_day"] = 1 if row["all_day"] else 0
        cols = ", ".join(EVENT_COLUMNS)
        marks = ", ".join(f":{k}" for k in EVENT_COLUMNS)
        with self._conn() as c:
            c.execute(f"INSERT OR REPLACE INTO events ({cols}) VALUES ({marks})", row)
        return row

    def update_event(self, event_id: str, fields: Dict[str, Any]) -> None:
        data = {k: v for k, v in fields.items() if k in EVENT_COLUMNS and k != "id"}
        if not data:
            return
        if "all_day" in data:
            data["all_day"] = 1 if data["all_day"] else 0
        data["updated_at"] = _ts()
        sets = ", ".join(
            "sync_state=CASE WHEN sync_state='pending_delete' OR"
            " (SELECT kind FROM intents WHERE event_id=:id AND state!='resolved' ORDER BY rowid DESC LIMIT 1)='delete'"
            " THEN 'pending_delete' ELSE :sync_state END"
            if k == "sync_state" and data[k] == "synced" else f"{k}=:{k}"
            for k in data
        )
        data["id"] = event_id
        with self._conn() as c:
            c.execute(f"UPDATE events SET {sets} WHERE id=:id", data)

    @staticmethod
    def _unsettled_owner_write(c: sqlite3.Connection, event_id: str, sync_state: str) -> bool:
        """An accepted owner write the provider has not settled: display state, an open intent, or a failed last intent.

        The one rule a provider observation obeys before it overwrites, retires or deletes a row. Intents are read as
        well as the state because an older ACK can already have set the display state to ``synced``."""
        if sync_state in ("pending", "pending_delete", "conflict", "failed"):
            return True
        if c.execute("SELECT 1 FROM intents WHERE event_id=? AND state IN ('pending','conflict') LIMIT 1", (event_id,)).fetchone():
            return True
        last = c.execute("SELECT state FROM intents WHERE event_id=? ORDER BY rowid DESC LIMIT 1", (event_id,)).fetchone()
        return bool(last and last[0] == "failed")

    def unsettled_work_events(self, rows):
        """Check selected work slots and their masters, including older uncertain intents."""
        if any(row['sync_state'] in ('pending', 'pending_delete', 'conflict', 'failed') for row in rows):
            return True
        ids = sorted({row['id'] for row in rows})
        with self._conn() as c:
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                values = ','.join('(?)' for _ in batch)
                if c.execute(f"WITH selected(id) AS (VALUES {values}) SELECT 1 FROM selected s WHERE"
                             " EXISTS (SELECT 1 FROM intents i WHERE i.event_id=s.id AND i.state IN ('pending','conflict','uncertain'))"
                             " OR (SELECT state FROM intents i WHERE i.event_id=s.id ORDER BY rowid DESC LIMIT 1)='failed' LIMIT 1",
                             batch).fetchone():
                    return True
        return False

    def confirmed_delete(self, event_id):
        with self._conn() as c:
            row = c.execute("SELECT kind,state FROM intents WHERE event_id=? AND state!='resolved' ORDER BY rowid DESC LIMIT 1",
                            (event_id,)).fetchone()
        return row is not None and row['kind'] == 'delete' and row['state'] == INTENT_DONE

    def dates_left_by_series(self, master):
        """Live standalones at the former Google series' provider address."""
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE calendar_id=? AND master_id='' AND recurrence_id!=''"
                             " AND deleted_at IS NULL AND status!='cancelled' AND (kept_master=? OR"
                             " (CASE WHEN json_valid(raw_payload) THEN json_extract(raw_payload,'$.recurringEventId') END)=?)",
                             (master['calendar_id'], master['id'], master['external_id'])).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _series_closed(c: sqlite3.Connection, master_id: str) -> bool:
        """The series a stored override belongs to is gone, deleted, or being deleted by the owner."""
        master = c.execute("SELECT sync_state, deleted_at FROM events WHERE id=?", (master_id,)).fetchone()
        if master is None or master["deleted_at"] or master["sync_state"] == "pending_delete":
            return True
        latest = c.execute("SELECT kind FROM intents WHERE event_id=? AND state!='resolved' ORDER BY rowid DESC LIMIT 1",
                           (master_id,)).fetchone()
        return latest is not None and latest["kind"] == "delete"

    def sync_basis(self, calendar_id):
        """Local rows before the network read; a late feed cannot undo a newer ACK."""
        with self._conn() as c:
            return {r['id']: dict(r) for r in c.execute(
                "WITH roots AS (SELECT id FROM events WHERE calendar_id=? OR "
                "(link_group_id!='' AND link_group_id IN (SELECT link_group_id FROM events WHERE calendar_id=?))) "
                "SELECT * FROM events WHERE id IN roots OR master_id IN roots",
                (calendar_id, calendar_id))}

    @staticmethod
    def _same_observation(row, observed):
        return observed is None or bool(row) and all(row[k] == value for k, value in observed.items() if k in EVENT_COLUMNS)

    def insert_provider_master(self, payload):
        with self.transaction() as tx:
            if tx.find_by_external(payload['calendar_id'], payload.get('external_id') or '', payload.get('href') or '', payload.get('uid') or ''):
                return None
            return tx.insert_event(payload)

    def insert_provider_instance(self, payload):
        """Record a Google instance whose series this calendar does not hold, once per instance ID.

        Its iCalUID is shared with the series and its other instances, so only the instance ID identifies it.
        """
        with self.transaction() as tx:
            if not payload.get('external_id') or tx.find_by_external(payload['calendar_id'], payload['external_id']):
                return None
            return tx.insert_event(payload)

    def attach_instance(self, event_id: str, master_id: str, fields=None) -> str:
        """Make a received instance record an override of its now-stored series, in place; '' when it was attached.

        The row keeps its ID, provider identity, status and owner fields; ``fields`` carries only its coordinates in
        the series basis. ``kept_master`` records the series and stays through attach and detach: it is what makes
        this a received date rather than an ordinary override. A record that cannot join yet (unsettled owner work,
        a live copy of its own, a removed record, a closed series) is still bound to the series with its slot, so the
        series reads that slot as the record's; the reason is returned.
        """
        fields = {k: v for k, v in (fields or {}).items() if k in ('start_utc', 'end_utc', 'tz', 'recurrence_id')}
        with self._write_conn() as c:
            row = c.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
            master = c.execute('SELECT * FROM events WHERE id=?', (master_id,)).fetchone()
            if row is None or row['master_id'] or not row['recurrence_id']:
                return 'changed'
            if master is None or master['master_id'] or master['deleted_at']:
                return 'closed'
            slot = fields.get('recurrence_id') or row['recurrence_id']
            reason = ''
            if row['deleted_at']:
                reason = 'removed'
            elif self._series_closed(c, master_id):
                reason = 'closed'
            elif (self._unsettled_owner_write(c, event_id, row['sync_state'])
                    or self._unsettled_owner_write(c, master_id, master['sync_state'])):
                reason = 'unsettled'
            elif row['link_group_id'] and c.execute(
                    "SELECT 1 FROM events WHERE link_group_id=? AND id!=? AND master_id='' AND deleted_at IS NULL LIMIT 1",
                    (row['link_group_id'], event_id)).fetchone():
                reason = 'linked'
            elif c.execute('SELECT 1 FROM events WHERE master_id=? AND recurrence_id=? AND deleted_at IS NULL LIMIT 1',
                           (master_id, slot)).fetchone():
                reason = 'slot_taken'
            if reason:
                if reason != 'slot_taken' and (row['kept_master'] != master_id or row['recurrence_id'] != slot):
                    c.execute('UPDATE events SET kept_master=?, recurrence_id=?, updated_at=? WHERE id=?',
                              (master_id, slot, _ts(), event_id))
                return reason
            data = {**fields, 'master_id': master_id, 'kept_master': master_id, 'uid': master['uid'],
                    'link_group_id': master['link_group_id'], 'is_primary': master['is_primary'],
                    'link_state': master['link_state'], 'updated_at': _ts()}
            c.execute('UPDATE events SET ' + ', '.join(key + '=?' for key in data) + ' WHERE id=?', (*data.values(), event_id))
        return ''

    def apply_provider_snapshot(self, event_id: str, fields: Dict[str, Any], observed=None) -> bool:
        """A sync observation cannot overwrite a still-unconfirmed owner write, nor re-attach an override to a closed series.

        The checks and the snapshot write share one transaction, including the interval where an older write ACK
        has set the display state to synced.
        """
        data = {k: v for k, v in fields.items() if k in EVENT_COLUMNS and k != "id"}
        with self._write_conn() as c:
            row = c.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if row is None or not self._same_observation(row, observed) or self._unsettled_owner_write(c, event_id, row["sync_state"]):
                return False
            if row["master_id"] and self._series_closed(c, row["master_id"]):
                return False
            data.update(updated_at=_ts(), deleted_at=None)
            sets = ", ".join(f"{key}=?" for key in data)
            c.execute(f"UPDATE events SET {sets} WHERE id=?", (*data.values(), event_id))
        return True

    def provider_absence_blocker(self, event_id: str, observed: Optional[Dict[str, Any]] = None) -> str:
        """Why a provider-side absence may not remove this row *now*; '' means it may.

        Reads the row and its stored overrides on this view's connection: call it in the transaction that removes the
        row. ``observed`` binds the provider's answer to the identity it was about."""
        with self._conn() as c:
            row = c.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if row is None or row["deleted_at"]:
                return "gone"
            if not self._same_observation(row, observed):
                return "rebound"
            family = [(event_id, row["sync_state"])] + [
                (r["id"], r["sync_state"]) for r in c.execute("SELECT id, sync_state FROM events WHERE master_id=? AND deleted_at IS NULL", (event_id,))]
            if any(self._unsettled_owner_write(c, eid, state) for eid, state in family):
                return "unsettled"
        return ""

    def retire_provider_absent(self, event_id: str, observed: Optional[Dict[str, Any]] = None, *, replaced=False) -> bool:
        """Provider confirmed this resource gone: soft-delete the row and its overrides unless an owner write is unsettled."""
        with self.transaction() as tx:
            if tx.provider_absence_blocker(event_id, observed):
                return False
            ts = _ts()
            with tx._conn() as c:
                if replaced and c.execute("SELECT 1 FROM intents WHERE state='uncertain' AND event_id IN"
                                          " (SELECT id FROM events WHERE id=? OR master_id=?) LIMIT 1",
                                          (event_id, event_id)).fetchone():
                    return False
                c.execute("UPDATE events SET deleted_at=?, updated_at=?, sync_state=CASE WHEN ? THEN ? ELSE sync_state END"
                          " WHERE (id=? OR master_id=?) AND deleted_at IS NULL", (ts, ts, replaced, DAV_REPLACED, event_id, event_id))
            if replaced:
                tx.drop_reminders_for(event_id)
        return True

    def retire_synced_exception(self, exception_id: str, observed=None) -> bool:
        """Retire a provider-derived override the server no longer lists, only while it is still exactly what the provider gave us."""
        with self.transaction() as tx:
            with tx._conn() as c:
                row = c.execute("SELECT * FROM events WHERE id=? AND deleted_at IS NULL", (exception_id,)).fetchone()
                if (row is None or not row["master_id"] or not self._same_observation(row, observed)
                        or self._unsettled_owner_write(c, exception_id, row["sync_state"])):
                    return False
                ts = _ts()
                c.execute("UPDATE events SET deleted_at=?, updated_at=? WHERE id=?", (ts, ts, exception_id))
        return True

    def insert_provider_exception(self, master_id: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Import one provider override exactly once; None when the slot is taken or reserved, or the series closed.

        The one-row-per-slot and series-open checks run in the transaction that inserts, so an owner command or another
        pass that committed first wins instead of leaving a twin or an orphan."""
        slot = str(payload.get("recurrence_id") or "")
        with self.transaction() as tx:
            with tx._conn() as c:
                master = c.execute('SELECT e.sync_state, cal.provider FROM events e '
                                   'JOIN calendars cal ON cal.id=e.calendar_id WHERE e.id=?', (master_id,)).fetchone()
                if (not slot or master is None or self._unsettled_owner_write(c, master_id, master['sync_state'])
                        or self._series_closed(c, master_id)
                        or c.execute("SELECT 1 FROM events WHERE master_id=? AND recurrence_id=? AND deleted_at IS NULL LIMIT 1",
                                     (master_id, slot)).fetchone()):
                    return None
                # The staged row already owns this old address until its rekey
                # settles. A REPORT must not give it a second local ID meanwhile.
                if master['provider'] in CALDAV_PROVIDERS and c.execute(
                        "SELECT 1 FROM events e JOIN intents i ON i.event_id=e.id "
                        "WHERE e.master_id=? AND e.deleted_at IS NULL AND i.kind='update' "
                        "AND i.state IN ('pending','conflict','failed','uncertain') "
                        "AND json_extract(i.payload_json,'$.previous_recurrence_id')=? "
                        "AND json_extract(i.payload_json,'$.desired.master_id')=e.master_id "
                        "AND json_extract(i.payload_json,'$.desired.recurrence_id') NOT IN ('', ?) "
                        "AND COALESCE(json_extract(i.payload_json,'$.relocated_from_master'),'')='' LIMIT 1",
                        (master_id, slot, slot)).fetchone():
                    return None
            return tx.insert_event({**payload, "master_id": master_id})

    def advance_resource_etag(self, master_id: str, previous: str, current: str) -> None:
        """Carry known conditional CalDAV writes to queued sibling resource writes.

        Only a receipt of our own write may advance a matching expected version;
        importing a provider observation must never rebase an owner's intent.
        """
        if not previous or not current:
            return
        with self._conn() as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute("UPDATE events SET etag=? WHERE id=? AND etag=?", (current, master_id, previous))
            c.execute("UPDATE intents SET expected_etag=? WHERE state='pending' AND expected_etag=? "
                      "AND event_id IN (SELECT id FROM events WHERE id=? OR master_id=?)",
                      (current, previous, master_id, master_id))

    def record_created_event(self, event_id: str, result: Dict[str, Any]) -> None:
        """Publish the provider identity without overwriting a concurrent deletion request."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE events SET external_id=?, href=?, etag=?, updated_at=?,"
                      " sync_state=CASE WHEN sync_state='pending_delete' OR"
                      " (SELECT kind FROM intents WHERE event_id=? AND state!='resolved' ORDER BY rowid DESC LIMIT 1)='delete'"
                      " THEN 'pending_delete' ELSE 'synced' END WHERE id=?",
                      (result.get("external_id") or "", result.get("href") or "", result.get("etag") or "",
                       _ts(), event_id, event_id))

    def events_awaiting_identity(self, calendar_id: str) -> List[Dict[str, Any]]:
        """Locally created rows whose provider identity was never reported (a lost create answer)."""
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE calendar_id=? AND master_id='' AND external_id='' AND href=''"
                             " AND origin IN ('local','projection') AND deleted_at IS NULL", (calendar_id,)).fetchall()
        return [dict(r) for r in rows]

    def adopt_created_identity(self, event_id: str, identity: Dict[str, Any]) -> bool:
        """Sync found what a lost create wrote: record it only while the row still has no identity.

        Display state and a requested deletion are kept; a delete parked as a conflict because the identity was
        unknown (the only conflict an identity-less delete can reach) is queued again in the same transaction.
        """
        with self._write_conn() as c:
            cur = c.execute("UPDATE events SET external_id=?, href=?, etag=?, updated_at=? WHERE id=? AND external_id='' AND href=''",
                            (identity.get("external_id") or "", identity.get("href") or "", identity.get("etag") or "", _ts(), event_id))
            if cur.rowcount != 1:
                return False
            latest = c.execute("SELECT id, kind, state, result_json FROM intents WHERE event_id=? AND state!='resolved' ORDER BY rowid DESC LIMIT 1",
                               (event_id,)).fetchone()
            if (latest is not None and latest["kind"] == "delete" and latest["state"] == "conflict"
                    and json.loads(latest["result_json"] or "{}").get("outcome") != "hold_for_review"):
                c.execute("UPDATE intents SET state=?, result_json=?, lease_until=NULL, lease_owner='', next_attempt_at=?, updated_at=?,"
                          " expected_etag=CASE WHEN expected_etag='' THEN ? ELSE expected_etag END WHERE id=?",
                          (INTENT_PENDING, json.dumps({"note": "provider identity found by sync"}), _ts(), _ts(), identity.get('etag') or '', latest["id"]))
        return True

    def get_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT e.*, c.name AS calendar_name, c.provider AS provider, c.account_id AS account_id"
                            " FROM events e LEFT JOIN calendars c ON c.id = e.calendar_id WHERE e.id=?", (event_id,)).fetchone()
        return dict(row) if row else None

    def delete_event(self, event_id: str, hard: bool = False) -> bool:
        with self._conn() as c:
            if hard:
                cur = c.execute("DELETE FROM events WHERE id=?", (event_id,))
            else:
                cur = c.execute("UPDATE events SET deleted_at=?, updated_at=? WHERE id=? AND deleted_at IS NULL", (_ts(), _ts(), event_id))
        return cur.rowcount > 0

    def confirm_pending_delete(self, event_id: str, observed=None) -> bool:
        """Provider absence closes only the selected row and its pending delete intent, atomically."""
        with self._write_conn() as c:
            row = c.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
            if row is None or not self._same_observation(row, observed):
                return False
            deletions = [(i['id'], i['state'], json.loads(i['result_json'] or '{}')) for i in c.execute(
                "SELECT id, state, result_json FROM intents WHERE event_id=? AND kind='delete'"
                " AND state IN ('pending', 'uncertain', 'conflict')", (event_id,))]
            if any(previous.get('outcome') == 'hold_for_review' or
                   state == 'conflict' and (previous.get('unsent') or previous.get('delivery') == 'none')
                   for _, state, previous in deletions):
                return False  # Keep the row inspectable; an unrelated absence cannot release a held command.
            if not c.execute("SELECT 1 FROM events WHERE id=? AND"
                             " (sync_state='pending_delete' OR (sync_state='conflict' AND"
                             " (SELECT kind FROM intents WHERE event_id=? AND state!='resolved' ORDER BY rowid DESC LIMIT 1)='delete'))"
                             " AND NOT EXISTS (SELECT 1 FROM intents WHERE event_id=? AND kind='create' AND state!=?)",
                             (event_id, event_id, event_id, INTENT_DONE)).fetchone():
                return False
            self._remove_deleted(c, event_id)
            for intent_id, _, previous in deletions:
                receipt = {'note': 'provider confirmed absent', **({'previous_result': previous} if previous else {})}
                c.execute("UPDATE intents SET state=?, result_json=?, lease_until=NULL, lease_owner='', next_attempt_at=NULL, updated_at=?"
                          " WHERE id=?", (INTENT_DONE, json.dumps(receipt, ensure_ascii=False), _ts(), intent_id))
        return True

    def window(self, start: datetime, end: datetime, calendar_ids: Optional[Sequence[str]] = None,
               include_hidden: bool = True, include_masters: bool = True, owner_tz=None) -> List[Dict[str, Any]]:
        """Rows overlapping [start, end) plus (optionally) recurrence masters that may expand into it."""
        clauses = ["e.deleted_at IS NULL", "c.deleted_at IS NULL",
                   "(e.master_id='' OR EXISTS (SELECT 1 FROM events m WHERE m.id=e.master_id AND m.deleted_at IS NULL))"]
        # In a reverse handover the restored series exception and the old copy can
        # both still exist locally. Coalesce only the same interval of this copy,
        # and only while the exact replacement selected by its delete is visible.
        clauses.append("NOT (e.origin='projection' AND e.uid LIKE 'kept-%' AND EXISTS ("
                       "SELECT 1 FROM intents d JOIN intents p ON p.id=json_extract(d.payload_json, '$.after_intent_id')"
                       " JOIN events x ON x.id=p.event_id JOIN events m ON m.id=x.master_id"
                       " WHERE d.event_id=e.id AND d.kind='delete' AND d.state NOT IN ('done','resolved')"
                       " AND d.rowid=(SELECT max(i.rowid) FROM intents i WHERE i.event_id=e.id AND i.state!='resolved')"
                       " AND x.calendar_id=e.calendar_id AND x.deleted_at IS NULL AND m.deleted_at IS NULL"
                       " AND x.status!='cancelled' AND x.visibility=e.visibility AND x.availability=e.availability"
                       " AND x.start_utc=e.start_utc AND x.end_utc=e.end_utc))")
        args: List[Any] = []
        if calendar_ids:
            clauses.append("e.calendar_id IN (%s)" % ",".join("?" for _ in calendar_ids))
            args.extend(calendar_ids)
        if not include_hidden:
            clauses.append("e.visibility = 'shown'")
        time_clause = "(e.start_utc < ? AND e.end_utc > ? AND e.rrule = '' AND e.rdates='' AND e.exdates='')"
        targs: List[Any] = [iso_utc(end), iso_utc(start)]
        if owner_tz is not None:
            # Civil dates, floating and local-soft times are projected later. Any two legal
            # datetime UTC offsets differ by less than 48h; this widens candidates,
            # never the returned occurrence window or the memory horizon.
            time_clause = "(" + time_clause + " OR (e.rrule='' AND e.rdates='' AND e.exdates='' AND (e.all_day=1 OR e.time_kind='floating' OR (e.origin='local' AND e.availability='soft')) AND e.start_utc < ? AND e.end_utc > ?))"
            targs.extend((iso_utc(end + timedelta(days=2)), iso_utc(start - timedelta(days=2))))
        if include_masters:
            # A moved exception can enter this window before its master's DTSTART. Include that
            # master so expansion overlays its reminder rules rather than treating the exception
            # as a standalone event with the wrong default offset.
            time_clause = ("(" + time_clause + " OR ((e.rrule != '' OR e.rdates != '' OR e.exdates != '') AND (e.start_utc < ? OR e.rdates != '') AND e.master_id = '')"
                           " OR ((e.rrule != '' OR e.rdates != '' OR e.exdates != '') AND e.id IN (SELECT master_id FROM events"
                           " WHERE master_id != '' AND deleted_at IS NULL AND start_utc < ? AND end_utc > ?)))")
            padding = timedelta(days=2) if owner_tz is not None else timedelta()
            targs.extend((iso_utc(end + padding), iso_utc(end + padding), iso_utc(start - padding)))
        clauses.append(time_clause)
        args.extend(targs)
        sql = ("SELECT e.*, c.name AS calendar_name, c.provider AS provider, c.account_id AS account_id,"
               " c.role_visible, c.role_busy FROM events e JOIN calendars c ON c.id = e.calendar_id"
               " WHERE " + " AND ".join(clauses) + " ORDER BY e.start_utc")
        with self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def exceptions_for(self, master_id: str, *, slots=(), window=None, prior_window=None) -> List[Dict[str, Any]]:
        sql = 'SELECT * FROM events WHERE master_id=? AND deleted_at IS NULL'
        args = [master_id]
        if slots:
            sql += ' AND recurrence_id IN (' + ','.join('?' for _ in slots) + ')'
            args.extend(slots)
        elif window:
            # Include overrides moved into the window and those moved outside it that replace an in-range slot.
            sql += ' AND (recurrence_id BETWEEN ? AND ? OR start_utc BETWEEN ? AND ?'
            args.extend((*window, *window))
            if prior_window:
                sql += ' OR recurrence_id BETWEEN ? AND ?'
                args.extend(prior_window)
            sql += ')'
        with self._conn() as c:
            rows = c.execute(sql + ' ORDER BY recurrence_id', args).fetchall()
        return [dict(r) for r in rows]

    def find_by_external(self, calendar_id: str, external_id: str = "", href: str = "", uid: str = "") -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            if external_id:
                row = c.execute("SELECT * FROM events WHERE calendar_id=? AND external_id=? AND master_id='' LIMIT 1", (calendar_id, external_id)).fetchone()
                if row:
                    return dict(row)
            if href:
                # A resource address can be reused by another event. A known
                # CalDAV UID continues to own the existing Calendar ID.
                row = c.execute("SELECT * FROM events WHERE calendar_id=? AND href=? AND master_id=''"
                                " AND (?='' OR uid='' OR uid=?) ORDER BY deleted_at IS NOT NULL LIMIT 1",
                                (calendar_id, href, uid, uid)).fetchone()
                if row:
                    return dict(row)
            if uid:
                # A root that keeps an original slot is one Google instance whose series is not stored here;
                # the UID it shares names neither that series nor another of its instances.
                row = c.execute("SELECT * FROM events WHERE calendar_id=? AND uid=? AND master_id='' AND recurrence_id='' LIMIT 1",
                                (calendar_id, uid)).fetchone()
                if row:
                    return dict(row)
        return None

    def overrides_by_external(self, calendar_id, external_ids):
        if not external_ids:
            return []
        with self._conn() as c:
            rows = c.execute("SELECT e.* FROM events e JOIN events m ON m.id=e.master_id"
                             " WHERE e.calendar_id=? AND e.deleted_at IS NULL AND m.deleted_at IS NULL AND e.external_id IN ("
                             + ','.join('?' for _ in external_ids) + ')', (calendar_id, *external_ids)).fetchall()
        return [dict(row) for row in rows]

    def held_instances(self, calendar_id: Optional[Union[str, Sequence[str]]] = None, include_removed=False,
                       *, selected_series=None, slot_window=None, effective_window=None) -> List[Dict[str, Any]]:
        """Records of Google instances whose series this calendar did not hold when they were read (all calendars
        when ``calendar_id`` is None).

        A removed one (cancelled or deleted by the provider or the owner) is hidden and no tool addresses it;
        it still keeps that date of its series cancelled.
        """
        clauses, args = ["master_id=''", "recurrence_id!=''"], []
        if calendar_id is not None:
            ids = [calendar_id] if isinstance(calendar_id, str) else list(calendar_id)
            if not ids:
                return []
            clauses.append("calendar_id IN (%s)" % ",".join("?" for _ in ids))
            args.extend(ids)
        if include_removed == 'bound':
            # A removed record matters to a series only once it is bound to one (its series arrived).
            clauses.append("(deleted_at IS NULL OR kept_master!='')")
        elif include_removed == 'unbound':
            clauses.append("(deleted_at IS NULL OR kept_master='')")
        elif not include_removed:
            clauses.append("deleted_at IS NULL")
        if slot_window:
            bound = 'recurrence_id BETWEEN ? AND ?'
            args.extend(slot_window)
            if effective_window:
                bound += ' OR start_utc BETWEEN ? AND ?'
                args.extend(effective_window)
            clauses.append('(' + bound + ')')
        if selected_series is not None:
            if not selected_series:
                return []
            ids = [row['id'] for row in selected_series]
            external_ids = sorted({row['external_id'] for row in selected_series if row['external_id']})
            match = 'kept_master IN (' + ','.join('?' for _ in ids) + ')'
            args.extend(ids)
            if external_ids:
                match += (" OR (kept_master='' AND CASE WHEN json_valid(raw_payload) THEN"
                          " json_extract(raw_payload,'$.recurringEventId') END IN ("
                          + ','.join('?' for _ in external_ids) + '))')
                args.extend(external_ids)
            clauses.append('(' + match + ')')
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE " + " AND ".join(clauses), args).fetchall()
        return [dict(r) for r in rows]

    def live_series(self, ids) -> List[Dict[str, Any]]:
        """Live stored series among these local IDs, in one read."""
        ids = sorted(set(ids))
        if not ids:
            return []
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE master_id='' AND deleted_at IS NULL AND (rrule!='' OR rdates!='' OR exdates!='')"
                             " AND id IN (%s)" % ",".join("?" for _ in ids), ids).fetchall()
        return [dict(r) for r in rows]

    def kept_dates(self, master_ids=None, include_removed: bool = True) -> List[Dict[str, Any]]:
        """Received Google dates bound to a stored series that are not (or no longer) its stored override: the slot
        their ``recurrence_id`` names in that series is theirs. All series when ``master_ids`` is None."""
        clauses, args = ["master_id=''", "kept_master!=''"], []
        if master_ids is not None:
            ids = sorted(set(master_ids))
            if not ids:
                return []
            clauses.append("kept_master IN (%s)" % ",".join("?" for _ in ids))
            args.extend(ids)
        if not include_removed:
            clauses.append("deleted_at IS NULL")
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE " + " AND ".join(clauses), args).fetchall()
        return [dict(r) for r in rows]

    def series_named(self, keys) -> List[Dict[str, Any]]:
        """Live stored series among (calendar_id, external_id) pairs, in one read."""
        keys = set(keys)
        if not keys:
            return []
        external = sorted({ext for _, ext in keys})
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE master_id='' AND deleted_at IS NULL AND (rrule!='' OR rdates!='' OR exdates!='')"
                             " AND external_id IN (%s)" % ",".join("?" for _ in external), external).fetchall()
        return [dict(r) for r in rows if (r['calendar_id'], r['external_id']) in keys]

    def crossed_google_slots(self, calendar_id):
        """Attached or bound Google instances that already name another stored series, in one read for the view."""
        ids = None if calendar_id is None else [calendar_id] if isinstance(calendar_id, str) else list(calendar_id)
        if ids == []:
            return []
        scope = ' AND e.calendar_id IN (' + ','.join('?' for _ in ids) + ')' if ids is not None else ''
        with self._conn() as c:
            rows = c.execute("""
                WITH dates AS (
                    SELECT e.id, e.calendar_id, former.id AS former_id, e.master_id, e.recurrence_id, e.external_id,
                           former.exdates,
                           CASE WHEN json_valid(e.raw_payload) THEN e.raw_payload END AS native
                    FROM events e JOIN calendars cal ON cal.id=e.calendar_id
                    JOIN events former ON former.id=COALESCE(NULLIF(e.master_id,''), e.kept_master)
                         AND former.calendar_id=e.calendar_id
                    WHERE cal.provider='google' AND cal.deleted_at IS NULL AND former.deleted_at IS NULL
                      AND e.deleted_at IS NULL AND e.recurrence_id!='' AND e.external_id!='' AND e.origin='external'
            """ + scope + """
                )
                SELECT dates.id AS instance_id, dates.master_id, dates.recurrence_id, dates.exdates, dates.external_id,
                       dest.id, dest.tz, dest.all_day, dest.time_kind,
                       json_extract(dates.native, '$.originalStartTime') AS original
                FROM dates JOIN events dest ON dest.calendar_id=dates.calendar_id
                     AND dest.external_id=json_extract(dates.native, '$.recurringEventId')
                WHERE dest.id!=dates.former_id AND dest.master_id='' AND dest.recurrence_id=''
                  AND dest.deleted_at IS NULL AND (dest.rrule!='' OR dest.rdates!='' OR dest.exdates!='')
                  AND json_type(dates.native, '$.id')='text' AND dates.external_id=json_extract(dates.native, '$.id')
                  AND json_type(dates.native, '$.recurringEventId')='text'
                  AND json_type(dates.native, '$.originalStartTime')='object'
            """, ids or ()).fetchall()
        return [dict(r) for r in rows]

    def detach_instance(self, event_id: str) -> bool:
        """Make a received Google date that joined its series its own kept record again, in place, when the owner gives
        that one date its own calendars. Only a date received without its series (``kept_master``) detaches; an
        ordinary override never does.

        The row keeps its ID, provider identity (writes still address the same instance), status, owner fields,
        queued edits, its slot and its binding to the series. A date whose deletion is under way stays where it is.
        """
        with self._write_conn() as c:
            row = c.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
            if (row is None or row['deleted_at'] or not row['master_id'] or not row['external_id'] or not row['recurrence_id']
                    or row['kept_master'] != row['master_id']):
                return False
            latest = c.execute("SELECT kind FROM intents WHERE event_id=? AND state!='resolved' ORDER BY rowid DESC LIMIT 1",
                               (event_id,)).fetchone()
            if row['sync_state'] == 'pending_delete' or (latest is not None and latest['kind'] == 'delete'):
                return False
            c.execute("UPDATE events SET master_id='', link_group_id='', is_primary=1, link_state='following', updated_at=? WHERE id=?",
                      (_ts(), event_id))
        return True

    @staticmethod
    def _remove_deleted(c: sqlite3.Connection, event_id: str) -> None:
        """Remove a row whose provider deletion is confirmed; a held Google instance stays as a removed record instead."""
        if c.execute("SELECT 1 FROM events WHERE id=? AND master_id='' AND recurrence_id!=''", (event_id,)).fetchone():
            c.execute("UPDATE events SET deleted_at=COALESCE(deleted_at, ?), sync_state='synced', updated_at=? WHERE id=?",
                      (_ts(), _ts(), event_id))
        else:
            c.execute('DELETE FROM events WHERE id=?', (event_id,))

    def group_members(self, link_group_id: str, include_deleted: bool = False) -> List[Dict[str, Any]]:
        if not link_group_id:
            return []
        with self._conn() as c:
            rows = c.execute("SELECT e.*, c.name AS calendar_name, c.provider AS provider, c.account_id AS account_id, c.publish_mode AS publish_mode"
                             " FROM events e JOIN calendars c ON c.id=e.calendar_id WHERE e.link_group_id=?"
                             + ("" if include_deleted else " AND e.deleted_at IS NULL"),
                             (link_group_id,)).fetchall()
        return [dict(r) for r in rows]

    def link_issues(self, limit=50):
        """Retained changed/missing projections, including provider-deleted rows."""
        with self._conn() as c:
            rows = c.execute("SELECT id, calendar_id, title, link_group_id, link_state, deleted_at FROM events"
                             " WHERE link_group_id!='' AND link_state!='following' AND (deleted_at IS NULL OR link_state='missing') ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def group_masters(self, link_group_id: str) -> List[Dict[str, Any]]:
        """Group members that are events in their own right (no exception rows): the targets of propagation and reassignment."""
        return [m for m in self.group_members(link_group_id) if not m.get("master_id")]

    def unsettled_account_intents(self, account_id):
        """Own commands and pending effects derived from this account's observations."""
        with self._conn() as c:
            rows = [dict(row) for row in c.execute("SELECT rowid AS admission_order, * FROM intents"
                        " WHERE state IN ('pending','conflict','uncertain') ORDER BY rowid")]
        return [row for row in rows if row['account_id'] == account_id or
                (json.loads(row['payload_json']).get('source_connection') or {}).get('account_id') == account_id]

    def cancel_intents_for_account(self, account_id: str, reason: str = "account disconnected") -> int:
        """Withdraw waiting commands, preserving desired data and any owed provider outcome."""
        cancelled, before, affected, created, unknown = 0, {}, set(), set(), set()
        withdrawal_order, derived_rows, kept_moves = {}, set(), []
        with self.transaction() as local:
            for intent in local.unsettled_account_intents(account_id):
                payload = json.loads(intent.get('payload_json') or '{}')
                previous = json.loads(intent.get('result_json') or '{}')
                for event_id in [intent['event_id'], *payload.get('created_ids', []), *(row['id'] for row in payload.get('restore_rows', []))]:
                    withdrawal_order.setdefault(event_id, intent['admission_order'])
                    if payload.get('source_connection'):
                        derived_rows.add(event_id)
                result = {'note': reason, 'previous_result': previous}
                # An attempt in flight, or an earlier write whose answer was lost, may have reached the provider.
                if intent['state'] == 'uncertain' or local.unknown_delivery(intent) or (
                        intent['state'] == 'pending' and intent.get('lease_owner') and intent.get('lease_until')):
                    unknown.update(value for value in [intent['event_id'], *payload.get('created_ids', []),
                                    *(row['id'] for row in payload.get('restore_rows', []))] if value)
                    if intent['state'] == 'uncertain':
                        continue
                    # Expiry is not a physical completion receipt. Keep the attempt tuple for its late result.
                    result.update(kind='unknown', message='Account disconnected before a provider attempt was confirmed; its outcome is unknown')
                    with local._conn() as c:
                        c.execute("UPDATE intents SET state='uncertain', result_json=?, updated_at=? WHERE id=?", (json.dumps(result), _ts(), intent['id']))
                    local.update_event(intent['event_id'], {'sync_state': 'conflict'})
                    continue
                result['outcome'] = 'withdrawn'
                local.settle_intent(intent['id'], 'resolved', result)
                cancelled += 1
                kept_moves.extend((intent['event_id'], move) for move in payload.get('kept_date_moves', []))
                affected.add(intent['event_id'])
                for row in payload.get('restore_rows', []):
                    if row.get('sync_state') == 'synced':
                        before.setdefault(row['id'], row)
                desired = payload.get('desired') or {}
                root_id = payload.get('family_root_id') or desired.get('master_id') or intent['event_id']
                family = before.get(root_id) or local.get_event(root_id) or {}
                # Admission order carries a withdrawn confirmed family's provenance through later splits.
                if not (root_id in created and root_id not in unknown) and (
                        family.get('sync_state') != 'synced' or not (family.get('external_id') or family.get('href'))):
                    continue  # No confirmed family to restore: keep the whole unpublished draft, not only its first segment.
                created.update(payload.get('created_ids', []))
                snapshots = {row['id'] for row in payload.get('restore_rows', [])}
                if (desired.get('master_id') in snapshots and intent['event_id'] not in snapshots
                        and (payload.get('changes') or {}).get('status') == 'cancelled'):
                    created.add(intent['event_id'])  # This cancellation created a row whose preimage was absence.
            for event_id in (affected | created | set(before)) - unknown:
                row = local.get_event(event_id)
                if row is None or row.get('master_id') in unknown or (before.get(event_id) or {}).get('master_id') in unknown:
                    continue
                with local._conn() as c:
                    if c.execute("SELECT 1 FROM intents WHERE event_id=? AND rowid>? AND state!='resolved' LIMIT 1",
                                 (event_id, withdrawal_order[event_id])).fetchone():
                        continue  # A later independent command still owns this row; keep its desired data intact.
                confirmed = before.get(event_id)
                if confirmed:
                    # Withdrawal, not a late ACK: restore the complete confirmed family,
                    # including deletion state, without weakening update_event's guard.
                    fields = {key: value for key, value in confirmed.items() if key in EVENT_COLUMNS and key != 'id'}
                    if event_id in derived_rows:
                        fields.update({key: row[key] for key in ('is_primary', 'link_group_id', 'link_state')})
                    fields['updated_at'] = _ts()
                    with local._conn() as c:
                        c.execute('UPDATE events SET ' + ', '.join(key + '=?' for key in fields) + ' WHERE id=?',
                                  (*fields.values(), event_id))
                    local.set_sync_state(confirmed['calendar_id'], cursor='')
                elif event_id in created:
                    local.drop_reminders_for(event_id)
                    local.delete_event(event_id)  # Keep identity and desired/terminal history; withdraw the unsent structure.
                else:
                    # No provider ACK is invented for a retained local create or missing preimage.
                    local.update_event(event_id, {'sync_state': 'failed'})
            local.restore_kept_date_moves(move for eid, move in reversed(kept_moves) if eid not in unknown and move['id'] not in unknown)
        return cancelled

    def hold_intents_for_account(self, account_id: str, reason: str = "sign-in status unconfirmed") -> int:
        """Hold waiting commands for explicit review without sending, erasing or marking them resolved.
        Preserves full payload_json; any in-flight or unknown-delivery intent stays distinct as uncertain."""
        held = 0
        with self.transaction() as local:
            for intent in local.unsettled_account_intents(account_id):
                if intent['state'] != INTENT_PENDING:
                    continue
                previous = json.loads(intent.get('result_json') or '{}')
                unknown = local.unknown_delivery(intent)
                if unknown or (intent.get('lease_owner') and intent.get('lease_until')):
                    res = {'note': reason, 'previous_result': previous, 'kind': 'unknown',
                           **(unknown or {'delivery': 'unknown'}),
                           'message': 'Sign-in status could not be confirmed before a provider attempt settled; its outcome is unknown'}
                    with local._conn() as c:
                        c.execute("UPDATE intents SET state='uncertain', result_json=?, updated_at=? WHERE id=?",
                                  (json.dumps(res, ensure_ascii=False, default=str), _ts(), intent['id']))
                else:
                    local.settle_intent(intent['id'], 'conflict', {
                        'outcome': 'hold_for_review', 'unsent': True, 'delivery': 'none',
                        'note': reason, 'previous_result': previous})
                    held += 1
                if intent.get('event_id'):
                    local.update_event(intent['event_id'], {'sync_state': 'conflict'})
        return held

    # ── intents (durable external operations) ───────────────────────

    def get_intent(self, intent_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM intents WHERE id=?", (intent_id,)).fetchone()
        return dict(row) if row else None

    def current_leased_intent(self, leased, *, allow_uncertain=False):
        row = self.get_intent(leased['id'])
        if row is None or row['state'] not in ((INTENT_PENDING, 'uncertain') if allow_uncertain else (INTENT_PENDING,)):
            return None
        if any(row[k] != leased[k] for k in ('lease_owner', 'lease_until', 'attempts')):
            return None
        if allow_uncertain:
            return row  # Actual post-I/O evidence survives expiry if no new attempt took over.
        expiry = parse_stored(row['lease_until'])
        return row if expiry and expiry > now_utc() else None

    def pin_provider_version(self, leased, external_id, etag):
        """Bind an unversioned intent before its first write; reads perform no rebase."""
        if not external_id or not etag:
            raise ValueError('provider version needs identity and ETag')
        with self.transaction() as local:
            row = local.current_leased_intent(leased)
            if row is None or row['expected_etag']:
                return row
            payload = json.loads(row['payload_json'])
            payload['_provider_external_id'] = external_id
            row.update(expected_etag=etag, payload_json=json.dumps(payload, ensure_ascii=False))
            with local._conn() as c:
                c.execute('UPDATE intents SET expected_etag=?,payload_json=? WHERE id=?',
                          (etag, row['payload_json'], row['id']))
            return row

    def pin_caldav_rekey_input(self, leased, digest):
        """Freeze this attempt's pre-PUT resource, independently of the event cache."""
        with self.transaction() as local:
            row = local.current_leased_intent(leased)
            if row is None or self.unknown_delivery(row):
                return False
            payload = json.loads(row['payload_json'])
            payload['caldav_rekey_input'] = digest
            with local._conn() as c:
                c.execute('UPDATE intents SET payload_json=? WHERE id=?',
                          (json.dumps(payload, ensure_ascii=False), row['id']))
        return True

    def acknowledge_write(self, intent, event, result, expected, shared_resource=False, delete=False):
        """Commit identity, matching successor versions and DONE from one own ACK."""
        with self.transaction() as local:
            current = local.get_intent(intent['id'])
            if current is None or current['state'] not in (INTENT_PENDING, 'uncertain') or any(
                    current[k] != intent[k] for k in ('lease_owner', 'lease_until', 'attempts')):
                return False
            if delete:
                with local._conn() as c:
                    local._remove_deleted(c, event['id'])
                local.settle_intent(intent['id'], INTENT_DONE, {'ok': True, **{k: v for k, v in result.items() if k != '_native_payload'}})
                return True
            etag = result.get('master_etag') or result.get('etag') or ''
            payload = json.loads(current['payload_json'])
            resource_id = self._write_resource_id(payload, event, shared_resource)
            with local._conn() as c:
                native = result.get('_native_payload')
                cached = bool(etag and isinstance(native, str) and native and c.execute(
                    'UPDATE events SET raw_payload=? WHERE id=?', (native, resource_id)).rowcount)
                if etag:
                    # A queued write may predate this ACK, and its row may have
                    # moved to another segment. Match the staged resource, not
                    # wall time or today's parent relationship.
                    c.execute("UPDATE intents SET expected_etag=? WHERE state='pending' AND id!=? "
                              "AND calendar_id=? AND expected_etag=? AND "
                              "COALESCE(json_extract(payload_json,'$.resource_id'),event_id)=?",
                              (etag, intent['id'], intent['calendar_id'], expected, resource_id))
                    c.execute('UPDATE events SET etag=? WHERE id=?', (etag, resource_id))
                fields = {k: result[k] for k in ('external_id','href','etag') if result.get(k)}
                if current['kind'] == 'rsvp' and result.get('_rsvp_attendees') is not None:
                    people = c.execute('SELECT attendees_json, my_response FROM events WHERE id=?', (event['id'],)).fetchone()
                    newer_reply = c.execute("SELECT 1 FROM intents WHERE event_id=? AND kind='rsvp' "
                                            "AND state IN ('pending','conflict','uncertain') "
                                            "AND rowid>(SELECT rowid FROM intents WHERE id=?) LIMIT 1",
                                            (event['id'], intent['id'])).fetchone()
                    desired = payload.get('desired') or {}
                    if people and not newer_reply and tuple(people) == (desired.get('attendees_json'), payload.get('response')):
                        fields['attendees_json'] = result['_rsvp_attendees']
                fields['sync_state'] = 'synced'
                local.update_event(event['id'], fields)
                accepted = {'ok': True, 'etag': etag, **({'native_cache': True} if cached else {})}
                local.settle_intent(intent['id'], INTENT_DONE, accepted)
                if current['kind'] == 'create':   # the edits it was sent with are accepted by the same answer
                    for write in local.intents_for_event(event['id']):
                        if write['state'] == INTENT_PENDING and json.loads(write['payload_json']).get('in_creation'):
                            local.settle_intent(write['id'], INTENT_DONE, accepted)
                waiting = c.execute("SELECT kind FROM intents WHERE event_id=? AND state IN ('pending','conflict') ORDER BY rowid DESC LIMIT 1",
                                    (event['id'],)).fetchone()
                if waiting:
                    local.update_event(event['id'], {'sync_state': 'pending_delete' if waiting[0]=='delete' else 'pending'})
        return True

    @staticmethod
    def _write_resource_id(payload, event, shared_resource):
        return payload.get('resource_id') or ((event.get('master_id') or event['id']) if shared_resource else event['id'])

    def native_cache_source(self, event):
        """Return the existing native snapshot only when an own ACK has not left it stale.

        The semantic subject may be a child of a shared CalDAV resource. Receipt
        matching uses its staged resource, not an override's current parent.
        """
        calendar = self.get_calendar(event['calendar_id']) or {}
        shared = calendar.get('provider') in CALDAV_PROVIDERS
        source = (self.get_event(event['master_id']) or {}) if shared and event.get('master_id') else event
        if not source.get('raw_payload'):
            return None
        # Only a shared resource is named inside the payload. Other writes are found by the event index, however long the
        # calendar's history is ('+' keeps the planner off the index of states).
        by_resource = ("state='done' AND COALESCE(NULLIF(json_extract(payload_json,'$.resource_id'),''),"
                       "NULLIF(json_extract(payload_json,'$.desired.master_id'),''),event_id)=?")
        with self._conn() as connection:
            row = connection.execute("SELECT result_json FROM intents WHERE calendar_id=? AND "
                                     + (by_resource if shared else "+state='done' AND event_id=?") + " ORDER BY rowid DESC LIMIT 1",
                                     (event['calendar_id'], source['id'])).fetchone()
        if row:
            result = json.loads(row['result_json'])
            if not result.get('etag') or result['etag'] == source.get('etag') and not result.get('native_cache'):
                return None
        return {**source, 'provider': calendar.get('provider')}

    def _require_caldav_address(self, c, calendar_id, payload, op_id):
        """A subsequent command at a moved or vacated slot needs a provider-confirmed address."""
        for row in c.execute("SELECT id, payload_json FROM intents WHERE calendar_id=? AND kind='update'"
                             " AND state IN ('pending','uncertain','conflict','failed')"
                             " AND json_extract(payload_json,'$.resource_id')=? ORDER BY rowid",
                             (calendar_id, payload['resource_id'])):
            earlier = json.loads(row['payload_json'])
            if (not op_id or op_id != earlier.get('op_id')) and depends_on_caldav_address(payload, earlier):
                require_intent(payload, row['id'])

    def add_intent(self, kind: str, account_id: str, calendar_id: str, event_id: str, payload: Dict[str, Any],
                   scope: str = "this", expected_etag: str = "", op_id: str = "", intent_id: str = '') -> Dict[str, Any]:
        ts = now_utc().isoformat(timespec="microseconds")   # intents of one call must order strictly (dependents wait for earlier writes)
        payload = {**(payload or {}), **({"op_id": op_id} if op_id else {})}   # one owner command = one op: its parts share the fate
        payload['desired'] = {k: v for k, v in (self.get_event(event_id) or {}).items()
                              if k in EVENT_COLUMNS and k != 'raw_payload'}
        event = payload['desired'] or {}
        calendar = self.get_calendar(calendar_id) or {}
        if calendar.get('provider') in CALDAV_PROVIDERS and has_recurrence(event):
            # Every master write serializes the same complete desired family.
            # A queued cancellation is already accepted local intent, even
            # before its provider ACK; later commands must not resurrect it.
            payload['cancelled_slots'] = sorted({e['recurrence_id'] for e in self.exceptions_for(event_id)
                if e.get('status') == 'cancelled'})
        payload['resource_id'] = ((event.get('master_id') or event_id)
                                  if calendar.get('provider') in CALDAV_PROVIDERS else event_id)
        with self._conn() as c:
            if calendar.get('provider') in CALDAV_PROVIDERS and event.get('master_id'):
                self._require_caldav_address(c, calendar_id, payload, op_id)
            row = {"id": intent_id or new_id("int"), "kind": kind, "account_id": account_id, "calendar_id": calendar_id, "event_id": event_id,
                   "scope": scope, "payload_json": json.dumps(payload, ensure_ascii=False, default=str), "expected_etag": expected_etag or "",
                   "state": INTENT_PENDING, "attempts": 0, "next_attempt_at": ts, "lease_until": None, "lease_owner": "",
                   "result_json": "{}", "created_at": ts, "updated_at": ts}
            c.execute("INSERT INTO intents (id, kind, account_id, calendar_id, event_id, scope, payload_json, expected_etag, state, attempts,"
                      " next_attempt_at, lease_until, lease_owner, result_json, created_at, updated_at) VALUES (:id, :kind, :account_id,"
                      " :calendar_id, :event_id, :scope, :payload_json, :expected_etag, :state, :attempts, :next_attempt_at, :lease_until,"
                      " :lease_owner, :result_json, :created_at, :updated_at)", row)
        return row

    def amend_payload(self, intent_id: str, **facts) -> None:
        """Add facts to a stored command; its state, lease, order and result stay as they are."""
        with self._write_conn() as c:
            row = c.execute("SELECT payload_json FROM intents WHERE id=?", (intent_id,)).fetchone()
            c.execute("UPDATE intents SET payload_json=? WHERE id=?",
                      (json.dumps({**json.loads(row["payload_json"]), **facts}, ensure_ascii=False), intent_id))

    @staticmethod
    def _place(alias: str) -> str:
        """SQL: a command's place in the queue. One the owner chose to retry has a new ID and keeps the first place."""
        return f"COALESCE((SELECT o.rowid FROM intents o WHERE o.id=json_extract({alias}.payload_json,'$.retries')),{alias}.rowid)"

    def queued_before(self, intent, event_id: str) -> List[Dict[str, Any]]:
        """Unresolved writes of one event with an earlier place in the queue than this command, in that order."""
        with self._conn() as c:
            return [dict(row) for row in c.execute(
                f"SELECT i.* FROM intents i JOIN intents own ON own.id=? WHERE i.event_id=? AND +i.state!='resolved'"
                f" AND {self._place('i')}<{self._place('own')} ORDER BY {self._place('i')}", (intent['id'], event_id))]

    def unmade_guest_removal(self, intent, master_id: str = "", *, waiting: bool = True) -> Optional[Dict[str, Any]]:
        """An earlier write of this event, its series or one of its dates that took a guest out here while the provider
        still has them, or may have; with ``waiting`` also one not sent yet. A series not created yet has nobody to tell,
        and a later creation left them out. Deleting a series withdraws what waits for its dates."""
        with self._conn() as c:
            row = c.execute(
                f"SELECT i.* FROM intents i JOIN intents own ON own.id=:id WHERE {self._place('i')}<{self._place('own')}"
                " AND i.event_id IN (SELECT id FROM events WHERE id IN (:event, :master) OR master_id=:event)"
                " AND (+i.state IN ('failed','conflict','uncertain') OR :waiting AND +i.state='pending'"
                "  AND (own.kind!='delete' OR i.event_id IN (:event, :master)))"
                " AND json_extract(i.payload_json,'$.drops_guests') IS NOT NULL AND NOT COALESCE(json_extract(i.payload_json,'$.left_out'),0)"
                " AND NOT EXISTS (SELECT 1 FROM intents birth WHERE birth.event_id=:root AND birth.kind='create' AND birth.state!='resolved'"
                "  AND (birth.state!='done' OR birth.rowid>i.rowid AND i.event_id=:root))"
                f" ORDER BY {self._place('i')} LIMIT 1",
                {'id': intent['id'], 'event': intent['event_id'], 'master': master_id, 'root': master_id or intent['event_id'], 'waiting': waiting}).fetchone()
        return dict(row) if row else None

    def guests_being_removed(self, event) -> set:
        """Whom unfinished writes of this event, or of its series, took out here; an unconfirmed creation may name them."""
        own = [i for eid in (event['id'], event.get('master_id')) if eid for i in self.intents_for_event(eid)]
        writes = [json.loads(i['payload_json']) for i in own if i['state'] not in ('done', 'resolved')]
        return {guest for write in writes if not write.get('left_out') for guest in write.get('drops_guests') or ()}

    def date_edited_between(self, master_id: str, first_id: str, last_id: str) -> bool:
        """Whether single dates of a series were edited after one queued command and before another."""
        with self._conn() as c:
            return c.execute("SELECT 1 FROM intents WHERE rowid>(SELECT rowid FROM intents WHERE id=?) AND rowid<(SELECT rowid FROM intents WHERE id=?)"
                             " AND state!='resolved' AND json_extract(payload_json,'$.desired.master_id')=? LIMIT 1", (first_id, last_id, master_id)).fetchone() is not None

    def lease_intent(self, intent_id: str, owner: str, seconds: int = 90, *, only_due: bool = False) -> Optional[Dict[str, Any]]:
        """Claim one intent atomically; None when another actor holds a live lease, it is settled, or (with only_due) not yet due."""
        now = now_utc()
        lease_cutoff = iso_utc(now)
        until = iso_utc(now + timedelta(seconds=seconds))
        sql = ("UPDATE intents SET lease_owner=?, lease_until=?, attempts=attempts+1, updated_at=?"
               " WHERE id=? AND state=? AND (lease_until IS NULL OR lease_until < ?)")
        args: List[Any] = [owner, until, lease_cutoff, intent_id, INTENT_PENDING, lease_cutoff]
        if only_due:
            sql += " AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
            args.append(now.isoformat(timespec="microseconds"))
        with self._write_conn() as c:
            before = c.execute("SELECT * FROM intents WHERE id=?", (intent_id,)).fetchone()
            cur = c.execute(sql, args)
            if cur.rowcount != 1:
                return None
            if before['lease_owner'] and before['kind'] == 'create' and json.loads(before['payload_json']).get('google_meet'):
                # The attempt that held this lease ended without an outcome, so its insert may have landed. A later refusal
                # or lost connection says nothing about it; the creation stays unknown until Google confirms its own ID.
                unknown = self.unknown_delivery(before) or {'delivery': 'unknown', 'delivery_error': 'прежняя попытка прервана до ответа Google'}
                c.execute("UPDATE intents SET result_json=? WHERE id=?",
                          (json.dumps({**json.loads(before['result_json'] or '{}'), **unknown}, ensure_ascii=False), intent_id))
            row = c.execute("SELECT * FROM intents WHERE id=?", (intent_id,)).fetchone()
        return dict(row) if row else None

    def lease_due_intents(self, owner: str, limit: int = 20, seconds: int = 90) -> List[Dict[str, Any]]:
        instant = now_utc()
        # Leases use whole seconds. Due times may also have six fractional digits.
        # In stored UTC text, '+' sorts before '.', so a whole-second deadline is due at .000000.
        lease_cutoff = iso_utc(instant)
        due_cutoff = instant.isoformat(timespec='microseconds')
        with self._conn() as c:
            rows = c.execute(
                "SELECT id FROM intents WHERE state=? AND (lease_until IS NULL OR lease_until < ?)"
                " AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY rowid LIMIT ?",
                (INTENT_PENDING, lease_cutoff, due_cutoff, limit)).fetchall()
        out = []
        for r in rows:
            leased = self.lease_intent(r["id"], owner, seconds, only_due=True)
            if leased:
                out.append(leased)
        return out

    def park_intent(self, intent_id: str, seconds: int, note: str, leased: Optional[Dict[str, Any]] = None) -> bool:
        """Release a leased intent that only waits for another one: back to pending, the attempt is given back.

        One write transaction parks only a pending row still held by ``leased``: an outcome recorded meanwhile
        (a disconnect's uncertain) stays, and so does an earlier write's unknown delivery."""
        with self._write_conn() as c:
            row = c.execute("SELECT * FROM intents WHERE id=?", (intent_id,)).fetchone()
            if row is None or row['state'] != INTENT_PENDING or leased is not None and any(
                    row[k] != leased[k] for k in ('lease_owner', 'lease_until', 'attempts')):
                return False
            c.execute("UPDATE intents SET attempts=MAX(attempts-1, 0), lease_until=NULL, lease_owner='', next_attempt_at=?, result_json=?, updated_at=?"
                      " WHERE id=?", ((now_utc() + timedelta(seconds=seconds)).isoformat(timespec='microseconds'),
                                      json.dumps({"note": note, **self.unknown_delivery(row)}), _ts(), intent_id))
        return True

    @staticmethod
    def unknown_delivery(intent) -> Dict[str, str]:
        """An earlier write of this intent may have taken effect and nothing has settled that yet: the recorded fact,
        or a network/server failure written before that fact existed without proof that it was unsent. A failed
        creation an owner edit put back in the queue keeps that record one level down, under ``previous``."""
        result = json.loads(intent['result_json'] or '{}')
        for record in (result, result.get('previous') or {}):
            if record.get('delivery') == 'unknown' or ('delivery' not in record and record.get('kind') in ('network', 'server')
                                                       and not record.get('unsent')):
                return {'delivery': 'unknown', 'delivery_error': record.get('delivery_error') or record.get('error') or ''}
        return {}

    @staticmethod
    def needs_reconciliation(intent) -> bool:
        return (intent['state'] in ('conflict', 'uncertain') or
                (intent['state'] == 'pending' and intent['kind'] in ('update', 'delete', 'rsvp')
                 and bool(Store.unknown_delivery(intent))))

    def disputed_events(self, calendar_ids) -> List[str]:
        """Events whose provider state is in doubt for availability: a conflict, an uncertain write, or a queued write
        that carries an unknown delivery (unknown_delivery's rule in SQL, on the record and under its ``previous``)."""
        owed = " OR ".join(
            f"json_extract(i.result_json,'{at}.delivery')='unknown' OR json_extract(i.result_json,'{at}.delivery') IS NULL"
            f" AND json_extract(i.result_json,'{at}.kind') IN ('network','server')"
            f" AND NOT COALESCE(json_extract(i.result_json,'{at}.unsent'), 0)" for at in ('$', '$.previous'))
        ids = tuple(dict.fromkeys(calendar_ids or ()))
        if not ids:
            return []
        marks = ','.join('?' for _ in ids)
        with self._conn() as c:
            rows = c.execute(
                f"SELECT e.id FROM events e WHERE e.calendar_id IN ({marks}) AND"
                " (e.sync_state='conflict' OR EXISTS (SELECT 1 FROM intents i"
                " WHERE i.event_id=e.id AND (i.state='uncertain' OR i.state='pending' AND (" + owed + "))))", ids).fetchall()
        return [row['id'] for row in rows]

    def settle_intent(self, intent_id: str, state: str, result: Optional[Dict[str, Any]] = None, retry_in_sec: Optional[int] = None) -> None:
        ts = _ts()
        next_at = (now_utc() + timedelta(seconds=retry_in_sec)).isoformat(timespec='microseconds') if retry_in_sec else None
        with self._conn() as c:
            c.execute("UPDATE intents SET state=?, result_json=?, lease_until=NULL, lease_owner='', next_attempt_at=?, updated_at=? WHERE id=?",
                      (state, json.dumps(result or {}, ensure_ascii=False, default=str), next_at, ts, intent_id))

    def intents_for_event(self, event_id: str) -> List[Dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM intents WHERE event_id=? ORDER BY rowid", (event_id,)).fetchall()
        return [dict(r) for r in rows]

    def delete_requested(self, event_id: str) -> bool:
        """Only the latest command's delete survives adapter failure; a later owner edit supersedes it."""
        with self._conn() as c:
            row = c.execute("SELECT kind FROM intents WHERE event_id=? AND state!='resolved' ORDER BY rowid DESC LIMIT 1",
                            (event_id,)).fetchone()
        return row is not None and row["kind"] == "delete"

    def owner_cancelled_received_date(self, event_id: str) -> bool:
        """A confirmed owner cancellation is different from an organizer's feed or a projection handover."""
        with self._conn() as c:
            row = c.execute("SELECT 1 FROM intents WHERE event_id=? AND kind='update' AND state='done'"
                            " AND json_extract(payload_json, '$.owner_cancelled_received_date')=1 LIMIT 1", (event_id,)).fetchone()
        return row is not None

    def restore_kept_date_moves(self, moves) -> None:
        """Undo only address choices this command still owns. Keep later independent content and notice history."""
        for move in moves:
            row = self.get_event(move['id'])
            if row and not row.get('master_id') and all(row.get(k) == v for k, v in move['after'].items()):
                self.update_event(row['id'], move['before'])

    def open_intents(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM intents WHERE state IN (?, ?) ORDER BY rowid LIMIT ?",
                             (INTENT_PENDING, "conflict", limit)).fetchall()
        return [dict(r) for r in rows]

    def intent_counts(self, active_only: bool = False) -> Dict[str, int]:
        # The frequently polled widget needs only unsettled counts. Keep the
        # complete history available to explicit status/diagnostic readers.
        where = (" WHERE i.state IN ('pending','conflict','failed','uncertain') AND (i.state!='failed'"
                 " OR i.kind='calendar' OR (EXISTS (SELECT 1 FROM events e WHERE e.id=i.event_id AND e.deleted_at IS NULL)"
                 " AND NOT EXISTS (SELECT 1 FROM intents later WHERE later.event_id=i.event_id AND later.rowid>i.rowid AND later.state='done')))"
                 if active_only else "")
        with self._conn() as c:
            rows = c.execute("SELECT i.state, COUNT(*) AS n FROM intents i" + where + " GROUP BY i.state").fetchall()
        return {r["state"]: int(r["n"]) for r in rows}

    def calendar_operations(self, limit=10):
        with self._conn() as c:
            rows = c.execute("SELECT id, state, account_id, calendar_id, payload_json, result_json FROM intents"
                             " WHERE kind='calendar' ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    # ── reminders ───────────────────────────────────────────────────

    def schedule_reminder(self, event_id: str, occurrence_start_utc: str, offset_min: int, fire_at_utc: str,
                          notice_id: str, recurrence_id: str = "") -> bool:
        ts = _ts()
        with self._conn() as c:
            cur = c.execute("INSERT OR IGNORE INTO reminders (id, event_id, occurrence_start_utc, recurrence_id, offset_min, fire_at_utc, notice_id, state, updated_at)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?, 'scheduled', ?)",
                            (new_id("rem"), event_id, occurrence_start_utc, recurrence_id, int(offset_min), fire_at_utc, notice_id, ts))
        return cur.rowcount > 0

    def legacy_reminder_settled(self, event_id: str, occurrence_start_utc: str, offset_min: int) -> bool:
        """An old moved reminder may already have been accepted; prefer a miss over a duplicate on upgrade."""
        with self._conn() as c:
            row = c.execute("SELECT 1 FROM reminders WHERE event_id=? AND occurrence_start_utc=? AND offset_min=?"
                            " AND recurrence_id='' AND state IN ('sent', 'unknown') LIMIT 1",
                            (event_id, occurrence_start_utc, offset_min)).fetchone()
        return row is not None

    def retire_legacy_waiting_series_reminders(self, except_events: Iterable[str] = ()) -> None:
        """Replace identity-less recurring queue entries before planning their replacements.

        A concurrent send reservation wins or loses this one SQLite write: when
        it wins the row is `unknown` and the planner's settled guard prevents a
        duplicate; when it loses the old row cannot be sent. Non-series rows
        retain their unchanged notice IDs.
        """
        with self._conn() as c:
            skipped = list(except_events)
            sql = ("DELETE FROM reminders WHERE recurrence_id='' AND state IN ('scheduled', 'no_channel')"
                   " AND event_id IN (SELECT id FROM events WHERE master_id='' AND (rrule != '' OR rdates != '' OR exdates != ''))")
            if skipped:
                sql += " AND event_id NOT IN (" + ",".join("?" for _ in skipped) + ")"
            c.execute(sql, skipped)

    def settled_reminders_for_split(self, event_id: str, first_original: str) -> List[Dict[str, Any]]:
        """Terminal history candidates; legacy rows lack the original slot, so the caller resolves them against exceptions."""
        with self._conn() as c:
            rows = c.execute("SELECT * FROM reminders WHERE event_id=? AND state IN ('sent', 'unknown')"
                             " AND (recurrence_id='' OR recurrence_id >= ?)",
                             (event_id, first_original)).fetchall()
        return [dict(row) for row in rows]

    def settled_reminders_for_date(self, event_id: str, slot: str) -> List[Dict[str, Any]]:
        """Terminal candidates for one slot, including old receipts with no slot identity."""
        with self._conn() as c:
            rows = c.execute("SELECT * FROM reminders WHERE event_id=? AND state IN ('sent','unknown')"
                             " AND recurrence_id IN ('', ?)", (event_id, slot)).fetchall()
        return [dict(row) for row in rows]

    def carry_settled_reminder(self, previous: Dict[str, Any], new_event_id: str, effective: str,
                               original: str, fire_at: str, notice_id: str) -> None:
        """Carry terminal custody across an address change, including a waiting destination."""
        prior_time = parse_stored(previous.get('occurrence_start_utc'))
        if previous.get('state') not in ('sent', 'unknown') or prior_time is None or parse_stored(effective) != prior_time:
            return  # A genuinely moved meeting has its own notification slot.
        with self._conn() as c:
            c.execute("INSERT INTO reminders (id, event_id, occurrence_start_utc, recurrence_id,"
                      " offset_min, fire_at_utc, notice_id, state, sent_at, detail, attempts, updated_at)"
                      " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                      " ON CONFLICT(notice_id) DO UPDATE SET state=excluded.state, sent_at=excluded.sent_at,"
                      " detail=excluded.detail, attempts=MAX(reminders.attempts,excluded.attempts), updated_at=excluded.updated_at"
                      " WHERE reminders.state IN ('scheduled','no_channel') AND reminders.event_id=excluded.event_id"
                      " AND reminders.occurrence_start_utc=excluded.occurrence_start_utc"
                      " AND reminders.recurrence_id=excluded.recurrence_id AND reminders.offset_min=excluded.offset_min",
                      (new_id("rem"), new_event_id, effective, original, previous["offset_min"], fire_at,
                       notice_id, previous["state"], previous["sent_at"], previous["detail"],
                       previous["attempts"], _ts()))

    def due_reminders(self, now: datetime, limit: Optional[int] = None, include_no_channel: bool = True) -> List[Dict[str, Any]]:
        """Snapshot every due row once; a fixed first page can starve a short upcoming event."""
        states = ("scheduled", "no_channel") if include_no_channel else ("scheduled",)
        marks = ",".join("?" for _ in states)
        with self._conn() as c:
            query = f"SELECT * FROM reminders WHERE state IN ({marks}) AND fire_at_utc <= ? ORDER BY fire_at_utc"
            if limit is not None:
                query += " LIMIT ?"
            rows = c.execute(query, (*states, iso_utc(now), *([limit] if limit is not None else []))).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _twin_notice(c, reminder_id: str):
        """Another series may have queued this very Google date before sync could settle a split.

        Resolve both reminder addresses (series + slot, or the date's own record) inside the send reservation.
        Only a nonempty Google instance ID in the same calendar, for the same hour and lead time, counts. A sent
        notice is preferred over an uncertain one: its receipt is what the reserving row takes.
        """
        return c.execute("""
            SELECT prior.state, prior.sent_at FROM reminders r
            JOIN events e ON (r.recurrence_id!='' AND e.master_id=r.event_id AND e.recurrence_id=r.recurrence_id)
                          OR (r.recurrence_id='' AND e.id=r.event_id AND e.master_id='')
            JOIN calendars cal ON cal.id=e.calendar_id AND cal.provider='google'
            JOIN events twin ON twin.calendar_id=e.calendar_id AND twin.external_id=e.external_id AND twin.id!=e.id
            JOIN reminders prior ON prior.event_id=CASE WHEN twin.master_id='' THEN twin.id ELSE twin.master_id END
                           AND prior.recurrence_id=CASE WHEN twin.master_id='' THEN '' ELSE twin.recurrence_id END
                           AND prior.occurrence_start_utc=r.occurrence_start_utc AND prior.offset_min=r.offset_min
            WHERE r.id=? AND e.external_id!='' AND e.recurrence_id!='' AND twin.recurrence_id!=''
              AND e.deleted_at IS NULL AND twin.deleted_at IS NULL AND prior.state IN ('sent','unknown')
            ORDER BY prior.state='sent' DESC LIMIT 1
        """, (reminder_id,)).fetchone()

    def reserve_reminder_send(self, reminder_ids: Sequence[str]) -> List[str]:
        """Mark a send's rows uncertain *before* HTTP, in one transaction; returns the ids reserved.

        A row a concurrent edit already removed, replanned or settled is left out, never re-sent."""
        if not reminder_ids:
            return []
        reserved: List[str] = []
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            for reminder_id in reminder_ids:
                twin = self._twin_notice(c, reminder_id)
                if twin:
                    if twin['state'] == 'sent':
                        # The twin's receipt: as a sent notice this row goes on with the date through a later split.
                        c.execute("UPDATE reminders SET state='sent', sent_at=?, detail=?, updated_at=?"
                                  " WHERE id=? AND state IN ('scheduled','no_channel')",
                                  (twin['sent_at'], 'напоминание уже отправлено для этой встречи Google', _ts(), reminder_id))
                    continue  # an in-flight reservation may yet return a retryable refusal
                result = c.execute("UPDATE reminders SET state='unknown', updated_at=? WHERE id=? AND state IN ('scheduled', 'no_channel')"
                                   " AND EXISTS (SELECT 1 FROM events e JOIN calendars c ON c.id=e.calendar_id"
                                   " JOIN accounts a ON a.id=c.account_id WHERE e.id=reminders.event_id AND e.master_id=''"
                                   " AND e.deleted_at IS NULL AND e.status!='cancelled' AND c.deleted_at IS NULL)",
                                   (_ts(), reminder_id))
                if result.rowcount == 1:
                    reserved.append(reminder_id)
            c.execute("COMMIT")
        return reserved

    def bump_reminder_attempt(self, reminder_id: str, detail: str = "") -> int:
        with self._conn() as c:
            c.execute("UPDATE reminders SET attempts=attempts+1, detail=?, updated_at=? WHERE id=?", (detail[:500], _ts(), reminder_id))
            row = c.execute("SELECT attempts FROM reminders WHERE id=?", (reminder_id,)).fetchone()
        return int(row["attempts"]) if row else 0

    def upcoming_reminders(self, now: datetime, limit: int = 20) -> List[Dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT r.*, e.title FROM reminders r LEFT JOIN events e ON e.id=r.event_id"
                             " WHERE r.state IN ('scheduled', 'no_channel', 'sent', 'unknown') AND r.fire_at_utc >= ? ORDER BY r.fire_at_utc LIMIT ?",
                             (iso_utc(now - timedelta(hours=1)), limit)).fetchall()
        return [dict(r) for r in rows]

    def unknown_reminder_count(self) -> int:
        """Durable uncertain sends remain visible after they leave the upcoming window."""
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM reminders WHERE state='unknown'").fetchone()[0])

    def mark_reminder(self, reminder_id: str, state: str, detail: str = "", *, only_waiting: bool = False) -> None:
        ts = _ts()
        with self._conn() as c:
            c.execute("UPDATE reminders SET state=?, detail=?, sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END, updated_at=? WHERE id=?"
                      + (" AND state IN ('scheduled','no_channel')" if only_waiting else ""),
                      (state, detail[:500], state, ts, ts, reminder_id))

    def withdraw_waiting_reminders(self, after: datetime, until: datetime, keep: Set[str], keep_events: Iterable[str] = ()) -> int:
        """Delete not-yet-attempted rows due in (after, until] whose notice the current plan no longer wants."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            rows = c.execute("SELECT id, notice_id, event_id FROM reminders WHERE state IN ('scheduled', 'no_channel') AND fire_at_utc > ? AND fire_at_utc <= ?",
                             (iso_utc(after), iso_utc(until))).fetchall()
            protected = set(keep_events)
            stale = [r["id"] for r in rows if r["notice_id"] not in keep and r["event_id"] not in protected]
            for reminder_id in stale:
                c.execute("DELETE FROM reminders WHERE id=? AND state IN ('scheduled', 'no_channel')", (reminder_id,))
            c.execute("COMMIT")
        return len(stale)

    def drop_scheduled_reminders(self) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM reminders WHERE state IN ('scheduled', 'no_channel')")

    def drop_reminders_for_occurrence(self, event_id: str, occurrence_start_utc: str) -> None:
        if not occurrence_start_utc:
            return
        with self._conn() as c:
            c.execute("DELETE FROM reminders WHERE event_id=? AND occurrence_start_utc=? AND state IN ('scheduled', 'no_channel')",
                      (event_id, occurrence_start_utc))

    def drop_reminders_for_slot(self, event_id: str, recurrence_id: str) -> None:
        """Waiting notices of one original slot of a series."""
        if not recurrence_id:
            return
        with self._conn() as c:
            c.execute("DELETE FROM reminders WHERE event_id=? AND recurrence_id=? AND state IN ('scheduled', 'no_channel')",
                      (event_id, recurrence_id))

    def drop_reminders_for(self, event_id: str, only_future: bool = True) -> None:
        with self._conn() as c:
            if only_future:
                c.execute("DELETE FROM reminders WHERE event_id=? AND state IN ('scheduled', 'no_channel')", (event_id,))
            else:
                c.execute("DELETE FROM reminders WHERE event_id=?", (event_id,))

    # ── sync state ──────────────────────────────────────────────────

    def get_sync_state(self, calendar_id: str) -> Dict[str, Any]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM sync_state WHERE calendar_id=?", (calendar_id,)).fetchone()
        return dict(row) if row else {"calendar_id": calendar_id, "cursor": "", "cursor_kind": "", "last_ok_at": None, "last_error": ""}

    def set_sync_state(self, calendar_id: str, **fields: Any) -> None:
        allowed = {"cursor", "cursor_kind", "window_start", "window_end", "last_ok_at", "last_error"}
        data = {k: v for k, v in fields.items() if k in allowed}
        data["updated_at"] = _ts()
        with self._conn() as c:
            c.execute("INSERT OR IGNORE INTO sync_state (calendar_id, updated_at) VALUES (?, ?)", (calendar_id, data["updated_at"]))
            sets = ", ".join(f"{k}=:{k}" for k in data)
            data["calendar_id"] = calendar_id
            c.execute(f"UPDATE sync_state SET {sets} WHERE calendar_id=:calendar_id", data)

    def counts(self) -> Dict[str, int]:
        with self._conn() as c:
            ev = c.execute("SELECT COUNT(*) FROM events WHERE deleted_at IS NULL").fetchone()[0]
            cal = c.execute("SELECT COUNT(*) FROM calendars WHERE deleted_at IS NULL").fetchone()[0]
        return {"events": int(ev), "calendars": int(cal)}
