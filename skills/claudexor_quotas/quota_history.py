"""Bounded local history of passive quota readings — SQLite, stdlib only.

The one writer is the skill's supervised collector; routes and the model tool
only read. The file lives in the skill's own state directory and holds, per
account and limit, runs of consecutive fresh readings from one source that
the collector watched without a gap:

    subject     a salted pseudonymous id (never the profile id, name or e-mail)
    series      harness | limit meaning | window seconds | model-scope digest
    source      the engine's reading source (e.g. codex_app_server)
    plan        plan evidence: the reading's own plan label and the account
                list's plan, both as reported (quota_summary.plan_evidence)
    ratio       the raw used ratio, unrounded
    resets_at   the reported reset (UTC epoch seconds) or NULL
    first_obs / last_obs    the source's own observation times
    n_obs       how many distinct observations the run holds
    first_seen / last_seen  when the collector first/last saw it reported fresh
    after_gap   1 when the watch broke between the previous run and this one
    after_correction   1 when content changed at the same observation time

and one row per collector sweep (time, ok, a short reason). Beside the runs,
one ``meta`` row per (subject, series, source) keeps the newest explicit reset
date that source reported (DATE_PREFIX keys; a date mark): its observation
time, the date and the last sweep that saw it. A reading without a usable
ratio still says when its cycle ends, so a later answer that omits the window
cannot revive an older date from the runs; a reading without a date leaves
the mark as it is (silence is not a refutation). An answer whose own reports
of one moment contradict each other marks that moment without a date (JSON
null): nothing older comes back for it, until a later delivery of it agrees.
Marks are dates only — never a value, a run, or an input of pace or forecast
— and live in the existing v2 key space, so an older skill reading this file
ignores them; the writer's date watermark (``dates_through``,
``dates_unmarked_until``: the end of any sweeps it did not write, where a run
may hold a date no mark does) is kept there too. Nothing else is written: no
raw response, no detail text, no identity, no credential.

A repeated cached reading (same source observation time and content) only moves
``last_seen`` while the watch of that source is unbroken; after a gap
(sightings further apart than SIGHTING_GAP_SEC, or any sweep since the last
sighting — a failed one, or one that did not see this source fresh and
numeric) the same reading opens a new run, so a returning cached timestamp
never bridges an outage or an individual stale, missing or unreadable
reading. Healthy sources in the same sweep are not affected.

Bounds, exactly: every PRUNE_EVERY_SWEEPS sweeps, runs last sighted more than
RETENTION_SEC ago are deleted and a longer run is trimmed to that window (its
first sighting, and its first observation when a later one repeats the value,
move up to the cutoff), as are sweeps and date marks; then at most MAX_RUNS runs,
MAX_SWEEPS sweeps and MAX_DATE_MARKS date marks are kept (marks removed a
whole account+window at a time, so no peer outlives a refutation it lost). After every sweep a file (with its write-ahead
log) above MAX_FILE_BYTES loses its oldest quarter of runs and gives the
freed pages back: a soft ceiling, checked after the sweep has written, and a
file still above it shrinks again at the next sweep. What a cap removed is
recorded as ``capped_before`` so a reader can say the history is shorter
than 14 days; date marks a cap removed are recorded apart as
``dates_capped_before`` (the newest sighting lost: "the calendar may miss
dates") and ``dates_capped_observed`` (the newest observation lost: a run's
date at or before it is no longer evidence, since a lost mark may have refuted
it).

Disk work belongs to the collector worker, with cooperative stop checks and
explicit atomic-operation admission. Stop request is not settlement; the
collector acknowledges settlement only after connections and leases close.

A file this skill cannot read is not moved, deleted or rebuilt over, and the
history is reported unavailable until the owner removes it. A file that is
not a SQLite database at all is never even opened: SQLite would delete the
write-ahead log beside it. Before each read and write only the schema and
salt are checked; no full integrity scan is run, so a damaged page is found
only when a query reaches it (that read reports the history unavailable, that
sweep is rolled back) and a sweep that never reaches it may still be written.
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
import os
import secrets
import sqlite3
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

try:  # the host loads plugin.py as a package: siblings are relative imports
    from . import quota_summary as qs
except ImportError:  # imported directly from the skill directory (tests)
    import quota_summary as qs  # type: ignore[no-redef]

HISTORY_FILE = "quota_history.sqlite3"
SCHEMA_VERSION = 2
RETENTION_SEC = 14 * 86400.0
MAX_RUNS = 200_000
MAX_SWEEPS = 20_000
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_READ_ROWS = 50_000
# Sweep times a read may carry for continuity checks: the whole sweep cap,
# so a week's chart (about 5 000 sweeps) is never cut short.
MAX_READ_SWEEPS = 20_000
# Pairs one read may ask the newest run of (a last-known value each).
MAX_LATEST_PAIRS = 2_000
# Sources one pair may hold a newest run for: each is resolved like a
# current reading's sources (they may disagree), never "newest wins".
MAX_SOURCES_PER_PAIR = 8
# Limits one roster account may be found to have in the history.
MAX_SERIES_PER_SUBJECT = 64
BUSY_TIMEOUT_MS = 250
PRUNE_EVERY_SWEEPS = 30
# Date marks: ``meta`` rows keyed DATE_PREFIX + subject + SEP + series + SEP +
# source. The value is JSON [observed_at, resets_at, seen_at, series, source];
# the key gives the bounded index range, the value the exact series and source.
DATE_PREFIX = "date\x1f"
DATE_SEP = "\x1f"
MAX_DATE_MARKS = 20_000
# Runs one source's pair is looked back over, newest first, for its newest
# explicit date that a date mark does not hold (a file written before marks,
# or by 0.14.0 since), and the rows one read may spend on that in all.
LEGACY_DATE_SCAN = 32
LEGACY_DATE_BUDGET = 1_024

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE run (
    id INTEGER PRIMARY KEY,
    subject TEXT NOT NULL,
    series TEXT NOT NULL,
    source TEXT NOT NULL,
    plan TEXT NOT NULL,
    ratio REAL NOT NULL,
    resets_at REAL,
    first_obs REAL NOT NULL,
    last_obs REAL NOT NULL,
    n_obs INTEGER NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    after_gap INTEGER NOT NULL,
    after_correction INTEGER NOT NULL
);
CREATE INDEX run_lookup ON run (subject, series, source, last_seen);
CREATE INDEX run_seen ON run (last_seen);
CREATE TABLE sweep (at REAL PRIMARY KEY, ok INTEGER NOT NULL, reason TEXT NOT NULL);
"""

_RUN_FIELDS = ("source, ratio, resets_at, plan, first_obs, last_obs, "
               "n_obs, first_seen, last_seen, after_gap, after_correction")

# SQLite words for a file that is not (or no longer) a readable history. Any
# other failure — a lock held by another writer, a full disk — is transient
# and must not cost the owner their history.
_CORRUPT_WORDS = ("malformed", "not a database", "no such table", "no such column",
                  "has no column named", "unknown history schema", "file is encrypted", "corrupt")


SQLITE_HEADER = b"SQLite format 3\x00"


class HistoryCorrupt(Exception):
    """The file exists but is not a history this skill can read. It is left
    untouched; the collector keeps nothing until the owner removes it."""


class HistoryStopped(Exception):
    """Stop requested before the next atomic disk operation was admitted."""


class StopControl:
    """Memory-only stop/commit admission. No lock is held during disk I/O.

    Stop is a request. An already admitted SQLite commit/maintenance operation
    may finish afterwards; settled is signalled by the collector only after
    its worker has closed the connection and released the cycle lease.

    A control made with a parent is stopped when either is, and setting it
    stops only itself: the collector gives each run one under its
    registration's. Both admit through the parent's gate, so a stop of
    either is ordered against every admission, as with one control.
    """
    def __init__(self, event: Optional[threading.Event] = None, *,
                 parent: Optional["StopControl"] = None):
        self.event = event or threading.Event()
        self._parent = parent
        self._gate = parent._gate if parent is not None else threading.Lock()
        self.settled = threading.Event()
        self.settled.set()

    def is_set(self) -> bool:
        return self.event.is_set() or (self._parent is not None and self._parent.is_set())

    def set(self) -> None:
        with self._gate:
            self.event.set()

    def check(self) -> None:
        if self.is_set():
            raise HistoryStopped()

    def admit(self) -> None:
        with self._gate:
            self.check()


def _commit(conn: sqlite3.Connection, control: StopControl) -> None:
    conn.set_progress_handler(None, 0)
    control.admit()
    conn.execute("COMMIT")


def _reclaim_free_pages(conn: sqlite3.Connection) -> None:
    """Give every free page back to the file system. The pragma frees one
    page per result row of zero columns, and CPython 3.11's cursor stops at
    the first such row (3.9 and 3.14 step on), so ``execute().fetchall()``
    would free a single page. ``executescript`` steps to the end everywhere;
    callers are in autocommit here, so its implicit COMMIT never applies."""
    conn.executescript("PRAGMA incremental_vacuum;")


def _is_corrupt(exc: BaseException) -> bool:
    if isinstance(exc, HistoryCorrupt):
        return True
    text = str(exc).lower()
    return isinstance(exc, sqlite3.DatabaseError) and any(word in text for word in _CORRUPT_WORDS)


def _run_of(row: Tuple[Any, ...]) -> qs.Run:
    return qs.Run(
        source=str(row[0]), ratio=float(row[1]),
        resets_at=None if row[2] is None else float(row[2]),
        plan=str(row[3]), first_obs=float(row[4]), last_obs=float(row[5]),
        n_obs=int(row[6]), first_seen=float(row[7]), last_seen=float(row[8]),
        after_gap=bool(row[9]),
        after_correction=bool(row[10]),
    )


def _date_key(subject: str, series: str, source: str) -> str:
    return DATE_PREFIX + subject + DATE_SEP + series + DATE_SEP + source


def _date_range(prefix: str) -> Tuple[str, str]:
    """[low, high) of the meta keys starting DATE_PREFIX + ``prefix``: an
    index range on the primary key (keys compare as UTF-8 bytes, and no
    character sorts above U+10FFFF). A range may also hold a longer series
    that shares the prefix; readers match the value's own series exactly."""
    low = DATE_PREFIX + prefix
    return low, low + "\U0010ffff"


def _date_json(observed: float, reset: Optional[float], seen: float, series: str, source: str) -> str:
    return json.dumps([observed, reset, seen, series, source], separators=(",", ":"))


def _date_value(text: Any) -> Optional[Tuple[float, Optional[float], float, str, str]]:
    """A date mark's value, or None when it is not one this skill wrote (it
    is then ignored and pruned, never read as corruption of the history).
    Its date is None when that observation of the source reported dates that
    contradict each other: no date, kept so that no older one comes back."""
    try:
        observed, reset, seen, series, source = json.loads(str(text))
        out = (float(observed), None if reset is None else float(reset), float(seen), str(series), str(source))
    except (TypeError, ValueError):
        return None
    finite = math.isfinite(out[0]) and math.isfinite(out[2]) and (out[1] is None or math.isfinite(out[1]))
    return out if finite else None


def _date_pair(key: str, parsed: Tuple[Any, ...]) -> Tuple[str, str]:
    """(subject, series) of a date mark: the account and window it dates."""
    return key[len(DATE_PREFIX):].split(DATE_SEP, 1)[0], str(parsed[3])


def _whole_pairs(marks: List[Tuple[float, str, float, Tuple[str, str]]], at_least: int
                 ) -> List[Tuple[float, str, float, Tuple[str, str]]]:
    """At least ``at_least`` of ``marks`` (sighting, key, observation, pair)
    to remove, a whole account+window at a time, the one sighted longest ago
    first: one source's mark never outlives the refutation another source's
    mark of the same window held, so nothing a cap removed is overruled by a
    peer it left behind."""
    if at_least <= 0:
        return []
    pairs: Dict[Tuple[str, str], List[Tuple[float, str, float, Tuple[str, str]]]] = {}
    for mark in marks:
        pairs.setdefault(mark[3], []).append(mark)
    out: List[Tuple[float, str, float, Tuple[str, str]]] = []
    for _seen, pair in sorted((max(m[0] for m in group), pair) for pair, group in pairs.items()):
        if len(out) >= at_least:
            break
        out.extend(pairs[pair])
    return out


def _dates_capped(conn: sqlite3.Connection, dropped: List[Tuple[Any, ...]]) -> None:
    """Record that a cap removed date marks before their nominal retention:
    the newest sighting among them (``dates_capped_before``: the calendar may
    miss dates) and the newest observation (``dates_capped_observed``: a run's
    date observed at or before it may have been refuted by a lost mark). The
    calendar's own loss markers, apart from the numerical ``capped_before``."""
    for name, value in (("dates_capped_before", max((mark[0] for mark in dropped), default=math.nan)),
                        ("dates_capped_observed", max((mark[2] for mark in dropped), default=math.nan))):
        if not math.isfinite(value):
            continue
        previous = conn.execute("SELECT value FROM meta WHERE key=?", (name,)).fetchone()
        try:
            value = max(value, float(previous[0])) if previous else value
        except ValueError:
            pass
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (name, repr(value)))


def _meta_float(text: Any) -> Optional[float]:
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _answer_dates(readings: Iterable[qs.Reading], swept_at: float
                  ) -> List[Tuple[Tuple[str, str, str, str, float], Optional[float]]]:
    """One answer's explicit dates, one per (account, limit, source,
    observation to the microsecond), whatever the order of its rows, reduced
    by the readers' own rule (qs.one_moment): the date they agree on, None
    when they contradict each other — so a stored moment means what the
    answer meant before it was stored."""
    found: Dict[Tuple[str, str, str, str, int], List[float]] = {}
    observed_at: Dict[Tuple[str, str, str, str, int], float] = {}
    for reading in readings:
        if reading.resets_at is None or reading.observed_at is None:
            continue
        observed, reset = float(reading.observed_at), float(reading.resets_at)
        if not (math.isfinite(observed) and math.isfinite(reset)) or observed > swept_at + qs.FUTURE_SKEW_SEC:
            continue
        moment = (reading.harness, reading.subject_id, reading.key, reading.source, qs.tick(observed))
        found.setdefault(moment, []).append(reset)
        observed_at.setdefault(moment, observed)
    return [(moment[:4] + (observed_at[moment],), qs.one_moment(resets)) for moment, resets in sorted(found.items())]


def _fair_quotas(counts: Dict[Tuple[str, str], int], budget: int) -> Dict[Tuple[str, str], int]:
    """Max-min fair allocation of ``budget`` rows across pairs by count.

    Pairs that fit within the current fair share keep every row so empty or
    lighter pairs never starve active ones; any surplus redistributes across
    larger pairs and the sum never exceeds ``budget``.
    """
    quotas: Dict[Tuple[str, str], int] = {}
    rem_budget = max(0, int(budget))
    ordered = sorted(counts.items(), key=lambda item: (item[1], item[0]))
    rem_pairs = len(ordered)
    for pair, cnt in ordered:
        if rem_budget <= 0 or cnt <= 0:
            quotas[pair] = 0
        else:
            take = min(cnt, max(1, rem_budget // rem_pairs))
            quotas[pair] = take
            rem_budget -= take
        rem_pairs -= 1
    return quotas


class HistoryStore:
    def __init__(self, directory: Path):
        self.path = Path(directory) / HISTORY_FILE
        self._sweeps_until_prune = 0

    # -- connections -------------------------------------------------------

    def _not_a_database(self) -> str:
        """Why the file must not be handed to SQLite at all, or ''.

        Opening a file that is not a database read-write makes SQLite delete
        the write-ahead log beside it — evidence the owner may want to keep.
        So a file without the SQLite header, or an empty one with a log
        beside it, is refused before any connection is made.
        """
        try:
            with open(self.path, "rb") as handle:
                head = handle.read(len(SQLITE_HEADER))
        except FileNotFoundError:
            return ""
        if head == SQLITE_HEADER:
            return ""
        if not head and not os.path.exists(str(self.path) + "-wal"):
            return ""  # an empty file: nothing to keep, a new history may start
        return "history unreadable: not a SQLite database"

    def _connect(self, create: bool, *, preflight: bool = False) -> sqlite3.Connection:
        mode = "rwc" if create else "ro"
        uri = f"file:{urllib.parse.quote(str(self.path))}?mode={mode}"
        # Schema-only preflight of a checkpointed file must not create WAL/SHM
        # sidecars merely to reject it. Never use immutable for the actual
        # history view: a concurrent writer may have opened a WAL meanwhile.
        if preflight and not os.path.exists(str(self.path) + "-wal"):
            uri += "&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0,
                               isolation_level=None, check_same_thread=True)
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        if not create:
            conn.execute("PRAGMA query_only=ON")
        return conn

    @staticmethod
    def _validate(conn: sqlite3.Connection) -> Dict[str, str]:
        """Validate the whole schema and salt, even for an empty request/sweep."""
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise HistoryCorrupt("unknown history schema version")
        expected = {
            "meta": [("key", "TEXT", 0, 1), ("value", "TEXT", 1, 0)],
            "run": [("id", "INTEGER", 0, 1)] + [
                (name, kind, 0 if name == "resets_at" else 1, 0)
                for name, kind in (
                    ("subject", "TEXT"), ("series", "TEXT"), ("source", "TEXT"),
                    ("plan", "TEXT"), ("ratio", "REAL"), ("resets_at", "REAL"),
                    ("first_obs", "REAL"), ("last_obs", "REAL"), ("n_obs", "INTEGER"),
                    ("first_seen", "REAL"), ("last_seen", "REAL"),
                    ("after_gap", "INTEGER"), ("after_correction", "INTEGER"))],
            "sweep": [("at", "REAL", 0, 1), ("ok", "INTEGER", 1, 0),
                      ("reason", "TEXT", 1, 0)],
        }
        tables = set(conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                  "AND name NOT LIKE 'sqlite_%'"))
        if tables != {(name,) for name in expected}:
            raise HistoryCorrupt("unknown history schema tables")
        for table, fields in expected.items():
            actual = [(row[1], row[2].upper(), row[3], row[5])
                      for row in conn.execute(f"PRAGMA table_info({table})")]
            if actual != fields:
                raise HistoryCorrupt("unknown history schema columns")
        for index, fields in (("run_lookup", ["subject", "series", "source", "last_seen"]),
                              ("run_seen", ["last_seen"])):
            if [row[2] for row in conn.execute(f"PRAGMA index_info({index})")] != fields:
                raise HistoryCorrupt("unknown history schema indexes")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' LIMIT 1").fetchone():
            raise HistoryCorrupt("unknown history schema triggers")
        # Only the keys this skill reads; date marks share the table and are
        # read by their own bounded ranges, never on every open.
        meta = dict(conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('salt', 'capped_before', 'dates_capped_before', "
            "'dates_capped_observed', 'dates_through', 'dates_unmarked_until')"))
        salt = meta.get("salt", "")
        if not isinstance(salt, str) or len(salt) != 32 or any(c not in "0123456789abcdef" for c in salt):
            raise HistoryCorrupt("history file has invalid salt")
        return meta

    def _open_writer(self, control: StopControl) -> sqlite3.Connection:
        control.check()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        refused = self._not_a_database()
        if refused:
            raise HistoryCorrupt(refused)
        new = not self.path.exists() or self.path.stat().st_size == 0
        if not new:
            # Refuse unsupported files before opening them read-write. A ro
            # connection reads committed WAL too; immutable=1 would miss it.
            reader = self._connect(create=False, preflight=True)
            try:
                new = (reader.execute("PRAGMA user_version").fetchone()[0] == 0
                       and not reader.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone())
                if not new:
                    self._validate(reader)
            finally:
                reader.close()
        control.admit()
        conn = self._connect(create=True)
        try:
            if new:
                tables = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
                if tables:
                    raise HistoryCorrupt("unknown history schema (tables without a version)")
                # auto_vacuum only takes effect before the first table exists.
                control.admit()
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                control.admit()
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _SCHEMA.split(";"):
                        if statement.strip():
                            control.check()
                            conn.execute(statement)
                    conn.execute("INSERT INTO meta (key, value) VALUES ('salt', ?)",
                                 (secrets.token_hex(16),))
                    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    _commit(conn, control)
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            self._validate(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            return conn
        except BaseException:
            conn.close()
            raise

    # -- writer ------------------------------------------------------------

    def record_sweep(self, readings: Iterable[qs.Reading], swept_at: float,
                     ok: bool, reason: str, *, control: Optional[StopControl] = None,
                     dates: Iterable[qs.Reading] = ()) -> Dict[str, Any]:
        """Store one collector sweep in one transaction. Returns counters.
        ``dates`` are the readings whose explicit reset date is kept as a date
        mark (qs.date_evidence), in the same transaction.

        Any failure propagates and the sweep is simply not recorded (a gap,
        never an invented point). A file that is not a readable history
        raises :class:`HistoryCorrupt` and is left untouched.
        """
        rows = list(readings)
        marks = list(dates)
        try:
            return self._record(rows, swept_at, ok, reason, control or StopControl(), marks)
        except HistoryCorrupt:
            raise
        except Exception as exc:
            if _is_corrupt(exc):
                raise HistoryCorrupt(f"history unreadable: {type(exc).__name__}") from exc
            raise

    def _record(self, readings: List[qs.Reading], swept_at: float, ok: bool,
                reason: str, control: StopControl,
                dates: Optional[List[qs.Reading]] = None) -> Dict[str, Any]:
        counts = {"inserted": 0, "extended": 0, "seen": 0, "out_of_order": 0, "pruned": 0,
                  "dated": 0}
        conn = self._open_writer(control)
        try:
            salt = conn.execute("SELECT value FROM meta WHERE key='salt'").fetchone()
            if not salt or not salt[0]:
                raise HistoryCorrupt("history file has no salt")
            salt = str(salt[0])
            conn.execute("BEGIN IMMEDIATE")
            conn.set_progress_handler(lambda: int(control.is_set()), 1000)
            try:
                # The newest earlier sweep, good or failed. A run whose last
                # sighting is older than it was not seen by that sweep.
                earlier = conn.execute(
                    "SELECT max(at) FROM sweep WHERE at<?", (swept_at,),
                ).fetchone()[0]
                last_sweep = None if earlier is None else float(earlier)
                self._date_watermark(conn, last_sweep, swept_at)
                for reading in readings:
                    control.check()
                    self._upsert(conn, salt, reading, swept_at, last_sweep, counts)
                for moment, reset in _answer_dates(dates or (), swept_at):
                    control.check()
                    self._mark_date(conn, salt, moment, reset, swept_at, counts)
                conn.execute("INSERT OR REPLACE INTO sweep (at, ok, reason) VALUES (?, ?, ?)",
                             (swept_at, 1 if ok else 0, str(reason or "")[:64]))
                self._sweeps_until_prune -= 1
                if self._sweeps_until_prune <= 0:
                    counts["pruned"] = self._prune(conn, swept_at)
                    self._sweeps_until_prune = PRUNE_EVERY_SWEEPS
                _commit(conn, control)
            except BaseException:
                conn.set_progress_handler(None, 0)
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                self._sweeps_until_prune = 0
                raise
            if counts["pruned"]:
                control.admit()
                _reclaim_free_pages(conn)
            if self._file_bytes() > MAX_FILE_BYTES:
                counts["pruned"] += self._shrink(conn, control)
        finally:
            conn.close()
        return counts

    def _upsert(self, conn: sqlite3.Connection, salt: str, reading: qs.Reading,
                swept_at: float, last_sweep: Optional[float], counts: Dict[str, int]) -> None:
        subject = qs.pseudo_id(salt, reading.harness, reading.subject_id)
        found = conn.execute(
            f"SELECT id, {_RUN_FIELDS} FROM run WHERE subject=? AND series=? AND source=? "
            "ORDER BY last_seen DESC, id DESC LIMIT 1",
            (subject, reading.key, reading.source),
        ).fetchone()
        observed = float(reading.observed_at)
        gap = False
        correction = False
        if found is not None:
            run_id, prev = found[0], _run_of(found[1:])
            # A break in this source's watch: sightings too far apart, or a
            # sweep since its last sighting (failed, or one that did not see
            # it fresh and numeric) — even when the rest of that sweep was
            # healthy and the host now reports the very same cached reading.
            gap = (swept_at - prev.last_seen > qs.SIGHTING_GAP_SEC
                   or (last_sweep is not None and last_sweep > prev.last_seen + 1e-6))
            if observed < prev.last_obs - 1e-6:
                counts["out_of_order"] += 1
                return
            correction = abs(observed - prev.last_obs) <= 1e-6 and not qs.same_content(prev, reading)
            if not gap and not correction and abs(observed - prev.last_obs) <= 1e-6:
                # The same observation read again while the watch is
                # unbroken: the host still vouches for it. Not a new point.
                conn.execute("UPDATE run SET last_seen=max(last_seen, ?) WHERE id=?",
                             (swept_at, run_id))
                counts["seen"] += 1
                return
            nxt = qs.Run(
                source=reading.source, ratio=float(reading.ratio), resets_at=reading.resets_at,
                plan=reading.plan_key, first_obs=observed, last_obs=observed, n_obs=1,
                first_seen=swept_at, last_seen=swept_at, after_gap=gap, after_correction=correction,
            )
            if qs.extends(prev, nxt):
                conn.execute(
                    "UPDATE run SET last_obs=?, n_obs=n_obs+1, last_seen=?, resets_at=? WHERE id=?",
                    (observed, swept_at, reading.resets_at, run_id),
                )
                counts["extended"] += 1
                return
        conn.execute(
            "INSERT INTO run (subject, series, source, plan, ratio, resets_at, "
            "first_obs, last_obs, n_obs, first_seen, last_seen, after_gap, after_correction) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
            (subject, reading.key, reading.source, reading.plan_key, float(reading.ratio),
             reading.resets_at, observed, observed, swept_at, swept_at, int(gap), int(correction)),
        )
        counts["inserted"] += 1

    def _mark_date(self, conn: sqlite3.Connection, salt: str,
                   moment: Tuple[str, str, str, str, float], reset: Optional[float],
                   swept_at: float, counts: Dict[str, int]) -> None:
        """Keep the newest explicit date of this source: an older observation
        never replaces a newer one; this sweep's delivery of the same
        observation replaces it (a correction, or the same date seen again);
        ``reset`` None says this answer's reports of that moment contradict
        each other (_answer_dates). A reading without a date is never passed."""
        harness, subject_id, series, source, observed = moment
        subject = qs.pseudo_id(salt, harness, subject_id)
        key = _date_key(subject, series, source)
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        prev = _date_value(row[0]) if row is not None else None
        if prev is not None and prev[3] == series and prev[4] == source and qs.tick(observed) < qs.tick(prev[0]):
            return  # older to the microsecond: a replay never overwrites a newer moment
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (key, _date_json(observed, reset, swept_at, series, source)))
        counts["dated"] += 1

    @staticmethod
    def _date_watermark(conn: sqlite3.Connection, last_sweep: Optional[float], swept_at: float) -> None:
        """Where a run's date may be held by no mark. This writer marks every
        dated reading it records, so only sweeps it did not write — the
        history's before it, or an older skill's since (a rollback) — can
        leave one: ``dates_through`` is this writer's latest sweep, and a
        sweep found after it moves ``dates_unmarked_until`` to that sweep."""
        found = dict(conn.execute("SELECT key, value FROM meta WHERE key IN "
                                  "('dates_through', 'dates_unmarked_until')"))
        through, unmarked = _meta_float(found.get("dates_through")), _meta_float(found.get("dates_unmarked_until"))
        if last_sweep is not None and (through is None or last_sweep > through + 1e-6):
            unmarked = last_sweep if unmarked is None else max(unmarked, last_sweep)
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('dates_unmarked_until', ?)",
                         (repr(unmarked),))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('dates_through', ?)",
                     (repr(swept_at if through is None else max(through, swept_at)),))

    def _prune_dates(self, conn: sqlite3.Connection, cutoff: float) -> None:
        """Date marks last seen before ``cutoff`` (or unreadable) go, then the
        oldest beyond MAX_DATE_MARKS."""
        stale: List[str] = []
        kept: List[Tuple[float, str, float, Tuple[str, str]]] = []
        for key, value in conn.execute(
                "SELECT key, value FROM meta WHERE key>=? AND key<?", _date_range("")):
            parsed = _date_value(value)
            if parsed is None or parsed[2] < cutoff:
                stale.append(key)
            else:
                kept.append((parsed[2], key, parsed[0], _date_pair(key, parsed)))
        if len(kept) > MAX_DATE_MARKS:
            dropped = _whole_pairs(kept, len(kept) - MAX_DATE_MARKS)
            stale.extend(key for _seen, key, _obs, _pair in dropped)
            _dates_capped(conn, dropped)
        conn.executemany("DELETE FROM meta WHERE key=?", [(key,) for key in stale])

    def _drop_oldest_dates(self, conn: sqlite3.Connection, share: int = 4) -> None:
        """The file cap's share of the date marks: the oldest quarter."""
        rows = []
        for key, value in conn.execute("SELECT key, value FROM meta WHERE key>=? AND key<?", _date_range("")):
            parsed = _date_value(value)
            rows.append((parsed[2], key, parsed[0], _date_pair(key, parsed)) if parsed
                        else (-math.inf, key, -math.inf, (key, "")))
        drop = _whole_pairs(rows, len(rows) // share)
        if drop:
            _dates_capped(conn, drop)
        conn.executemany("DELETE FROM meta WHERE key=?", [(key,) for _seen, key, _obs, _pair in drop])

    def _prune(self, conn: sqlite3.Connection, now: float) -> int:
        cutoff = now - RETENTION_SEC
        removed = conn.execute("DELETE FROM run WHERE last_seen < ?", (cutoff,)).rowcount
        # A run still sighted keeps no older sighting than the cutoff, and no
        # older observation when a later one repeats its value (the value at
        # the cutoff is then known). A single observation keeps its own time.
        conn.execute("UPDATE run SET first_obs = max(first_obs, ?) "
                     "WHERE first_obs < ? AND last_obs >= ?", (cutoff, cutoff, cutoff))
        conn.execute("UPDATE run SET first_seen = ? WHERE first_seen < ?", (cutoff, cutoff))
        conn.execute("DELETE FROM sweep WHERE at < ?", (cutoff,))
        self._prune_dates(conn, cutoff)
        total = conn.execute("SELECT count(*) FROM run").fetchone()[0]
        if total > MAX_RUNS:
            removed += self._drop_oldest(conn, total - MAX_RUNS)
        sweeps = conn.execute("SELECT count(*) FROM sweep").fetchone()[0]
        if sweeps > MAX_SWEEPS:
            conn.execute(
                "DELETE FROM sweep WHERE at IN (SELECT at FROM sweep ORDER BY at ASC LIMIT ?)",
                (sweeps - MAX_SWEEPS,),
            )
        return max(0, removed)

    def _drop_oldest(self, conn: sqlite3.Connection, count: int) -> int:
        edge = conn.execute(
            "SELECT max(last_seen) FROM (SELECT last_seen FROM run ORDER BY last_seen ASC LIMIT ?)",
            (count,),
        ).fetchone()[0]
        removed = conn.execute(
            "DELETE FROM run WHERE id IN (SELECT id FROM run ORDER BY last_seen ASC LIMIT ?)",
            (count,),
        ).rowcount
        if edge is not None:
            previous = conn.execute("SELECT value FROM meta WHERE key='capped_before'").fetchone()
            value = max(float(edge), float(previous[0])) if previous else float(edge)
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('capped_before', ?)",
                         (repr(value),))
        return removed

    def _file_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += os.path.getsize(str(self.path) + suffix)
            except OSError:
                pass
        return total

    def _shrink(self, conn: sqlite3.Connection, control: StopControl) -> int:
        """The file cap: drop the oldest quarter of the runs and give the
        pages back. Rare by construction — the row cap normally binds first.
        A soft ceiling: it acts after a sweep has written, and a file still
        above the cap (a reader holding the log) shrinks again next sweep."""
        control.check()
        conn.execute("BEGIN IMMEDIATE")
        conn.set_progress_handler(lambda: int(control.is_set()), 1000)
        try:
            total = conn.execute("SELECT count(*) FROM run").fetchone()[0]
            removed = self._drop_oldest(conn, max(1, total // 4)) if total else 0
            self._drop_oldest_dates(conn)
            _commit(conn, control)
        except BaseException:
            conn.set_progress_handler(None, 0)
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        control.admit()
        _reclaim_free_pages(conn)
        control.admit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return removed

    # -- reader ------------------------------------------------------------

    def read(self, requests: Callable[[str], Dict[Tuple[str, str], float]],
             now: float, *, max_rows: Optional[int] = None,
             latest: Optional[Callable[[str], Iterable[Tuple[str, str]]]] = None,
             roster: Optional[Callable[[str], Iterable[str]]] = None,
             chart_series: Optional[Tuple[str, float]] = None,
             date_pairs: Optional[Callable[[str], Iterable[Tuple[str, str]]]] = None) -> qs.HistoryView:
        """A read-only view. ``requests(salt)`` names the (subject, series)
        pairs wanted and the oldest last sighting worth reading for each;
        ``latest(salt)`` names pairs whose newest kept run per source is
        wanted, whatever its age; ``roster(salt)`` names subjects whose every
        recorded series is wanted that way (the current roster when no
        reading names its limits). Both are bounded: at most MAX_LATEST_PAIRS
        pairs, MAX_SOURCES_PER_PAIR sources each, MAX_SERIES_PER_SUBJECT
        series per roster subject, every row an indexed lookup.
        ``date_pairs(salt)`` names pairs wanted for their date evidence only
        (date marks, the newest dated run per source; never ``latest``), in
        the MAX_LATEST_PAIRS left over. Never creates, repairs or writes the file."""
        if not self.path.is_file():
            return qs.HistoryView(state="empty")
        try:
            refused = self._not_a_database()
        except OSError as exc:
            return qs.HistoryView(state="unavailable", error=f"history unreadable: {type(exc).__name__}")
        if refused:
            return qs.HistoryView(state="unavailable", error=refused)
        try:
            preflight = self._connect(create=False, preflight=True)
            try:
                self._validate(preflight)
            finally:
                preflight.close()
        except (sqlite3.Error, HistoryCorrupt) as exc:
            return qs.HistoryView(state="unavailable", error=f"history unreadable: {type(exc).__name__}")
        try:
            conn = self._connect(create=False)
        except sqlite3.Error as exc:
            return qs.HistoryView(state="unavailable", error=f"history unreadable: {type(exc).__name__}")
        try:
            conn.execute("BEGIN")
            meta = self._validate(conn)
            salt = str(meta.get("salt") or "")
            view = qs.HistoryView(state="ok", salt=salt)
            try:
                lost = float(meta.get("dates_capped_before") or "nan")
            except ValueError:
                lost = math.nan
            # Marks a cap removed within the nominal retention: dates may be
            # missing from the calendar (never the numerical history's cap).
            view.calendar_partial = math.isfinite(lost) and lost >= now - RETENTION_SEC
            try:
                lost_observed = float(meta.get("dates_capped_observed") or "nan")
            except ValueError:
                lost_observed = math.nan
            view.dates_lost_observed = lost_observed if math.isfinite(lost_observed) else None
            if meta.get("capped_before"):
                try:
                    view.capped_before = float(meta["capped_before"])
                except ValueError:
                    view.capped_before = None
            last = conn.execute("SELECT at, ok, reason FROM sweep ORDER BY at DESC LIMIT 1").fetchone()
            if last is None:
                view.state = "empty"
            else:
                view.last_sweep_at = float(last[0])
                view.last_sweep_ok = bool(last[1])
                view.last_sweep_reason = str(last[2] or "")
            first = conn.execute("SELECT min(at) FROM sweep").fetchone()[0]
            view.collecting_since = None if first is None else float(first)
            # Runs sighted up to here may hold a date no mark does: sweeps this
            # skill's writer did not write (_date_watermark), including any
            # an older skill wrote after this writer's latest one.
            unmarked = _meta_float(meta.get("dates_unmarked_until"))
            through = _meta_float(meta.get("dates_through"))
            if view.last_sweep_at is not None and (through is None or view.last_sweep_at > through + 1e-6):
                unmarked = view.last_sweep_at if unmarked is None else max(unmarked, view.last_sweep_at)
            failed = conn.execute("SELECT at FROM sweep WHERE ok=0 ORDER BY at DESC LIMIT 1").fetchone()
            view.last_failed_at = None if failed is None else float(failed[0])
            oldest = conn.execute("SELECT min(first_obs) FROM run").fetchone()[0]
            view.oldest_at = None if oldest is None else float(oldest)
            view.watched_since, view.watched_since_exact = self._unbroken_watch(conn, now)
            wanted = requests(salt) if salt else {}
            # The displayed history includes previously recorded subjects,
            # even when the current roster no longer contains them. This
            # says nothing about when they were removed: the schema stores
            # quota observations, not historical rosters. Bounded read only;
            # neither a schema change nor a new writer/index is needed.
            if chart_series is not None:
                series, since = chart_series
                subjects = conn.execute(
                    "SELECT DISTINCT subject FROM run WHERE series=? LIMIT ?",
                    (series, MAX_LATEST_PAIRS + 1)).fetchall()
                if len(subjects) > MAX_LATEST_PAIRS:
                    view.truncated = True
                    view.truncated_at[series] = math.inf
                for (subject,) in subjects[:MAX_LATEST_PAIRS]:
                    pair = (str(subject), series)
                    wanted[pair] = min(wanted.get(pair, float(since)), float(since))
            if wanted:
                # Read before the runs: a sweep committed in between can only
                # make a run newer than this list, never older.
                view.sweeps_from = min(float(since) for since in wanted.values())
                sweep_rows = conn.execute(
                    "SELECT at, ok FROM sweep WHERE at>=? ORDER BY at DESC LIMIT ?",
                    (view.sweeps_from, MAX_READ_SWEEPS)).fetchall()[::-1]
                view.sweeps = [float(at) for at, _ok in sweep_rows]
                view.sweep_ok = [bool(ok) for _at, ok in sweep_rows]
                if len(view.sweeps) >= MAX_READ_SWEEPS:
                    # The newest are kept; nothing is claimed before them.
                    view.sweeps_from = view.sweeps[0]
                    view.truncated = True
                    for series in {s for _sub, s in wanted}:
                        view.truncated_at[series] = max(
                            view.truncated_at.get(series, -math.inf), view.sweeps_from
                        )
            budget = max(1, int(MAX_READ_ROWS if max_rows is None else max_rows))
            ordered = sorted(wanted.items())
            chart_key = chart_series[0] if chart_series is not None else None
            typical_since = qs.typical_history_since(now)
            pace_since = qs.rate_since(now)
            collected: Dict[Tuple[str, str], List[Tuple[int, qs.Run]]] = {
                pair: [] for pair, _since in ordered
            }

            def read_pass(specs: List[Tuple[Tuple[str, str], float, Optional[float]]]) -> None:
                nonlocal budget
                if not specs:
                    return
                counts: Dict[Tuple[str, str], int] = {}
                for pair, lo, hi in specs:
                    subject, series = pair
                    if hi is None:
                        cnt = conn.execute(
                            "SELECT count(*) FROM run WHERE subject=? AND series=? AND last_seen>=?",
                            (subject, series, lo),
                        ).fetchone()[0]
                    else:
                        cnt = conn.execute(
                            "SELECT count(*) FROM run WHERE subject=? AND series=? "
                            "AND last_seen>=? AND last_seen<?",
                            (subject, series, lo, hi),
                        ).fetchone()[0]
                    counts[pair] = int(cnt)
                quotas = _fair_quotas(counts, budget)
                for pair, lo, hi in specs:
                    cnt = counts[pair]
                    if cnt <= 0:
                        continue
                    subject, series = pair
                    take = quotas[pair]
                    rows = []
                    if take > 0:
                        if hi is None:
                            rows = conn.execute(
                                f"SELECT id, {_RUN_FIELDS} FROM run WHERE subject=? AND series=? "
                                "AND last_seen>=? ORDER BY first_seen DESC, id DESC LIMIT ?",
                                (subject, series, lo, take),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                f"SELECT id, {_RUN_FIELDS} FROM run WHERE subject=? AND series=? "
                                "AND last_seen>=? AND last_seen<? ORDER BY first_seen DESC, id DESC LIMIT ?",
                                (subject, series, lo, hi, take),
                            ).fetchall()
                        budget -= len(rows)
                        for row in rows:
                            collected[pair].append((int(row[0]), _run_of(row[1:])))
                    if take < cnt:
                        view.truncated = True
                        if rows:
                            last_id = int(rows[-1][0])
                            last_first_seen = _run_of(rows[-1][1:]).first_seen
                            if hi is None:
                                dropped_at = conn.execute(
                                    "SELECT max(last_seen) FROM run WHERE subject=? AND series=? "
                                    "AND last_seen>=? AND (first_seen<? OR (first_seen=? AND id<?))",
                                    (subject, series, lo, last_first_seen, last_first_seen, last_id),
                                ).fetchone()[0]
                            else:
                                dropped_at = conn.execute(
                                    "SELECT max(last_seen) FROM run WHERE subject=? AND series=? "
                                    "AND last_seen>=? AND last_seen<? "
                                    "AND (first_seen<? OR (first_seen=? AND id<?))",
                                    (subject, series, lo, hi, last_first_seen, last_first_seen, last_id),
                                ).fetchone()[0]
                        elif hi is None:
                            dropped_at = conn.execute(
                                "SELECT max(last_seen) FROM run WHERE subject=? AND series=? "
                                "AND last_seen>=?",
                                (subject, series, lo),
                            ).fetchone()[0]
                        else:
                            dropped_at = conn.execute(
                                "SELECT max(last_seen) FROM run WHERE subject=? AND series=? "
                                "AND last_seen>=? AND last_seen<?",
                                (subject, series, lo, hi),
                            ).fetchone()[0]
                        if dropped_at is not None:
                            view.truncated_at[series] = max(
                                view.truncated_at.get(series, -math.inf), float(dropped_at)
                            )

            # Two-pass bounded read within the same row cap: protect fresh
            # calculation windows first (48h for the charted series, trailing
            # hour for other series), then spend the remaining budget on older
            # chart/calibration history and left-edge seeds.
            pass1: List[Tuple[Tuple[str, str], float, Optional[float]]] = []
            pass2: List[Tuple[Tuple[str, str], float, Optional[float]]] = []
            for pair, since in ordered:
                floor = typical_since if pair[1] == chart_key else pace_since
                p1_since = max(float(since), floor)
                pass1.append((pair, p1_since, None))
                if float(since) < p1_since:
                    pass2.append((pair, float(since), p1_since))
            read_pass(pass1)
            read_pass(pass2)
            for pair, _since in ordered:
                items = collected[pair]
                items.sort(key=lambda item: (item[1].first_seen, item[0]))
                view.runs[pair] = [run for _row_id, run in items]
            if chart_key is not None:
                for (subject, series), since in ordered:
                    if series != chart_key:
                        continue
                    if budget <= 0:
                        if view.truncated:
                            break
                        if conn.execute(
                            "SELECT 1 FROM run WHERE subject=? AND series=? AND last_seen<? LIMIT 1",
                            (subject, series, float(since)),
                        ).fetchone() is not None:
                            view.truncated = True
                            break
                        continue
                    # Seed a carry at the left edge from the newest older
                    # run of each source, never from an observation after it.
                    sources = conn.execute(
                        "SELECT DISTINCT source FROM run WHERE subject=? AND series=? LIMIT ?",
                        (subject, series, MAX_SOURCES_PER_PAIR + 1)).fetchall()
                    if len(sources) > MAX_SOURCES_PER_PAIR:
                        view.truncated = True
                    seeds = []
                    for (source,) in sources[:MAX_SOURCES_PER_PAIR]:
                        seed = conn.execute(
                            f"SELECT {_RUN_FIELDS} FROM run WHERE subject=? AND series=? "
                            "AND source=? AND last_seen<? ORDER BY last_seen DESC, id DESC LIMIT 1",
                            (subject, series, source, float(since))).fetchone()
                        if seed is not None:
                            if budget <= 0:
                                view.truncated = True
                                break
                            seeds.append(_run_of(seed))
                            budget -= 1
                    if seeds:
                        view.runs[(subject, series)] = seeds + view.runs[(subject, series)]
            # The pairs 0.14.0 read (latest(salt) and every series the runs
            # know for a roster subject) keep its whole budget and its
            # ``truncated``; pairs wanted for their dates alone (date_pairs,
            # series only date marks know) take what is left, and past it the
            # calendar only says it may be incomplete.
            pairs = set(latest(salt)) if (latest is not None and salt) else set()
            dated_pairs = set(date_pairs(salt)) if (date_pairs is not None and salt) else set()
            for subject in sorted(set(roster(salt))) if (roster is not None and salt) else []:
                found = [str(s) for (s,) in conn.execute(
                    "SELECT DISTINCT series FROM run WHERE subject=? LIMIT ?",
                    (subject, MAX_SERIES_PER_SUBJECT + 1))]
                # A limit the account only ever reported a date for (no
                # usable ratio) is known to the history too.
                by_date: List[str] = []
                for _key, value in conn.execute(
                        "SELECT key, value FROM meta WHERE key>=? AND key<? LIMIT ?",
                        _date_range(subject + DATE_SEP) + (MAX_SERIES_PER_SUBJECT * MAX_SOURCES_PER_PAIR,)):
                    parsed = _date_value(value)
                    if parsed is not None and parsed[3] not in found and parsed[3] not in by_date:
                        by_date.append(parsed[3])
                # The numerical bound is the runs' own, as before; series known
                # only by dates fill what room is left and, past it, say only
                # that the calendar may be incomplete.
                if len(found) > MAX_SERIES_PER_SUBJECT:
                    found = found[:MAX_SERIES_PER_SUBJECT]
                    view.truncated = True
                room = MAX_SERIES_PER_SUBJECT - len(found)
                if len(by_date) > room:
                    view.calendar_partial = True
                by_date = by_date[:max(0, room)]
                view.roster_series.update((subject, series) for series in found + by_date)
                pairs.update((subject, series) for series in found)
                dated_pairs.update((subject, series) for series in by_date)
            pairs = sorted(pairs)
            if len(pairs) > MAX_LATEST_PAIRS:
                pairs = pairs[:MAX_LATEST_PAIRS]
                view.truncated = True
            numeric = set(pairs)
            dated_pairs = sorted(dated_pairs - numeric)
            room = MAX_LATEST_PAIRS - len(pairs)
            if len(dated_pairs) > room:
                dated_pairs = dated_pairs[:max(0, room)]
                view.calendar_partial = True
            scan = {"budget": LEGACY_DATE_BUDGET}
            for subject, series in pairs + dated_pairs:
                own = (subject, series) in numeric
                sources = [str(s) for (s,) in conn.execute(
                    "SELECT DISTINCT source FROM run WHERE subject=? AND series=? LIMIT ?",
                    (subject, series, MAX_SOURCES_PER_PAIR + 1))]
                if len(sources) > MAX_SOURCES_PER_PAIR:
                    sources = sources[:MAX_SOURCES_PER_PAIR]
                    if own:
                        view.truncated = True
                    else:
                        view.calendar_partial = True
                marks = []
                for key, value in conn.execute(
                        "SELECT key, value FROM meta WHERE key>=? AND key<? LIMIT ?",
                        _date_range(subject + DATE_SEP + series + DATE_SEP) + (MAX_SOURCES_PER_PAIR * 4,)):
                    parsed = _date_value(value)
                    if parsed is None or parsed[3] != series or key != _date_key(subject, series, parsed[4]):
                        continue
                    marks.append(qs.DateMark(source=parsed[4], observed_at=parsed[0],
                                             resets_at=parsed[1], seen_at=parsed[2]))
                if len(marks) > MAX_SOURCES_PER_PAIR:
                    marks.sort(key=lambda m: (-m.observed_at, m.source))
                    marks = marks[:MAX_SOURCES_PER_PAIR]
                    view.calendar_partial = True  # dates only: never the numerical truncation
                if marks:
                    view.dates[(subject, series)] = marks
                boundary = {m.source: m.observed_at for m in marks}
                newest = []
                dated = []
                for source in sources:
                    first, found, cut = self._source_runs(
                        conn, subject, series, source, boundary.get(source), unmarked, own, scan)
                    if cut is not None:
                        view.calendar_partial = True
                        pair = (subject, series)
                        view.date_unknown_before[pair] = max(cut, view.date_unknown_before.get(pair, cut))
                    if first is not None:
                        newest.append(first)
                    if isinstance(found, qs.DateMark):
                        view.dates.setdefault((subject, series), []).append(found)  # its own dates contradict
                    elif found is not None:
                        dated.append(found)
                if newest:
                    view.latest[(subject, series)] = newest
                if dated:
                    view.dated_runs[(subject, series)] = dated
            return view
        except (sqlite3.Error, HistoryCorrupt) as exc:
            return qs.HistoryView(state="unavailable", error=f"history unreadable: {type(exc).__name__}")
        finally:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            conn.close()

    @staticmethod
    def _source_runs(conn: sqlite3.Connection, subject: str, series: str, source: str,
                     boundary: Optional[float], unmarked: Optional[float], numeric: bool,
                     scan: Dict[str, int]) -> Tuple[Optional[qs.Run], Any, Optional[float]]:
        """(newest run, the source's dated evidence no mark holds, where the look was cut) of one source.

        The newest run is 0.14.0's own read of a numerical pair (``latest``),
        unchanged; a date-only pair has none. A dated newest run sighted after
        any period this writer did not write speaks for itself (a mark holds
        anything newer). Otherwise, only among runs sighted up to ``unmarked``
        (_date_watermark: none in a history this writer wrote alone), read
        lazily newest sighting first: the dated rows of the source's newest
        observation (to the microsecond), its newest delivery among them, and
        one_moment over the rows of that one delivery. The 0.14.0 writer
        admits a row up to a microsecond older than the one before it as a
        correction, so the look goes on while rows are within a microsecond
        of the newest dated observation, and stops where rows are older than
        that, or than the source's own date mark (``boundary``: that mark
        decides). Their date is a Run (dates agreeing) or a DateMark without a
        date (they contradict each other). At most LEGACY_DATE_SCAN rows per
        source and LEGACY_DATE_BUDGET per read beyond 0.14.0's own: the SQL is
        limited to what is left before any row is read, and one index-only
        count says whether runs lie past it. A look cut short before it could
        settle gives the newest observation it could not see past (the oldest
        it read, or the watermark itself when it read none): this account's
        window's dates up to there are unknown, never another's. Dates only."""
        first: Optional[qs.Run] = None
        if numeric:
            row = conn.execute(
                f"SELECT {_RUN_FIELDS} FROM run WHERE subject=? AND series=? AND source=? "
                "ORDER BY last_seen DESC, id DESC LIMIT 1", (subject, series, source)).fetchone()
            first = _run_of(row) if row is not None else None
            if first is not None and first.resets_at is not None and (unmarked is None or first.last_seen > unmarked):
                return first, None, None
        if unmarked is None:
            return first, None, None
        take = max(0, min(LEGACY_DATE_SCAN, scan["budget"]))
        there = conn.execute(
            "SELECT count(*) FROM (SELECT 1 FROM run WHERE subject=? AND series=? AND source=? "
            "AND last_seen<=? LIMIT ?)", (subject, series, source, unmarked, take + 1)).fetchone()[0]
        if not there:
            return first, None, None
        read = 0
        oldest: Optional[float] = None
        settled = False
        best: Optional[Tuple[int, float]] = None  # (observation tick, delivery) of the newest dated rows
        rows_of_best: List[qs.Run] = []
        if take:
            for row in conn.execute(
                    f"SELECT {_RUN_FIELDS} FROM run WHERE subject=? AND series=? AND source=? AND last_seen<=? "
                    "ORDER BY last_seen DESC, id DESC LIMIT ?", (subject, series, source, unmarked, take)):
                read += 1
                scan["budget"] -= 1
                run = _run_of(row)
                oldest = run.last_obs
                at = qs.tick(run.last_obs)
                if (boundary is not None and at < qs.tick(boundary)) or (best is not None and at < best[0] - 1):
                    settled = True
                    break
                if run.resets_at is None:
                    continue
                key = (at, run.last_seen)
                if best is None or key > best:
                    best, rows_of_best = key, [run]
                elif key == best:
                    rows_of_best.append(run)
        if not settled and there > read:
            return first, None, oldest if oldest is not None else unmarked
        if not rows_of_best:
            return first, None, None
        date = qs.one_moment([run.resets_at for run in rows_of_best])
        newest = rows_of_best[0]
        if date is None:
            return first, qs.DateMark(source=source, observed_at=newest.last_obs, resets_at=None,
                                      seen_at=newest.last_seen), None
        return first, replace(newest, resets_at=date), None

    @staticmethod
    def _unbroken_watch(conn: sqlite3.Connection, now: float) -> Tuple[Optional[float], bool]:
        """The collector's current unbroken run of good sweeps, looked for
        only as far back as WATCH_LOOKBACK_SEC: (its earliest sweep found,
        whether that is where the run began). (None, False) when it is not
        running now — no good sweep within one gap, or the last sweep failed.
        A failed sweep or a gap breaks the run. When the look-back ends first,
        one index seek for the sweep just before it tells whether the run
        goes on further back ("at least since") or begins there; nothing
        older is read on a request."""
        floor = now - qs.WATCH_LOOKBACK_SEC
        rows = [(float(at), bool(ok)) for at, ok in conn.execute(
            "SELECT at, ok FROM sweep WHERE at>=? ORDER BY at DESC", (floor,))]
        if not rows or not rows[0][1] or now - rows[0][0] > qs.SIGHTING_GAP_SEC:
            return None, False
        start = rows[0][0]
        for at, ok in rows[1:]:
            if not ok or start - at > qs.SIGHTING_GAP_SEC:
                return start, True
            start = at
        before = conn.execute(
            "SELECT at, ok FROM sweep WHERE at<? ORDER BY at DESC LIMIT 1", (floor,)).fetchone()
        exact = before is None or not before[1] or start - float(before[0]) > qs.SIGHTING_GAP_SEC
        return start, exact
