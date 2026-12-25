"""The one place that changes events (plan 0.2 §2.2).

Tools and widget routes call these functions; they write the durable rows and
intents first, then attempt the external write immediately (32 A). Adapters
only know one calendar at a time; recurrence scopes, linked copies and leases
live here so Yandex and Google cannot drift apart (roast F11).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import links
from datetime import datetime, timedelta, timezone
from graphlib import CycleError, TopologicalSorter
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from model import (
    AVAIL_BUSY, AVAIL_FREE, AVAIL_SOFT, BUSY_COPY_TITLE, INTENT_CONFLICT, INTENT_DONE, INTENT_FAILED, INTENT_PENDING,
    PROVIDER_GOOGLE, PROVIDER_LOCAL, CALDAV_PROVIDERS, calendar_address, LOCAL_OCCURRENCE_RSVP, PUBLISH_BUSY, PUBLISH_FULL, SCOPES, SCOPE_ALL, SCOPE_FOLLOWING, SCOPE_THIS, VISIBILITY_SHOWN,
    get_tz, iso_utc, new_id, new_uid, overlaps, own_reminders, parse_stored, reminders_to_json, routine_time, calendar_time, event_field_value, normalize_rrule_until, has_recurrence, event_time_kind, stage_event_times,
    held_series, native_instance, instance_slot, effective_response,
    shift_event_time as _shift_instant, recurrence_time_delta, shift_recurrence_time,
    validate_rrule_interval, shifted_rrule, following_series_start, series_move_changes,
)
from store import Store, depends_on_caldav_address, moves_occurrence_address, require_intent

RETRY_BACKOFF_SEC = (30, 120, 600, 1800, 7200)
MAX_ATTEMPTS = len(RETRY_BACKOFF_SEC)
LEASE_SECONDS = 90
SIGN_IN_WAIT_SEC = 600   # the host refused the preliminary token: nothing was sent; re-probe the cheap loopback answer after this


class ProviderError(Exception):
    """Typed adapter failure. ``network|server|retry`` defer, ``uncertain`` requires reconciliation.
    ``unsent`` marks a failure before any write of the operation could take effect (reads and refusals change nothing)."""

    def __init__(self, kind: str, message: str, status: int = 0, unsent: bool = False, reason: str = ''):
        super().__init__(message)
        self.kind, self.message, self.status = kind, message, status
        self.unsent = bool(unsent)
        self.reason = str(reason or '')


class UnrepresentableSeriesMove(ValueError):
    """The requested move cannot preserve the recurrence's address or interval."""


class StaleSeriesBinding(ValueError):
    """A widget command would act on a different series than the card showed."""


def never_connected(error) -> bool:
    """urllib reports a failed connection and a reset or timeout while sending alike; only a failed name
    lookup or a refused connection prove that no byte of the request left."""
    return isinstance(getattr(error, 'reason', None), (socket.gaierror, ConnectionRefusedError))


def lease_owner() -> str:
    return f"child:{os.getpid()}"


# ── occurrences ─────────────────────────────────────────────────────

def _series_id(occurrence_id: str) -> Tuple[str, str]:
    """``evt_x@2026-09-25T10:00:00+00:00`` → (``evt_x``, occurrence start)."""
    if "@" in occurrence_id:
        base, occ = occurrence_id.split("@", 1)
        parsed = _parse_occurrence_key(occ)
        return base, iso_utc(parsed) if parsed else occ
    return occurrence_id, ""


def _parse_occurrence_key(value: str) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.microsecond == 0 else None


def _event_duration(first, last, kind, zone):
    if kind == 'absolute':
        return last.astimezone(timezone.utc) - first.astimezone(timezone.utc)
    first, last = first.astimezone(zone), last.astimezone(zone)
    if kind == 'date':
        return timedelta(days=max(1, (last.date() - first.date()).days))
    return last.replace(tzinfo=None) - first.replace(tzinfo=None)


def _end_at(start, duration, kind, zone):
    instant = start.astimezone(timezone.utc)
    if kind == 'absolute':
        return instant + duration
    # Normalize an imaginary start before adding wall time; elapsed addition
    # would write 02:45–02:15 for half an hour across the autumn fold.
    local = instant.astimezone(zone)
    if kind == 'date':
        return datetime.combine(local.date() + duration, datetime.min.time(), tzinfo=zone)
    end = local + duration
    return end.replace(fold=1) if local.fold and end.astimezone(timezone.utc) < instant else end


def nonexistent_wall(value):
    return value.astimezone(timezone.utc).astimezone(value.tzinfo).replace(tzinfo=None) != value.replace(tzinfo=None)


def _series_end_utc(end, kind):
    if kind == 'floating' and nonexistent_wall(end):
        raise UnrepresentableSeriesMove(f'The series end {end:%Y-%m-%d %H:%M} does not exist in {end.tzinfo}. '
                                        'Choose another start or end time.')
    return iso_utc(end)


def _occurrence_end(master, start, tz=None):
    first, last = parse_stored(master['start_utc']), parse_stored(master['end_utc'])
    kind = event_time_kind(master)
    source_zone = get_tz(master.get('tz') or '')
    return _end_at(start, _event_duration(first, last, kind, source_zone), kind, tz or source_zone)


def resolve_occurrence(store, row: Dict[str, Any], occ_key: str, scope: str = SCOPE_THIS, *, read_cancelled=False) -> Tuple[Dict[str, Any], str]:
    """Resolve an addressed recurrence slot, including saved exception IDs, before a write or direct read.

    One date of a series that is still a kept Google record (it has not joined its series yet) is that record:
    the address of that single date resolves to it, and to nothing once it is removed.
    """
    if row.get("master_id"):
        master = store.get_event(row["master_id"])
        if master is None or master.get("deleted_at"):
            raise ValueError("occurrence has no live series")
        occ_key, row = str(row.get("recurrence_id") or ""), master
    if not occ_key:
        return row, ""
    slot = _parse_occurrence_key(occ_key)
    if slot is None or not has_recurrence(row) or not row.get("id"):
        raise ValueError("invalid occurrence id")
    key = iso_utc(slot)
    excluded = key in excluded_slots(row)
    if excluded and not read_cancelled:
        raise ValueError("occurrence is cancelled")
    # A retained authored override has its own identity even when a later rule
    # no longer generates that slot. Lists already retain it; reads and writes
    # must resolve the same stored occurrence, not invent a new virtual one.
    if any(exc.get('recurrence_id') == key for exc in store.exceptions_for(row['id'])) and not excluded:
        return row, key
    if scope == SCOPE_THIS:
        record = waiting_instances(store, row.get('calendar_id')).get(row['id'], {}).get(key)
        if record is not None:
            if not record.get('deleted_at') and record.get('status') == 'cancelled' and read_cancelled:
                return record, ''
            if _withdrawn(record) or excluded:
                raise ValueError("occurrence is cancelled")
            return record, ''
    if excluded:
        raise ValueError("occurrence is cancelled")
    try:
        projected = _expand_master(row, slot, slot + timedelta(seconds=1), [], strict=True)
    except Exception as exc:
        raise ValueError("invalid recurrence slot") from exc
    if not any(o.get("occurrence_start_utc") == key for o in projected):
        raise ValueError("occurrence is outside the series")
    return row, key


def addressed(store, row: Dict[str, Any], occ_key: str, scope: str = SCOPE_THIS) -> Tuple[Dict[str, Any], str]:
    """The row and occurrence key a command's address names under its scope, for its checks, times and previews:
    a series date that a kept record holds (scope=this) is that record; every other address is returned as given."""
    resolved, key = resolve_occurrence(store, row, occ_key, scope)
    if occ_key and not key and resolved['id'] != row['id']:
        return resolved, ''
    return row, occ_key


def series_command_binding(store, row):
    """Name both the command's extent and the series that can receive its effects."""
    if row.get('master_id'):
        return row['master_id']
    if row.get('kept_master'):
        return 'waiting:' + row['kept_master']
    if parent := held_series(row):
        master = kept_series_of(store, row)
        return 'waiting:' + master['id'] if master else 'waiting-google:' + parent
    return row['id']


def require_series_binding(store, row, scope, expected_series_id):
    """Compare the card's series before resolving an occurrence's mutable parent.

    None is a command without card context; '' is a widget draft without a captured series.
    Ordinary overrides with no captured series retain their old command behavior.
    """
    if expected_series_id is None:
        return
    if scope not in (SCOPE_ALL, SCOPE_FOLLOWING) and not str(expected_series_id).startswith(('waiting:', 'waiting-google:')):
        return  # a waiting date's captured binding is also checked for a one-date command
    if not expected_series_id:
        if row.get('kept_master') or held_series(row):
            raise StaleSeriesBinding('В черновике не сохранена серия. Открой событие заново, чтобы изменить расписание.')
        return
    if series_command_binding(store, row) != expected_series_id:
        raise StaleSeriesBinding('Серия этой даты изменилась. Открой событие заново, чтобы изменить расписание.')


def received_cancelled(store, row: Dict[str, Any], occ_key: str = '', scope: str = SCOPE_THIS) -> bool:
    """The address names one Google date received without its series that its organizer cancelled (or that was
    removed): the date's own record (any scope: it is its own event), or, after it joined, its override by its ID or
    its ``series@date`` with scope=this. Whole-series commands (scope=all/following on the series) are not this."""
    if not row.get('master_id') and not occ_key:
        return bool(held_series(row) or row.get('kept_master')) and _withdrawn(row)
    if scope != SCOPE_THIS:
        return False
    if row.get('master_id'):
        return row.get('kept_master') == row['master_id'] and _withdrawn(row)
    exc = next((e for e in store.exceptions_for(row['id']) if e.get('recurrence_id') == occ_key), None)
    return bool(exc and exc.get('kept_master') == row['id'] and _withdrawn(exc))


def edit_refusal(store, row: Dict[str, Any], occ_key: str = '', scope: str = SCOPE_THIS) -> str:
    """Why an owner's edit or new calendars for this addressed date are refused before staging ('' = allowed)."""
    return "occurrence is cancelled" if received_cancelled(store, row, occ_key, scope) else ''


def expand(rows: Sequence[Dict[str, Any]], start: datetime, end: datetime, exceptions_for: Callable[[str], List[Dict[str, Any]]],
           owner_tz=None, strict: bool = False, failed: Optional[Dict[str, str]] = None,
           *, response_for=effective_response) -> List[Dict[str, Any]]:
    """Turn stored rows into concrete occurrences inside [start, end).

    A local «обычно» (soft) routine follows the owner's CURRENT zone (16 A), everything else keeps its own zone.
    """
    out: List[Dict[str, Any]] = []
    present = {row["id"] for row in rows if has_recurrence(row)}
    for row in rows:
        if row.get("master_id"):
            if row["master_id"] in present or str(row.get("status") or "") == "cancelled":
                continue  # folded into the master's expansion (or a cancelled date)
            # An exception moved into this window while its master lies outside it: show it on its own.
            s, e = calendar_time(row, row.get("start_utc"), owner_tz), calendar_time(row, row.get("end_utc"), owner_tz)
            if s and e and overlaps(s, e, start, end):
                item = dict(row)
                item["occurrence_start_utc"] = row.get("recurrence_id") or row.get("start_utc")
                item["series_id"] = row["master_id"]
                item.update(start_utc=iso_utc(s), end_utc=iso_utc(e), _display_times=True)
                out.append(item)
            continue
        if not has_recurrence(row):
            if row.get("recurrence_id") and str(row.get("status") or "") == "cancelled":
                continue  # a held Google instance cancelled without its series: remembered for that series, not shown
            s, e = calendar_time(row, row.get("start_utc"), owner_tz), calendar_time(row, row.get("end_utc"), owner_tz)
            if s and e and overlaps(s, e, start, end):
                out.append({**row, 'start_utc': iso_utc(s), 'end_utc': iso_utc(e), '_display_times': True})
            continue
        follow_owner = owner_tz is not None and event_time_kind(row) != 'absolute'
        try:
            out.extend(_expand_master(row, start, end, exceptions_for(row["id"]), owner_tz if follow_owner else None,
                                      strict=strict, owner_tz=owner_tz, response_for=response_for))
        except Exception as exc:
            if failed is None:
                raise
            failed[row["id"]] = f"{type(exc).__name__}: {exc}"
    out.sort(key=lambda r: (r.get("start_utc") or "", r.get("title") or ""))
    return out


def waiting_instances(store, calendar_id: Optional[Union[str, Sequence[str]]] = None, *,
                      reject_ambiguous_for=(), selected_series=None, slot_window=None, effective_window=None) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Received Google date records that are not their stored series' override: series ID → slot → record.

    This is the one reading of those dates for every view, address and copy of the series. A record bound to its
    series (``kept_master``: it waited, or the owner gave that one date its own calendars) owns the slot its
    ``recurrence_id`` names there, which moves with the series; an unbound one names its series by the exact
    recurringEventId of its native payload, read once. Series are read together, only when such records exist.
    """
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    scope = {} if selected_series is None else {'selected_series': selected_series}
    if slot_window:
        scope.update(slot_window=slot_window, effective_window=effective_window)
    records = store.held_instances(calendar_id, include_removed='bound', **scope)
    for record, master, original in held_with_series(store, records):
        slot = kept_slot(record, master, original)
        if slot:
            dates = out.setdefault(master['id'], {})
            if master['id'] in reject_ambiguous_for and slot in dates and dates[slot]['id'] != record['id']:
                raise ValueError('Two retained records address the same recurrence slot')
            dates[slot] = record
    return out


def held_with_series(store, records):
    """Resolve the current series candidates in bulk; writers still re-read before committing."""
    parsed = [(record, *native_instance(record)) for record in records]
    bound = {m['id']: m for m in store.live_series(r['kept_master'] for r, _, _ in parsed if r.get('kept_master'))}
    named = {(m['calendar_id'], m['external_id']): m for m in store.series_named(
        (r['calendar_id'], series) for r, series, _ in parsed if series and not r.get('kept_master'))}
    for record, series, original in parsed:
        master = bound.get(record['kept_master']) if record.get('kept_master') else named.get((record['calendar_id'], series))
        if master and master['calendar_id'] == record['calendar_id']:
            yield record, master, original


def kept_series_of(store, record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The live stored series a received date record belongs to, or None."""
    if record.get('kept_master'):
        master = store.get_event(record['kept_master'])
    else:
        series = held_series(record)
        master = store.find_by_external(record['calendar_id'], external_id=series) if series else None
    if master is None or master.get('deleted_at') or master.get('master_id') or not has_recurrence(master):
        return None
    return master


def kept_slot(record: Dict[str, Any], master: Dict[str, Any], original=None) -> str:
    """The slot of ``master`` that a received date record stands for."""
    if record.get('kept_master') == master.get('id') and record.get('recurrence_id'):
        return record['recurrence_id']
    return instance_slot(record, master, original)


def _withdrawn(record: Dict[str, Any]) -> bool:
    return bool(record.get('deleted_at')) or str(record.get('status') or '') == 'cancelled'


def series_overrides(store, calendar_id: Optional[Union[str, Sequence[str]]] = None) -> Callable[[str], List[Dict[str, Any]]]:
    """Override projection for lists, availability and reminder planning and delivery.

    A kept record supplies its own hour; a removed one still occupies its original slot. A received instance may
    still stand in its former series while its native Google ID, parent and original slot already identify it in
    another series. Suppress that second series' otherwise virtual slot without moving any stored date or changing
    owner bindings (including detached dates bound by a local following edit). An EXDATE of the former series
    then removes its generated hour, but must not hide the instance Google already reports under the other series.
    """
    suppressed: Optional[Dict[str, Dict[str, str]]] = None
    visible_crossings: Dict[str, set] = {}
    def overrides(master_id: str) -> List[Dict[str, Any]]:
        nonlocal suppressed
        if suppressed is None:
            waiting = waiting_instances(store, calendar_id)
            suppressed = {mid: {slot: record['id'] for slot, record in records.items()}
                          for mid, records in waiting.items()}
            for destination in store.crossed_google_slots(calendar_id):
                original = json.loads(destination['original'])
                if destination['all_day']:
                    valid_slot = original.get('date') and 'dateTime' not in original
                else:
                    valid_slot = 'date' not in original and _parse_occurrence_key(original.get('dateTime')) is not None
                if valid_slot and (slot := instance_slot({}, destination, original)):
                    suppressed.setdefault(destination['id'], {}).setdefault(slot, destination['instance_id'])
                    source = destination['master_id']
                    if source and destination['recurrence_id'] in excluded_slots(destination):
                        held = waiting.get(destination['id'], {}).get(slot) or {}
                        # An explicit copy at the native address makes its own disposition (including cancellation).
                        if (held.get('external_id') != destination['external_id'] and not any(
                                exc['external_id'] == destination['external_id']
                                for exc in store.exceptions_for(destination['id'], slots=(slot,)))):
                            visible_crossings.setdefault(source, set()).add(destination['instance_id'])
        exceptions = store.exceptions_for(master_id)
        if master_id in visible_crossings:
            exceptions = [{**exc, '_crossed_google_date': True} if exc['id'] in visible_crossings[master_id] else exc
                          for exc in exceptions]
        if suppressed.get(master_id):
            taken = {exc.get('recurrence_id') for exc in exceptions}
            exceptions.extend({'id': record_id, 'master_id': master_id, 'recurrence_id': slot, 'status': 'cancelled',
                               '_projected_suppression': True}
                              for slot, record_id in suppressed[master_id].items() if slot not in taken)
        return exceptions
    return overrides


def kept_copy_calendars(store, record: Dict[str, Any]) -> set:
    """Calendars where a kept Google date has its own copy."""
    if record.get('master_id') or not record.get('link_group_id'):
        return set()
    return {member['calendar_id'] for member in store.group_masters(record['link_group_id']) if member['id'] != record['id']}


def copied_overrides(store, master: Dict[str, Any], calendar_id: str = '', *, reject_ambiguous=False, waiting=None,
                     exceptions=None) -> List[Dict[str, Any]]:
    """A series' dates as its copy in ``calendar_id`` carries them: stored exceptions, plus each waiting kept record
    at its own time and content. That slot is cancelled once the record is removed, or where the date has its own
    copy, so every calendar shows the meeting once and never at the hour it left."""
    if exceptions is None:
        exceptions = store.exceptions_for(master['id'])
    taken = {exc.get('recurrence_id'): exc['id'] for exc in exceptions}
    if reject_ambiguous and len(taken) != len(exceptions):
        raise ValueError('Two retained records address the same recurrence slot')
    if waiting is None:
        waiting = waiting_instances(store, master.get('calendar_id'), reject_ambiguous_for=(master['id'],) if reject_ambiguous else ())
    for slot, record in waiting.get(master['id'], {}).items():
        if slot not in taken:
            withdrawn = (_withdrawn(record) or store.delete_requested(record['id'])
                         or (calendar_id and calendar_id in kept_copy_calendars(store, record)))
            exceptions.append({**record, 'master_id': master['id'], 'recurrence_id': slot,
                               **({'status': 'cancelled'} if withdrawn else {})})
        elif reject_ambiguous and record['id'] != taken[slot] and not _withdrawn(record):
            raise ValueError('Two retained records address the same recurrence slot')
    return exceptions


def kept_google_series(store, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The live series of a stored override that is a Google date received without its series (it was kept as its
    own record before it joined, ``kept_master``); None for every ordinary override, which keeps 2.1.0 semantics."""
    if (not row.get('master_id') or not row.get('recurrence_id')
            or row.get('kept_master') != row.get('master_id')):
        return None
    return kept_series_of(store, row)


def verified_occurrence_response(view, override, master):
    """None holds automation when a legacy copied reply changes the date's attendance."""
    response = effective_response(override, master)
    own = (override.get('my_response') or '').casefold()
    if (not own or (own == 'declined') == ((master.get('my_response') or '').casefold() == 'declined')
            or override.get('raw_payload') == LOCAL_OCCURRENCE_RSVP or master.get('provider') != PROVIDER_LOCAL):
        return response
    # 2.1.2 copied the master's reply into a new local exception. Read history
    # only if the old shape is ambiguous and it matters for attendance now.
    reply = next((i for i in reversed(view.intents_for_event(override['id']))
                  if i['kind'] == 'rsvp' and i['state'] == 'done'
                  and json.loads(i.get('result_json') or '{}').get('ok') is True), None)
    if reply and json.loads(reply['payload_json']).get('response') == own:
        return response
    return None


def expand_window(store, start, end, calendar_ids=None, include_hidden=True, owner_tz=None, strict=False, failed=None):
    with store.read_snapshot() as view:
        # A visible master can have a hidden date, and the reverse also holds. Filter the effective rows.
        rows = view.window(start, end, calendar_ids, owner_tz=owner_tz)
        series_calendars = sorted({row['calendar_id'] for row in rows if has_recurrence(row)})
        dates = expand(rows, start, end, series_overrides(view, series_calendars), owner_tz=owner_tz, strict=strict, failed=failed,
                       response_for=lambda override, master: verified_occurrence_response(view, override, master))
        return dates if include_hidden else [row for row in dates if row.get('visibility') == 'shown']


def detach_kept_date(store, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One received Google date of a stored series becomes its own kept record again, keeping its delivered notices.

    The series then keeps that slot for the record (waiting_instances) exactly as before the date joined it.
    """
    master_id, slot = row['master_id'], row['recurrence_id']
    if not store.detach_instance(row['id']):
        return None
    carry_date_notices(store, master_id, slot, row['id'], '', row)
    store.drop_reminders_for_slot(master_id, slot)   # waiting notices are planned again under the record's own key
    return store.get_event(row['id'])


def carry_date_notices(store, old_id, old_slot, new_id, new_slot, row):
    """Transfer delivery custody under the same owner-clock instant the planner uses."""
    from reminders import notice_id_for
    instant = calendar_time(row, row['start_utc'], get_tz(store.get_setting('timezone') or ''))
    if instant is None:
        return
    effective = iso_utc(instant)
    effective_time = parse_stored(effective)
    for previous in store.settled_reminders_for_date(old_id, old_slot):
        if parse_stored(previous['occurrence_start_utc']) == effective_time:
            store.carry_settled_reminder(previous, new_id, effective, new_slot, previous['fire_at_utc'],
                                         notice_id_for(new_id, effective, previous['offset_min'], new_slot))


def _withdraw_series_slot(store, record: Dict[str, Any], calendar_ids, created: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Where a kept date now has its own copy, a following copy of its series stops carrying that date.

    Only copies that follow the series: an independent (diverged) copy keeps its own meeting. The cancellation is
    sent after the provider confirmed the own copy that replaces it (``created``: calendar → its create intent).
    """
    master = kept_series_of(store, record)
    if master is None or not master.get('link_group_id'):
        return []
    source = links.source(store, master)
    if source is None or source.get('deleted_at'):
        return []
    key = kept_slot(record, master)
    assignments: List[Dict[str, Any]] = []
    for member in [source, *links.followers(store, source)]:
        if member['id'] == master['id']:
            continue  # the separately received record already substitutes for the slot there
        if member['calendar_id'] not in calendar_ids or key in excluded_slots(member):
            continue
        current = next((exc for exc in store.exceptions_for(member['id']) if exc.get('recurrence_id') == key), None)
        if current is not None and str(current.get('status') or '') == 'cancelled':
            continue
        try:
            result = _stage_delete_event(store, member['id'] + '@' + key, scope=SCOPE_THIS, cascade=False, from_source=True)
        except ValueError:
            continue
        _after(store, result.get('assignments', []), (created or {}).get(member['calendar_id']))
        assignments.extend(result.get('assignments', []))
    return assignments


def _restore_series_slot(store, record: Dict[str, Any], calendar_ids, content=None) -> Dict[str, List[Dict[str, Any]]]:
    """Stage the reverse handover per destination, before withdrawing the standalone copy."""
    master = kept_series_of(store, record)
    if master is None or not master.get('link_group_id'):
        return {}
    source = links.source(store, master)
    if not source or source.get('deleted_at'):
        return {}
    key = kept_slot(record, master)
    if _withdrawn(record) or key in excluded_slots(master):
        return {}
    by_destination = {}
    for member in [source, *links.followers(store, source)]:
        cid = member['calendar_id']
        if cid not in calendar_ids or member['id'] == master['id']:
            continue
        current = next((exc for exc in store.exceptions_for(member['id']) if exc.get('recurrence_id') == key), None)
        excluded = key in excluded_slots(member)   # a CalDAV copy reread after the hand-over keeps it as EXDATE
        if not excluded and (current is None or str(current.get('status') or '') != 'cancelled'):
            if current and current.get('sync_state') != 'synced':
                writes = [i for i in store.intents_for_event(current['id']) if i['kind'] == 'update']
                if writes and writes[-1]['state'] == INTENT_PENDING:
                    by_destination[cid] = [{'calendar_id': cid, 'event_id': current['id'], 'status': INTENT_PENDING,
                                            '_intent_ids': [writes[-1]['id']]}]
                else:
                    by_destination[cid] = [{'calendar_id': cid, 'status': INTENT_FAILED,
                                            'message': 'дата в копии серии не подтверждена; сначала сверь её'}]
            continue
        try:
            result = stage_series_slot(store, member, key, content if content is not None else record)
        except ValueError as exc:
            result = {'assignments': [{'calendar_id': cid, 'status': INTENT_FAILED, 'message': str(exc)}]}
        by_destination[cid] = result.get('assignments') or [{'calendar_id': cid, 'status': INTENT_FAILED,
                                                             'message': 'дата не восстановлена в копии серии'}]
    return by_destination


def stage_series_slot(store, member: Dict[str, Any], key: str, content: Dict[str, Any]) -> Dict[str, Any]:
    """A following copy shows its series' date at ``key`` with ``content`` again, also where that date is cancelled or
    excluded (EXDATE) in the copy because a kept date had taken it."""
    assignments = []
    if _read_only_preflight(store, [member], assignments):
        return {'status': 'failed', 'assignments': assignments}
    projected = links.projection_changes(store, content, member)
    for field in ('rrule', 'rdates', 'exdates'):
        projected.pop(field, None)
    address = member['id'] + '@' + key
    if key not in excluded_slots(member):
        cancelled = any(e['recurrence_id'] == key and e['status'] == 'cancelled' for e in store.exceptions_for(member['id']))
        return _stage_update_event(store, address, projected, scope=SCOPE_THIS, propagate=False, from_source=True,
                                   restore_kept_slot=cancelled)
    with store._conn() as c:
        c.execute('SAVEPOINT restore_kept_slot')
        try:
            remaining = [x for x in member['exdates'].split(',') if x and (parse_stored(x) != parse_stored(key))]
            store.update_event(member['id'], {'exdates': ','.join(remaining)})
            return _stage_update_event(store, address, projected, scope=SCOPE_THIS, propagate=False, from_source=True,
                                       restore_kept_slot=True)
        except ValueError:
            c.execute('ROLLBACK TO restore_kept_slot')
            raise
        finally:
            c.execute('RELEASE restore_kept_slot')


def series_date(master: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
    """The series' own generated date at ``key`` (its content and times), or None when it generates none there."""
    slot = parse_stored(key)
    if slot is None:
        return None
    try:
        projected = _expand_master(master, slot, slot + timedelta(seconds=1), [], strict=True)
    except Exception:
        return None
    occurrence = next((o for o in projected if o.get('occurrence_start_utc') == key), None)
    if occurrence is None:
        return None
    return {**master, 'start_utc': occurrence['start_utc'], 'end_utc': occurrence['end_utc'], 'rrule': '', 'rdates': '', 'exdates': ''}


def _after(store, assignments: List[Dict[str, Any]], predecessor: Optional[str]) -> None:
    """Queue these staged provider writes after ``predecessor`` is confirmed."""
    if not predecessor:
        return
    for assignment in assignments:
        for iid in assignment.get('_intent_ids', []):
            intent = store.get_intent(iid)
            payload = json.loads(intent['payload_json'])
            require_intent(payload, predecessor)
            with store._conn() as c:
                c.execute('UPDATE intents SET payload_json=? WHERE id=?', (json.dumps(payload), iid))


def _after_all(store, assignments, predecessors):
    if not predecessors:
        return
    with store._conn() as c:
        for assignment in assignments:
            for iid in assignment.get('_intent_ids', []):
                payload = json.loads(store.get_intent(iid)['payload_json'])
                payload['prior_intent_ids'] = [*payload.get('prior_intent_ids', []), *predecessors]
                c.execute('UPDATE intents SET payload_json=? WHERE id=?', (json.dumps(payload), iid))


def kept_slot_commands(store, record: Dict[str, Any], master: Optional[Dict[str, Any]], row: Dict[str, Any], cancelled: bool):
    """(copy id, command) for the series copies that carry a waiting kept date's slot, after the date changed.

    The same rule for the owner's edit and Google's observation: where the date has its own copy, the series copy
    keeps that slot cancelled; busy copies get times only (projection_changes).
    """
    if master is None or master.get('deleted_at') or not master.get('link_group_id') or not links.source_is(store, master):
        return []
    key = kept_slot(record, master)
    own = kept_copy_calendars(store, record)
    out = []
    for sib in links.followers(store, master):
        if sib['calendar_id'] in own:
            continue
        current = next((exc for exc in store.exceptions_for(sib['id']) if exc.get('recurrence_id') == key), None)
        excluded = key in excluded_slots(sib)
        if cancelled:
            if not excluded and (current is None or str(current.get('status') or '') != 'cancelled'):
                out.append((sib['id'], ('delete', sib['id'] + '@' + key, {}, SCOPE_THIS)))
            continue
        if key not in excluded_slots(master):
            out.append((sib['id'], ('slot', sib['id'] + '@' + key, row, SCOPE_THIS)))
    return out


def _stage_kept_slot(store, record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The owner's edit or delete of a waiting kept date reaches the following series copies that carry it."""
    master = kept_series_of(store, record)
    assignments: List[Dict[str, Any]] = []
    for _, (kind, address, changes, scope) in kept_slot_commands(store, record, master, record, _withdrawn(record)):
        try:
            member_id, key = _series_id(address)
            result = (stage_series_slot(store, store.get_event(member_id), key, changes) if kind == 'slot'
                      else _stage_delete_event(store, address, scope=scope, cascade=False, from_source=True))
        except ValueError:
            continue
        assignments.extend(result.get('assignments', []))
    return assignments


def kept_copy_uid(row: Dict[str, Any]) -> str:
    """A copy's own UID for one kept Google date: its iCalUID is the whole series', shared with its other dates."""
    seed = (row.get('calendar_id') or '') + '\0' + (row.get('external_id') or row.get('id') or '')
    return 'kept-' + hashlib.sha1(seed.encode('utf-8')).hexdigest()[:32] + '@ouroboros-calendar'


def validate_rrule(rule: Any, start_utc: str, zone: str) -> str:
    """Validate a user rule before any write; missing parser is not validation."""
    from dateutil.rrule import rrulestr
    text = str(rule or "").strip()
    if text[:6].upper() == "RRULE:":
        text = text[6:].strip()
    if not text:
        return ""
    if any(c in text for c in ":\r\n"):
        raise ValueError("rrule: требуется одно RRULE без дополнительных строк")
    try:
        validate_rrule_interval(text)
        tz = get_tz(zone)
        start = parse_stored(start_utc).astimezone(tz)
        rrulestr(normalize_rrule_until(text, tz), dtstart=start, forceset=True)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"rrule не разобрано: {exc}; пример FREQ=WEEKLY;BYDAY=MO,WE") from exc
    return text


def _recurrence_rule(master, dtstart, force_tz=None):
    from dateutil.rrule import rrulestr, rruleset

    tz = dtstart.tzinfo
    rule_text = str(master['rrule'])
    validate_rrule_interval(rule_text)
    if force_tz is not None:
        parts = rule_text.split(';')
        for index, part in enumerate(parts):
            if part.upper().startswith('UNTIL=') and part.upper().endswith('Z'):
                bound = datetime.strptime(part.split('=', 1)[1].upper(), '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
                moved = routine_time(master, iso_utc(bound), force_tz)
                parts[index] = 'UNTIL=' + moved.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        rule_text = ';'.join(parts)
    rule = rrulestr(normalize_rrule_until(rule_text, tz), dtstart=dtstart, forceset=True) if rule_text else rruleset()
    if not rule_text:
        rule.rdate(dtstart)
    for ex in _split_dates(master.get('exdates')):
        rule.exdate(routine_time(master, iso_utc(ex), force_tz).astimezone(tz))
    for rd in _split_dates(master.get('rdates')):
        rule.rdate(routine_time(master, iso_utc(rd), force_tz).astimezone(tz))
    return rule


def _spring_alias(local):
    """An earlier, nonexistent wall time may denote the same instant."""
    gap = local.utcoffset() - (local - timedelta(days=1)).utcoffset()
    if gap > timedelta():
        nominal = (local - gap).replace(fold=0)
        if nominal.astimezone(timezone.utc) == local.astimezone(timezone.utc):
            return nominal
    return None


def _generated_spring_alias(row, slot):
    if row.get('rrule') and not row.get('all_day'):
        zone = get_tz(row.get('tz') or '')
        observed = slot.astimezone(zone)
        nominal = _spring_alias(observed)
        if nominal is not None:
            rule = _recurrence_rule({**row, 'exdates': ''}, parse_stored(row['start_utc']).astimezone(zone))
            if rule.after(nominal, inc=True) == nominal:
                if rule.after(observed, inc=True) == observed:
                    raise UnrepresentableSeriesMove(
                        'Two recurrence wall times map to the same stored slot. Choose an unambiguous occurrence or edit the series master.')
                return nominal
    return None


def series_slot_time(row, slot, owner_tz):
    """Project a virtual date from the generator's clock, including after travel."""
    start = calendar_time(row, slot, owner_tz)
    if (start is not None and owner_tz is not None and event_time_kind(row) == 'floating'
            and owner_tz != get_tz(row.get('tz') or '')):
        nominal = _generated_spring_alias(row, parse_stored(slot))
        if nominal is not None:
            start = nominal.replace(tzinfo=owner_tz)
    return start.astimezone(timezone.utc) if start is not None else None


def shift_series_slot(source, target, slot, delta):
    """Translate a slot in the generator's wall clock, including its nominal spring-gap time."""
    nominal = _generated_spring_alias(source, slot)
    if nominal is not None:
        return (nominal.replace(tzinfo=None) + delta).replace(tzinfo=get_tz(target.get('tz') or ''))
    return shift_recurrence_time(target, slot, delta)


def _wall_search_floor(local):
    # dateutil orders dates by wall time. Around clock jumps the first
    # possible label can precede the wall clock shown at the UTC boundary.
    width = local.replace(fold=0).utcoffset() - local.replace(fold=1).utcoffset()
    return local - abs(width) if width else _spring_alias(local) or local


def _expand_master(master: Dict[str, Any], start: datetime, end: datetime, exceptions: List[Dict[str, Any]],
                   force_tz=None, strict: bool = False, owner_tz=None, *, response_for=effective_response) -> List[Dict[str, Any]]:
    display_tz = owner_tz if owner_tz is not None else force_tz
    m_start, m_end = parse_stored(master.get("start_utc")), parse_stored(master.get("end_utc"))
    if m_start is None or m_end is None:
        if strict:
            raise ValueError("recurring event has invalid start or end")
        return []
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    kind = event_time_kind(master)
    try:
        source_zone = get_tz(master.get("tz") or "")
        tz = force_tz or source_zone
        duration = _event_duration(m_start, m_end, kind, source_zone)
        dtstart = m_start.astimezone(source_zone)
        if force_tz is not None:
            # keep the wall-clock time of the routine in the owner's current zone
            dtstart = dtstart.replace(tzinfo=tz)
        rule = _recurrence_rule(master, dtstart, force_tz)
    except Exception:
        if strict:
            raise
        row = dict(master)
        return [row] if overlaps(m_start, m_end, start, end) else []
    by_recurrence = {str(ex.get("recurrence_id") or ""): ex for ex in exceptions}
    excluded = excluded_slots(master)   # an EXDATE cancels its slot, even if a stale override still names it
    visited = set()
    out: List[Dict[str, Any]] = []
    lower = ((start - duration).astimezone(tz) if kind == 'absolute'
             else _wall_search_floor(start.astimezone(tz)) - duration)
    window_start = _wall_search_floor(lower)
    window_end = end.astimezone(tz)
    if window_end.fold:
        window_end += window_end.replace(fold=0).utcoffset() - window_end.utcoffset()
    for occ in rule.xafter(window_start, inc=True):
        if occ > window_end:
            break
        occ_utc = occ.astimezone(timezone.utc)
        canonical = occ.replace(tzinfo=source_zone) if force_tz is not None else occ
        key = iso_utc(canonical)
        visited.add(key)
        exc = by_recurrence.get(key)
        if exc is not None:
            if str(exc.get("status") or "") == "cancelled" or exc.get("deleted_at"):
                continue
            row = dict(master)
            row.update({k: v for k, v in exc.items() if v is not None})
            row['my_response'] = response_for(exc, master)
            if own_reminders(exc.get("reminders_json")) is None:
                row["reminders_json"] = master.get("reminders_json") or "[]"
            row["id"] = exc["id"]
            for field in ('start_utc', 'end_utc'):
                row[field] = iso_utc(calendar_time(row, row[field], display_tz))
        else:
            row = dict(master)
            row["id"] = f"{master['id']}@{key}"
            row["start_utc"] = iso_utc(occ_utc)
            row["end_utc"] = iso_utc(_end_at(occ_utc, duration, kind, tz))
        row["occurrence_start_utc"] = key
        row["display_occurrence_start_utc"] = iso_utc(occ_utc)
        row["series_id"] = master["id"]
        s, e = parse_stored(row["start_utc"]), parse_stored(row["end_utc"])
        if s and e and overlaps(s, e, start, end):
            out.append(row)
        if len(out) > 1000:
            if strict:
                raise ValueError("recurrence expansion exceeded 1000 occurrences")
            break
    # Exceptions moved INTO the window from an occurrence date outside it.
    for key, exc in by_recurrence.items():
        if (key in visited or (key in excluded and not exc.get('_crossed_google_date'))
                or str(exc.get("status") or "") == "cancelled" or exc.get("deleted_at")):
            continue
        effective = {**master, **{k: v for k, v in exc.items() if v is not None}}
        s, e = calendar_time(effective, exc.get("start_utc"), display_tz), calendar_time(effective, exc.get("end_utc"), display_tz)
        if s and e and overlaps(s, e, start, end):
            row = dict(master)
            row.update({k: v for k, v in exc.items() if v is not None})
            row['my_response'] = response_for(exc, master)
            if own_reminders(exc.get("reminders_json")) is None:
                row["reminders_json"] = master.get("reminders_json") or "[]"
            row["id"] = exc["id"]
            row['start_utc'], row['end_utc'] = iso_utc(s), iso_utc(e)
            row["occurrence_start_utc"] = key
            row['display_occurrence_start_utc'] = iso_utc(routine_time(master, key, force_tz))
            row["series_id"] = master["id"]
            out.append(row)
    return out


def _split_dates(text: Any) -> List[datetime]:
    out: List[datetime] = []
    for part in str(text or "").split(","):
        dt = parse_stored(part.strip())
        if dt:
            out.append(dt)
    return out


def excluded_slots(master: Dict[str, Any]) -> set:
    """Original occurrence keys the series' EXDATE cancels (same ISO-UTC form as recurrence_id)."""
    return {iso_utc(dt) for dt in _split_dates(master.get("exdates"))}


# ── free/busy ───────────────────────────────────────────────────────

def busy_intervals(occurrences: Sequence[Dict[str, Any]]) -> Tuple[List[Tuple[datetime, datetime]], List[Tuple[datetime, datetime, str]]]:
    """(hard busy intervals, soft «обычно» intervals with titles); coincident linked copies counted once."""
    hard: List[Tuple[datetime, datetime]] = []
    soft: List[Tuple[datetime, datetime, str]] = []
    seen_groups = set()
    for occ in occurrences:
        if str(occ.get("status") or "") == "cancelled":
            continue
        s, e = parse_stored(occ.get("start_utc")), parse_stored(occ.get("end_utc"))
        if not s or not e:
            continue
        group = (occ.get("link_group_id") or "") if occ.get('link_state', links.FOLLOWING) == links.FOLLOWING else ''
        # A floating source and a fixed-zone copy can share a recurrence address
        # while occupying different real intervals in the owner's current zone.
        key = (group, occ.get("occurrence_start_utc") or occ.get("start_utc"), s, e) if group else None
        if key and key in seen_groups:
            continue
        if key:
            seen_groups.add(key)
        avail = occ.get("availability") or AVAIL_BUSY
        if avail == AVAIL_FREE:
            continue
        if avail == AVAIL_SOFT:
            soft.append((s, e, str(occ.get("title") or "")))
        else:
            hard.append((s, e))
    hard.sort()
    merged: List[Tuple[datetime, datetime]] = []
    for s, e in hard:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged, soft


def free_windows(hard: List[Tuple[datetime, datetime]], start: datetime, end: datetime, duration: timedelta,
                 working_hours: Tuple[Any, Any], tz, max_slots: int = 6) -> List[Tuple[datetime, datetime]]:
    slots: List[Tuple[datetime, datetime]] = []
    day = start.astimezone(tz).date()
    last_day = end.astimezone(tz).date()
    ws, we = working_hours
    while day <= last_day and len(slots) < max_slots:
        d_start = datetime.combine(day, ws, tzinfo=tz)
        d_end = datetime.combine(day, we, tzinfo=tz)
        cursor = max(d_start, start)
        limit = min(d_end, end)
        for b_start, b_end in hard:
            if b_end <= cursor or b_start >= limit:
                continue
            if b_start - cursor >= duration:
                slots.append((cursor, b_start))
                if len(slots) >= max_slots:
                    break
            cursor = max(cursor, b_end)
        if len(slots) < max_slots and limit - cursor >= duration:
            slots.append((cursor, limit))
        day += timedelta(days=1)
    return slots[:max_slots]


# ── create / update / delete ────────────────────────────────────────

def _finish_command(store, providers, stage, owner, *args, **kwargs):
    """Commit all desired rows and intents before attempting provider I/O."""
    if store._transaction_connection is not None:
        raise RuntimeError('provider dispatch requires an ordinary Store, not a transaction view')
    with store.transaction() as local:
        result = stage(local, *args, **kwargs)
    assignments = list(result.get("added", [])) + list(result.get("assignments", []))
    for removed in result.get("removed", []):
        assignments.extend(removed.get("assignments", []))
    for assignment in assignments:
        ids = assignment.pop("_intent_ids", [])
        if not ids:
            continue
        outcome = {"status": INTENT_DONE}
        for intent_id in ids:
            reply = execute_intent(store, providers, store.get_intent(intent_id), owner or lease_owner(), only_due=True)
            if outcome["status"] == INTENT_DONE:
                outcome = reply
        assignment.update(outcome)
    if result.get("event"):
        result["event"] = store.get_event(result["event"]["id"]) or result["event"]
    return result


def create_event(store, providers, spec, owner=""):
    return _finish_command(store, providers, _stage_create_event, owner, spec)


def update_event(store, providers, event_id, changes, scope=SCOPE_THIS, owner="", propagate=True, send_updates=False, owner_tz=None,
                 *, nominal_duration=None, expected_series_id=None):
    try:
        return _finish_command(store, providers, _stage_update_event, owner, event_id, changes,
                               scope=scope, propagate=propagate, send_updates=send_updates, owner_tz=owner_tz,
                               nominal_duration=nominal_duration, expected_series_id=expected_series_id)
    except UnrepresentableSeriesMove as exc:
        # _finish_command has rolled back the entire linked edit before any provider dispatch.
        return {'status': 'argument_required', 'argument': 'start', 'message': str(exc), 'assignments': []}


def delete_event(store, providers, event_id, scope=SCOPE_THIS, owner="", send_updates=False, cascade=True, *, expected_series_id=None):
    return _finish_command(store, providers, _stage_delete_event, owner, event_id,
                           scope=scope, send_updates=send_updates, cascade=cascade, expected_series_id=expected_series_id)


def reassign_target(store, event_id: str, scope: str, split_master_id: str = '') -> Optional[Dict[str, Any]]:
    """The row whose calendars a command assigns: one series date that is still its own kept record is that record."""
    base, occ = _series_id(event_id)
    row = store.get_event(split_master_id or base)
    if row is not None and not split_master_id and received_cancelled(store, row, occ, scope):
        raise ValueError("occurrence is cancelled")   # a received date its organizer cancelled gets no new calendars
    if row is None or split_master_id or not occ or scope != SCOPE_THIS:
        return row
    resolved, key = resolve_occurrence(store, row, occ, scope)   # a stale or cancelled address is an error, not the series
    if not key:
        return resolved
    stored = next((exc for exc in store.exceptions_for(resolved['id']) if exc.get('recurrence_id') == key), None)
    if stored is not None and kept_google_series(store, stored) is not None:
        if str(stored.get('status') or '') == 'cancelled':
            raise ValueError("occurrence is cancelled")
        return stored   # a received Google date: both of its addresses name that one meeting
    return row


def reassign_event(store, providers, row, calendar_ids, owner="", scope=None, *, address='', expected_series_id=None):
    return _finish_command(store, providers, _stage_reassign_event, owner, row, calendar_ids, scope,
                           address=address, expected_series_id=expected_series_id)


def link_event(store, providers, event_id, action, scope=SCOPE_ALL, *, expected_series_id=None):
    try:
        return _finish_command(store, providers, _stage_link_event, '', event_id, action, scope, expected_series_id)
    except UnrepresentableSeriesMove as exc:
        return {'status': 'error', 'message': str(exc), 'assignments': []}


def _stage_link_event(store, event_id, action, scope, expected_series_id=None):
    base, slot = _series_id(event_id)
    row = store.get_event(base)
    if row is None or (row.get('master_id') and row.get('deleted_at')):
        return {'status': 'not_found', 'assignments': []}
    # Even a one-date Follow replaces content from the displayed series' source.
    require_series_binding(store, row, SCOPE_ALL, expected_series_id)
    if row.get('master_id'):
        slot, row = row['recurrence_id'], store.get_event(row['master_id'])
    if row is None:
        return {'status': 'not_found', 'assignments': []}
    if action in ('source', 'detach'):
        if slot:
            raise ValueError('Choose the series master for source selection or detach.')
        result = links.select_source(store, row) if action == 'source' else links.detach(store, row)
        return {**result, 'assignments': []}
    if action != 'follow' or scope not in (SCOPE_THIS, SCOPE_ALL):
        raise ValueError('link_action: source | detach | follow; follow scope: this | all')
    source = links.source(store, row)
    if source is None or source.get('deleted_at'):
        return {'status': 'error', 'message': 'Choose one existing source before following it.', 'assignments': []}
    if row.get('deleted_at'):
        return {'status': 'error', 'message': 'The provider removed this copy. Add its calendar through the source event to create a replacement; the missing row is retained.', 'assignments': []}
    if source['id'] == row['id']:
        return {'status': 'ok', 'assignments': [], 'link': links.inspect(store, row)}
    assignments = []
    source_exceptions = {event['recurrence_id']: event for event in copied_overrides(store, source, row['calendar_id'])}
    cancelled = excluded_slots(source)

    def projection_at(key):
        instant = parse_stored(key)
        if instant is None:
            return None
        # Follow has a stored address, not a choice between the two nominal
        # occurrences that can acquire it on the source side of a move.
        _generated_spring_alias(source, instant)
        match = source_exceptions.get(key)
        if key in cancelled:
            match = {**source, 'start_utc': key, 'end_utc': iso_utc(_occurrence_end(source, instant)), 'status': 'cancelled'}
        elif match is None:
            projected = _expand_master(source, instant, instant + timedelta(seconds=1), [], strict=True)
            match = next((event for event in projected if event.get('occurrence_start_utc') == key), None)
        if match is not None:
            return {field: value for field, value in links.projection_changes(store, match, row).items()
                    if field not in ('rrule', 'rdates', 'exdates')}
        return None

    applied = set()

    def project_moved_slot(key):
        projection = projection_at(key)
        if projection is not None:
            applied.add(key)
        return projection

    if not slot or scope == SCOPE_ALL:
        result = _stage_update_event(store, row['id'], links.projection_changes(store, source, row),
                                     scope=SCOPE_ALL, propagate=False, from_source=True, follow_slot=project_moved_slot)
        assignments.extend(result.get('assignments', []))
        if result.get('status') == 'failed':
            return result
        slots = set(source_exceptions) | {e['recurrence_id'] for e in store.exceptions_for(row['id'])}
    else:
        slots = {slot}
    shared_resource = (store.get_calendar(row['calendar_id']) or {}).get('provider') in CALDAV_PROVIDERS
    unmatched = []
    for key in sorted(slots - applied):
        if key in cancelled:
            for child in store.exceptions_for(row['id']):
                if child['recurrence_id'] == key:
                    store.drop_reminders_for(child['id'])
                    store.delete_event(child['id'])
            continue  # the master's EXDATE carries the cancellation
        changes = projection_at(key)
        if changes is None:
            unmatched.append(key)
            continue
        result = _stage_update_event(store, row['id'] + '@' + key, changes, scope=SCOPE_THIS, propagate=False, from_source=True)
        additional = result.get('assignments', [])
        if shared_resource:
            # A different local row can write an old RECURRENCE-ID vacated by
            # the move. The shared .ics must see the whole move before that edit.
            tail = next((a['_intent_ids'][-1] for a in reversed(assignments) if a.get('_intent_ids')), None)
            _after(store, additional, tail)
        assignments.extend(additional)
    # Explicit resumption changes relation facts, never clears delivery conflicts or pending work.
    if not unmatched and not any(item.get('status') in (INTENT_FAILED, INTENT_CONFLICT) for item in assignments):
        for child in store.exceptions_for(row['id']):
            if not slot or scope == SCOPE_ALL or child.get('recurrence_id') == slot:
                store.update_event(child['id'], {'link_state': links.FOLLOWING})
        remaining = any(child.get('link_state') != links.FOLLOWING for child in store.exceptions_for(row['id']))
        if not remaining and not links.changed(store.get_event(row['id']), links.projection_changes(store, source, row)):
            store.update_event(row['id'], {'link_state': links.FOLLOWING})
    return {'status': 'partial' if unmatched else 'ok', 'assignments': assignments,
            'unmatched_occurrences': unmatched, 'link': links.inspect(store, store.get_event(row['id']))}


def meet_calendar_error(store, calendar_id: str) -> str:
    """Why this exact calendar cannot hold a new Google Meet event; '' when it can. Another one is never substituted."""
    cal = store.get_calendar(calendar_id)
    if cal is None or cal.get("deleted_at"):
        return f"Календарь {calendar_id} не найден; событие с Google Meet не создано. Выбери существующий календарь Google первым."
    if cal["provider"] != PROVIDER_GOOGLE:
        return f"Google Meet создаётся только в календаре Google, а первым выбран «{cal['name']}». Событие не создано: поставь календарь Google первым."
    if not cal.get("writable", True):
        return f"Календарь «{cal['name']}» только для чтения; событие с Google Meet не создано. Выбери первым календарь Google с правом записи."
    return ""


MEET_KEY = re.compile(r"meet_[0-9a-f]{12}_[0-9a-f]{16}")   # the only accepted request_id: short enough to come back whole


def google_place(store, cal: Optional[Dict[str, Any]]) -> str:
    """The physical Google calendar behind a stored one: the same for every account that reaches it, '' for the rest.

    ``primary`` is each account's own calendar, never a shared one."""
    address = str((cal or {}).get("external_id") or "").lower() if (cal or {}).get("provider") == PROVIDER_GOOGLE else ""
    return str((store.get_account(cal["account_id"]) or {}).get("login") or cal["account_id"]).lower() if address == "primary" else address


def google_calendar_deleted(store, calendar_id: str) -> bool:
    """The provider confirmed that cal_manage deleted this calendar, for Google by whichever account. A disconnect proves
    nothing of the kind. The history is read only when a calendar at this place was retired here."""
    cal = store.get_calendar(calendar_id) or {"deleted_at": True}
    place = google_place(store, cal)
    if place:
        retired = {other["id"] for other in store.list_calendars(include_deleted=True, provider=PROVIDER_GOOGLE)
                   if other["deleted_at"] and google_place(store, other) == place}
    else:
        retired = {calendar_id} if cal["deleted_at"] else set()
    return bool(retired) and not retired.isdisjoint(store.deleted_calendars())


def _one_route_each(store, calendar_ids: Sequence[str], members) -> Tuple[List[str], str]:
    """``calendar_ids`` with one route to each Google calendar: the one that already holds this event, else the first.

    The second value says why another route cannot take the event over when the owner named only that one: the event
    keeps the account and the content rule of the route it was written through."""
    routes: Dict[str, str] = {}
    for member in sorted(members, key=lambda member: not member.get("is_primary")):
        held = store.get_calendar(member["calendar_id"]) or {}
        if not held.get("deleted_at"):   # a disconnected account is no route any more
            routes.setdefault(google_place(store, held), member["calendar_id"])
    out = []
    for cal_id in calendar_ids:
        cal = store.get_calendar(cal_id) or {}
        place = google_place(store, cal)
        if place and cal.get("writable", True) and not cal.get("deleted_at"):
            routes.setdefault(place, cal_id)
        route = routes.get(place, cal_id) if place else cal_id
        if route not in calendar_ids:
            return [], (f"«{cal.get('name') or cal_id}» ({cal_id}) и {route} — один и тот же календарь Google. Событие уже записано в нём через {route} "
                        f"и останется с его содержанием; {cal_id} его не заменит. Назначения не изменены: укажи {route} или удали событие и создай его через {cal_id}")
        out.append(route)
    return list(dict.fromkeys(out)), ""


def _same_google_event(store, target: Dict[str, Any]) -> bool:
    """Another live member of this group is the very same Google event, reached through another connected account."""
    def place(row):
        cal = store.get_calendar(row["calendar_id"]) or {}
        return "" if cal.get("deleted_at") else google_place(store, cal)
    return bool(place(target)) and any(
        (member["uid"] == target["uid"] or member.get("external_id") and member["external_id"] == target.get("external_id")) and place(member) == place(target)
        for member in store.group_masters(target.get("link_group_id") or "")
        if member["id"] != target["id"] and not store.delete_requested(member["id"]))


def meet_destinations(store, calendar_ids: Sequence[str]) -> List[Dict[str, Any]]:
    """Where a Meet event goes, in order. One Google calendar reached through two accounts is one place: its first
    writable route takes the event and names the others in ``same_calendar``."""
    places: List[Dict[str, Any]] = []
    taken: Dict[str, Dict[str, Any]] = {}
    for cal_id in calendar_ids:
        cal = store.get_calendar(cal_id) or {}
        address = google_place(store, cal)
        if address in taken:
            taken[address].setdefault("same_calendar", []).append(cal_id)
            continue
        places.append({"calendar_id": cal_id, "calendar_name": cal.get("name") or "", "account_id": cal.get("account_id") or "",
                       "external_id": cal.get("external_id") or "", "mode": cal.get("publish_mode") if places else PUBLISH_FULL})
        if address and cal.get("writable", True) and not cal.get("deleted_at"):
            taken[address] = places[-1]
    return places


def meet_request_id(places: List[Dict[str, Any]], spec: Dict[str, Any], key: str = "") -> str:
    """``key`` when it was issued for exactly this event in exactly these ordered places, otherwise a new one.

    ``spec`` is what would be stored, with its times resolved, so a preview read in another time zone is another event."""
    event = {k: v for k, v in spec.items() if k not in ("google_meet", "calendar_ids")}
    def issued(nonce):
        shown = [nonce, event, [[place[k] for k in ("calendar_id", "account_id", "external_id", "mode")] for place in places]]
        return f"{nonce}_{hashlib.sha256(json.dumps(shown, sort_keys=True).encode('utf-8')).hexdigest()[:16]}"
    return key if MEET_KEY.fullmatch(key) and issued(key[:-17]) == key else issued(new_id("meet"))


def _stage_create_event(store, spec: Dict[str, Any], owner: str = "") -> Dict[str, Any]:
    """``spec``: title, start_utc, end_utc, tz, all_day, calendar_ids (ordered, first = primary — full content;
    the rest follow each calendar's ``publish_mode``, default busy), visibility, availability, description,
    location, attendees, reminders (offsets, minutes), rrule. Returns event + per-calendar assignments.

    ``google_meet`` = {request_id, request} asks for a Meet conference on the primary only. Its request_id is the create
    intent's ID, so a concurrent or repeated command finds that intent here, under the write lock, and stages nothing;
    neither does a request_id whose preview showed another event or other calendars than this command would write now."""
    calendar_ids: List[str] = [c for c in spec.get("calendar_ids") or [] if c]
    if not calendar_ids:
        default = store.default_calendar()
        if default is None:
            raise ValueError('Календарь по умолчанию удалён или отключён; выбери календарь явно или задай новый default.')
        calendar_ids = [default["id"]]
    meet = spec.get("google_meet") or {}
    if meet:
        prior = store.get_intent(meet["request_id"])
        refusal = "" if prior else meet_calendar_error(store, calendar_ids[0])
        if prior or refusal:
            return {"event": None, "assignments": [], "prior_intent": prior, "refusal": refusal}
        places = meet_destinations(store, calendar_ids)
        if meet_request_id(places, spec, meet["request_id"]) != meet["request_id"]:
            return {"event": None, "assignments": [], "unbound": True}
        calendar_ids = [place["calendar_id"] for place in places]
    link_group = new_id("lg") if len(calendar_ids) > 1 else ""
    uid = new_uid()
    op_id = new_id("op")
    assignments: List[Dict[str, Any]] = []
    primary_row: Optional[Dict[str, Any]] = None
    for index, cal_id in enumerate(calendar_ids):
        cal = store.get_calendar(cal_id)
        if cal is None or cal.get("deleted_at"):
            assignments.append({"calendar_id": cal_id, "status": "failed", "message": "календарь не найден"})
            continue
        if cal["provider"] != PROVIDER_LOCAL and not cal.get("writable", True):
            assignments.append({"calendar_id": cal_id, "calendar_name": cal["name"], "status": "failed", "message": "календарь только для чтения"})
            continue
        is_copy = primary_row is not None   # the first calendar that actually accepts the event is the primary
        mode = PUBLISH_FULL if not is_copy else cal["publish_mode"]
        row = {
            "calendar_id": cal_id, "uid": uid, "is_primary": 0 if is_copy else 1,
            "visibility": spec.get("visibility") or VISIBILITY_SHOWN, "availability": spec.get("availability") or AVAIL_BUSY,
            "title": BUSY_COPY_TITLE if mode == PUBLISH_BUSY else spec.get("title") or "",
            "description": "" if mode == PUBLISH_BUSY else spec.get("description") or "",
            "location": "" if mode == PUBLISH_BUSY else spec.get("location") or "",
            "start_utc": spec["start_utc"], "end_utc": spec["end_utc"], "tz": spec.get("tz") or "", "all_day": bool(spec.get("all_day")),
            "rrule": spec.get("rrule") or "", "attendees_json": json.dumps([] if is_copy else spec.get("attendees") or [], ensure_ascii=False),
            "reminders_json": "[]" if is_copy or spec.get("reminders") is None else reminders_to_json(spec["reminders"]),
            "origin": "projection" if is_copy else "local", "link_group_id": link_group,
            "sync_state": "synced" if cal["provider"] == PROVIDER_LOCAL else "pending",
        }
        if is_copy:
            row['time_kind'] = links.projection_time_kind(primary_row, cal)
        saved = store.insert_event(row)
        if primary_row is None:
            primary_row = store.get_event(saved["id"]) or saved
        if cal["provider"] == PROVIDER_LOCAL:
            assignments.append({"calendar_id": cal_id, "calendar_name": cal["name"], "event_id": saved["id"], "status": INTENT_DONE})
            continue
        wanted = {"google_meet": True, "request": meet["request"]} if meet and not is_copy else {}
        intent = store.add_intent("create", cal["account_id"], cal_id, saved["id"], {"send_updates": bool(spec.get("send_invites")) and not is_copy, **wanted},
                                  op_id=op_id, intent_id=meet["request_id"] if wanted else "")
        result = {"status": INTENT_PENDING, "_intent_ids": [intent["id"]]}
        assignments.append({"calendar_id": cal_id, "calendar_name": cal["name"], "event_id": saved["id"], **result})
    if meet:
        # Every answer to this request reads its calendars from here, also one that refused the event and has no row.
        store.amend_payload(meet["request_id"], assignments=[
            {**{k: v for k, v in item.items() if k != "_intent_ids"}, **({"same_calendar": place["same_calendar"]} if "same_calendar" in place else {})}
            for item, place in zip(assignments, places)])
    return {"event": primary_row, "assignments": assignments, "link_group_id": link_group}



def _stage_update_event(store, event_id: str, changes: Dict[str, Any], scope: str = SCOPE_THIS,
                 propagate: bool = True, send_updates: bool = False, owner_tz=None, from_source=False,
                 restore_kept_slot=False, preserve_slots=(), follow_slot=None, nominal_duration=None, *,
                 expected_series_id=None) -> Dict[str, Any]:
    """Apply ``changes`` to an event, an occurrence, a whole series or «from this date on».

    ``changes`` may contain start_utc/end_utc/all_day/tz/title/description/location/
    kind/visibility/availability/attendees/reminders/rrule/my_response.
    """
    if scope not in SCOPES:
        raise ValueError("scope: this | following | all")
    base_id, occ_key = _series_id(event_id)
    row = store.get_event(base_id)
    if row is None or row.get("deleted_at"):
        return {"status": "not_found", "assignments": []}
    require_series_binding(store, row, scope, expected_series_id)
    row, occ_key = resolve_occurrence(store, row, occ_key, scope)
    if not from_source and received_cancelled(store, row, occ_key, scope):
        raise ValueError("occurrence is cancelled")   # its organizer cancelled this received date
    if from_source:
        row = {**row, 'origin': 'projection', 'time_kind': links.projection_time_kind(row, store.get_calendar(row['calendar_id']) or {})}
    exception = next((exc for exc in store.exceptions_for(row['id']) if exc.get('recurrence_id') == occ_key), None) if occ_key else None
    effective = {**row, **exception} if exception else row
    requested = changes
    changes = stage_event_times(effective, changes, owner_tz)
    start_only = (scope in (SCOPE_ALL, SCOPE_FOLLOWING) and has_recurrence(row)
                  and requested.get('start_utc') and not requested.get('end_utc') and nominal_duration is None)
    if start_only:
        changes.pop('end_utc', None)  # DATE staging may have supplied the addressed date's default end.
    if has_recurrence(row) and not occ_key and scope == SCOPE_THIS:
        raise ValueError("a recurring master needs an occurrence id or scope=all")
    if scope == SCOPE_FOLLOWING and not occ_key:
        raise ValueError("scope=following needs an occurrence id")
    if changes.get('rrule') and row.get('recurrence_id') and not row.get('master_id'):
        return {'status': 'argument_required', 'argument': 'rrule', 'event': row, 'assignments': [],
                'message': 'This Google occurrence belongs to a series its organizer keeps; edit it without rrule.'}
    members = [row] + (links.followers(store, row) if propagate else [])
    member_ids = {m['id'] for m in members if has_recurrence(m)}
    pinned_slots = set(preserve_slots)
    waiting = {}
    if member_ids and (occ_key or changes.get('start_utc')):
        waiting = waiting_instances(store)
        pinned_slots.update(slot for mid in member_ids for slot in waiting.get(mid, {}))
        pinned_slots.update(exc['recurrence_id'] for mid in member_ids for exc in store.exceptions_for(mid)
                            if exc.get('kept_master') == mid)
    selected_exception = None if occ_key in pinned_slots else exception
    changes = _shift_for_scope_all(row, occ_key, scope, changes, selected_exception, requested, owner_tz, nominal_duration)
    if scope == SCOPE_ALL and not occ_key and has_recurrence(row):
        target = {**row, **changes}
        kind = event_time_kind(target)
        if start_only or nominal_duration is not None and kind == 'floating':
            start = parse_stored(target['start_utc'])
            end = (_occurrence_end(row, start) if start_only else
                   _end_at(start, nominal_duration, kind, get_tz(target.get('tz') or '')))
            changes['end_utc'] = _series_end_utc(end, kind)
    recurrence = None
    try:
        if not from_source and scope == SCOPE_ALL and 'rrule' not in changes and changes.get('start_utc') and has_recurrence(row):
            changes = series_move_changes(row, changes)
        if occ_key and scope == SCOPE_FOLLOWING:
            recurrence = _following_recurrence(row, occ_key, changes, None if occ_key in pinned_slots else exception)
    except ValueError as exc:
        return {'status': 'argument_required', 'argument': 'rrule', 'message': str(exc),
                'event': row, 'assignments': []}
    op_id = new_id("op")
    assignments: List[Dict[str, Any]] = []
    blocked = _read_only_preflight(store, members, assignments)   # refuse read-only targets BEFORE touching local rows
    if row["id"] in blocked:
        return {"status": "failed", "event": row, "assignments": assignments}
    if from_source:
        for derived in [row] + store.exceptions_for(row['id']):
            store.update_event(derived['id'], {'origin': 'projection', 'time_kind': links.projection_time_kind(derived, store.get_calendar(derived['calendar_id']) or {})})
    before = {e['id']: e for master in members for e in [master] + store.exceptions_for(master['id'])}
    if not from_source and row.get('link_group_id') and not links.source_is(store, row) and set(changes) & set(links.COPY_FIELDS):
        store.update_event(row['id'], {'link_state': links.DIVERGED})
    roots = {master['calendar_id']: master['id'] for master in members}
    # Moving topology must follow accepted writes still addressed to the old
    # resource. Their desired snapshots remain valid until they acknowledge.
    structural = scope == SCOPE_FOLLOWING or bool(_series_delta(row, changes))
    kept_before = store.kept_dates(member_ids) if structural else []
    prior_by_calendar = {}
    if structural:
        for eid, old in before.items():
            prior_by_calendar.setdefault(old['calendar_id'], []).extend(
                i['id'] for i in store.intents_for_event(eid) if i['state'] == INTENT_PENDING)
    targets: List[Dict[str, Any]] = []
    if occ_key and scope == SCOPE_THIS:
        exc_id = _ensure_exception(store, row, occ_key, changes)
        targets.append(store.get_event(exc_id))
    elif occ_key and scope == SCOPE_FOLLOWING:
        new_group = (new_id("lg") if links.source_is(store, row) else row['link_group_id']) if row.get("link_group_id") else ""
        split_uid = new_uid()
        targets.extend(_split_series(store, row, occ_key, changes, recurrence, new_group, split_uid, pinned_slots,
                                     nominal_duration=nominal_duration))
    else:
        series_delta = _series_delta(row, changes)
        _apply_changes(store, row, changes)
        targets.append(store.get_event(row["id"]))
        if series_delta:
            targets.extend(_shift_series_rows(store, row, series_delta, changes, pinned_slots, follow_slot=follow_slot))
    # Linked copies: only time moves to busy copies; full copies get everything but attendees/reminders.
    if propagate and row.get("link_group_id"):
        sibling_changes = _sibling_changes(changes)
        if occ_key and scope == SCOPE_FOLLOWING:
            # The source owns the new bound, even if a copy's readback changed its wire spelling.
            sibling_changes["rrule"] = targets[1]["rrule"]
        for sib in members[1:]:
            if sib["id"] in blocked or store.delete_requested(sib["id"]) or not sibling_changes:
                continue
            cal = store.get_calendar(sib['calendar_id']) or {}
            for derived in [sib] + store.exceptions_for(sib['id']):
                store.update_event(derived['id'], {'origin': 'projection', 'time_kind': links.projection_time_kind(derived, cal)})
            sib = store.get_event(sib['id'])
            if sib.get("title") == BUSY_COPY_TITLE or sib.get("publish_mode") == PUBLISH_BUSY:
                allowed = {k: v for k, v in sibling_changes.items() if k not in ('title', 'description', 'location')}
            else:
                allowed = dict(sibling_changes)
            source_result = targets[1] if occ_key and scope == SCOPE_FOLLOWING else targets[0]
            allowed['time_kind'] = links.projection_time_kind(source_result, cal)
            if occ_key and scope == SCOPE_THIS:
                received = waiting.get(sib['id'], {}).get(occ_key)
                if received is not None:
                    if not _withdrawn(received) and not store.delete_requested(received['id']):
                        result = _stage_update_event(store, received['id'], allowed, scope=scope, owner_tz=owner_tz)
                        assignments.extend(result.get('assignments', []))
                    continue
                exc_id = _ensure_exception(store, sib, occ_key, allowed)
                targets.append(store.get_event(exc_id))
            elif occ_key and scope == SCOPE_FOLLOWING:
                targets.extend(_split_series(store, sib, occ_key, allowed, recurrence, new_group, split_uid, pinned_slots,
                                             nominal_duration=nominal_duration))
            else:
                sib_delta = _series_delta(sib, allowed)
                _apply_changes(store, sib, allowed)
                targets.append(store.get_event(sib["id"]))
                if sib_delta:
                    targets.extend(_shift_series_rows(store, sib, sib_delta, allowed, pinned_slots))
    rsvp_only = set(changes.keys()) == {"my_response"}
    if not from_source and row.get('link_group_id') and not links.source_is(store, row) and set(changes) & set(links.COPY_FIELDS):
        for target in targets:
            if target:
                store.update_event(target['id'], {'link_state': links.DIVERGED})
    kept_moves = {}
    keys = ('kept_master', 'recurrence_id')
    for old in kept_before:
        new = store.get_event(old['id'])
        if new and any(old[k] != new[k] for k in keys):
            kept_moves.setdefault(old['calendar_id'], []).append({'id': old['id'],
                'before': {k: old[k] for k in keys}, 'after': {k: new[k] for k in keys}})
    previous_by_calendar = {}
    for target in targets:
        if target is None:
            continue
        cal = store.get_calendar(target["calendar_id"])
        if cal is None or cal["provider"] == PROVIDER_LOCAL:
            if (not from_source and scope == SCOPE_THIS and 'my_response' in changes
                    and target['master_id'] and not target.get('raw_payload')):
                store.update_event(target['id'], {'raw_payload': LOCAL_OCCURRENCE_RSVP})
            assignments.append({"calendar_id": target["calendar_id"], "event_id": target["id"], "status": INTENT_DONE})
            continue
        store.update_event(target["id"], {"sync_state": "pending"})
        write_kind = "create" if (not target.get("external_id") and not target.get("href") and not target.get("master_id")) else "update"
        births = [i for i in store.intents_for_event(target['id']) if i['kind'] == 'create']
        birth = next((i for i in births if i['state'] in (INTENT_PENDING, INTENT_FAILED, INTENT_CONFLICT, 'uncertain')), None)
        recover_birth = _recover_failed_create(store, birth, explicit_edit=not from_source) if birth else False
        if birth:
            write_kind = 'update'
        kinds: List[str] = []
        if "my_response" in changes and target["calendar_id"] == row["calendar_id"]:
            if not rsvp_only:
                kinds.append(write_kind)     # the other changes go out first…
            kinds.append("rsvp")             # …then the answer, as its own provider call (it waits while the write is pending)
        else:
            kinds.append(write_kind)
        result: Dict[str, Any] = {"status": INTENT_PENDING, "_intent_ids": [birth['id']] if recover_birth else []}
        for kind in kinds:
            target_changes = target.get('_follow_changes', changes)
            payload = {"scope": scope, "changes": {k: v for k, v in target_changes.items() if k != "my_response"}, "send_updates": bool(send_updates)}
            if restore_kept_slot:
                payload['restore_kept_slot'] = True
            if kind == 'update' and 'attendees' in target_changes:
                # A guest an earlier write took out here may still be at the provider: a date edited after its series names them too.
                dropped = (_guest_addresses(before.get(target['id']) or before.get(target.get('master_id')))
                           | store.guests_being_removed(target)) - _guest_addresses(store.get_event(target['id']))
                if dropped:
                    payload['drops_guests'] = sorted(dropped)   # until the provider makes it, nothing later may reach them
            if kind == 'create' and births and json.loads(births[-1]['payload_json']).get('google_meet'):
                payload['google_meet'] = True   # the draft of a withdrawn Meet creation still asks for its Meet
            payload['family_root_id'] = roots[cal['id']]
            if occ_key and scope == SCOPE_FOLLOWING and target['id'] == roots[cal['id']]:
                payload['truncate_before'] = occ_key
            previous = previous_by_calendar.get(cal['id'])
            if previous:
                payload['after_intent_id'] = previous
            else:
                if prior_by_calendar.get(cal['id']):
                    payload['prior_intent_ids'] = prior_by_calendar[cal['id']]
                if birth:
                    payload['after_intent_id'] = birth['id']
                affected = [t['id'] for t in targets if t and t['calendar_id'] == cal['id']]
                payload['restore_rows'] = [{k: v for k, v in before[eid].items() if k not in ('raw_payload','provider','account_id','calendar_name')}
                                           for eid in affected if eid in before]
                payload['created_ids'] = [eid for eid in affected if eid not in before]
            if target.get("_previous_recurrence_id"):
                payload["previous_recurrence_id"] = target["_previous_recurrence_id"]
            if kind == "rsvp":
                payload.update({"response": changes.get("my_response"), "notify_organizer": bool(send_updates)})
            current = store.get_event(target["id"]) or target
            old_target = before.get(target['id'])
            if 'exdates' in target_changes:
                # Remove only exclusions this command actually observed and replaces.
                # Independent occurrence cancellations can exist only in the live ICS.
                payload['previous_exdates'] = (old_target or {}).get('exdates') or ''
            if old_target and old_target.get('master_id') and old_target['master_id'] != current.get('master_id'):
                payload['relocated_from_master'] = old_target['master_id']
                parent = store.get_event(current['master_id'])
                payload['baseline'] = _baseline_before({parent['id']: parent}, current)
                if current['status'] != parent['status']:
                    payload['changes']['status'] = current['status']
            elif kind != 'create' and not _write_etag(store, cal, current):
                payload['baseline'] = _baseline_before(before, target)
            expected = birth['expected_etag'] if recover_birth else _write_etag(store, cal, current)
            if kept_moves.get(cal['id']) and (not previous or (scope == SCOPE_FOLLOWING and kind == 'create')):
                # A suffix may fail after its prefix was acknowledged: the unpublished segment cannot own these slots.
                payload['kept_date_moves'] = kept_moves[cal['id']]
            intent = store.add_intent(kind, cal["account_id"], cal["id"], target["id"], payload, scope=scope, expected_etag=expected, op_id=op_id)
            previous_by_calendar[cal['id']] = intent['id']
            result["_intent_ids"].append(intent["id"])
        assignments.append({"calendar_id": target["calendar_id"], "calendar_name": cal["name"], "event_id": target["id"], **result})
    fresh = store.get_event(targets[0]["id"]) if targets and targets[0] else None
    if propagate and not from_source and fresh and held_series(fresh) and set(changes) & set(links.COPY_FIELDS):
        assignments.extend(_stage_kept_slot(store, fresh))
    out = {"status": "ok", "event": fresh, "assignments": assignments, 'link': links.inspect(store, store.get_event(row['id']))}
    if occ_key and scope == SCOPE_FOLLOWING and len(targets) > 1 and targets[1]:
        out["split_master_id"] = targets[1]["id"]   # «from this date on» lives in a new series: reassignments apply to it
    return out



def _stage_delete_event(store, event_id: str, scope: str = SCOPE_THIS, send_updates: bool = False,
                 cascade: bool = True, from_source: bool = False, series_slot: bool = True, *,
                 expected_series_id=None, unassigned: bool = False) -> Dict[str, Any]:
    """Delete the addressed event; only its chosen source can cascade to following projections.

    ``unassigned``: the owner took the event out of this calendar and keeps it in others.

    A received Google date kept as its own record is one date of its series: deleting the series (or its dates from
    one on) deletes it too, and deleting the record cancels that date in the series' following copies.
    """
    if scope not in SCOPES:
        raise ValueError("scope: this | following | all")
    base_id, occ_key = _series_id(event_id)
    row = store.get_event(base_id)
    if row is None or row.get("deleted_at"):
        return {"status": "not_found", "assignments": []}
    require_series_binding(store, row, scope, expected_series_id)
    row, occ_key = resolve_occurrence(store, row, occ_key, scope)
    if has_recurrence(row) and not occ_key and scope == SCOPE_THIS:
        raise ValueError("a recurring master needs an occurrence id or scope=all")
    if scope == SCOPE_FOLLOWING and not occ_key:
        raise ValueError("scope=following needs an occurrence id")
    kept_record = row if not from_source and series_slot and not occ_key and held_series(row) else None
    rows = deletion_targets(store, row, cascade)
    op_id = new_id("op")
    assignments: List[Dict[str, Any]] = []
    blocked = _read_only_preflight(store, rows, assignments)
    if row["id"] in blocked:
        return {"status": "failed", "assignments": assignments}
    kept_dates = (_waiting_delete_targets(store, [r for r in rows if r['id'] not in blocked], occ_key, scope)
                  if not from_source and cascade else [])
    kept_masters = {master['id'] for record in kept_dates if (master := kept_series_of(store, record)) is not None}
    independent = not from_source and row.get('link_group_id') and not links.source_is(store, row)
    if independent:
        store.update_event(row['id'], {'link_state': links.DIVERGED})
    for target in rows:
        if target["id"] in blocked:
            continue
        before = {e['id']: e for e in [target] + store.exceptions_for(target['id'])}
        cal = store.get_calendar(target["calendar_id"])
        external = cal is not None and cal["provider"] != PROVIDER_LOCAL
        if occ_key and scope == SCOPE_THIS:
            if target['id'] in kept_masters:
                continue   # the waiting date has its own address; do not create a second override
            exc_id = _ensure_exception(store, target, occ_key, {"status": "cancelled"})
            victim = store.get_event(exc_id)
        elif occ_key and scope == SCOPE_FOLLOWING:
            _truncate_series(store, target, occ_key)
            victim = store.get_event(target["id"])
        elif unassigned and external and _same_google_event(store, target):
            # Only this route to the event is dropped: a DELETE through it would remove the event that stays assigned.
            store.drop_reminders_for(target["id"])
            for row_id in [target["id"], *(exc["id"] for exc in store.exceptions_for(target["id"]))]:
                for write in store.intents_for_event(row_id):
                    if write["state"] in (INTENT_PENDING, INTENT_CONFLICT, "uncertain"):
                        store.settle_intent(write["id"], "resolved", {"note": "second route to the same Google event dropped"})
                store.delete_event(row_id, hard=True)
            victim = None
        else:
            store.drop_reminders_for(target["id"])
            for exc in store.exceptions_for(target["id"]):
                store.delete_event(exc["id"])
            if external:
                # the row stays visible (sync_state=pending_delete) until the provider confirms; a conflict keeps it inspectable
                store.update_event(target["id"], {"sync_state": "pending_delete"})
            else:
                store.delete_event(target["id"])
            victim = store.get_event(target["id"])
        if independent and victim:
            store.update_event(victim['id'], {'link_state': links.DIVERGED})
        if cal is None or cal["provider"] == PROVIDER_LOCAL or victim is None or not external:
            assignments.append({"calendar_id": target["calendar_id"], "event_id": target["id"], "status": INTENT_DONE})
            continue
        kind = "update" if (occ_key and scope != SCOPE_ALL) else "delete"
        store.update_event(victim['id'], {'sync_state': 'pending_delete' if kind=='delete' else 'pending'})
        changes = {'status': 'cancelled'} if occ_key and scope == SCOPE_THIS else {}
        payload = {"scope": scope, "changes": changes, "send_updates": bool(send_updates), "op_id": op_id,
                   'baseline': _baseline_before(before, victim), 'family_root_id': target['id'],
                   'restore_rows': [{k: v for k, v in e.items() if k not in ('raw_payload','provider','account_id','calendar_name')}
                                    for e in before.values()]}
        if occ_key and scope == SCOPE_FOLLOWING:
            payload['truncate_before'] = occ_key
        if kind == 'update' and scope == SCOPE_THIS and not from_source and victim.get('kept_master') == target['id']:
            payload['owner_cancelled_received_date'] = True
        intent = store.add_intent(kind, cal["account_id"], cal["id"], victim["id"], payload,
                                  scope=scope, expected_etag=_write_etag(store, cal, victim))
        result = {"status": INTENT_PENDING, "_intent_ids": [intent["id"]]}
        assignments.append({"calendar_id": target["calendar_id"], "calendar_name": cal["name"], "event_id": victim["id"], **result})
    for record in kept_dates:
        assignments.extend(_stage_delete_event(store, record['id'], scope=SCOPE_THIS, send_updates=send_updates,
                                               series_slot=False).get('assignments', []))
    if kept_record is not None:
        assignments.extend(_stage_kept_slot(store, {**kept_record, 'status': 'cancelled'}))
    return {"status": "ok", "assignments": assignments}



def deletion_targets(store, row: Dict[str, Any], cascade: bool = True) -> List[Dict[str, Any]]:
    """Exact linked-master set affected by delete; used by preview and execution alike."""
    return [row] + (links.followers(store, row) if cascade else [])


def _waiting_delete_targets(store, masters, key, scope):
    return [record for master in masters if has_recurrence(master)
            for slot, record in sorted(waiting_instances(store, master['calendar_id']).get(master['id'], {}).items())
            if not record.get('deleted_at') and not store.delete_requested(record['id'])
            and (scope == SCOPE_ALL or (slot == key if scope == SCOPE_THIS else slot >= key))]


def deletion_preview(store, row: Dict[str, Any], occ_key: str, scope: str) -> List[Dict[str, str]]:
    """Every calendar entry a confirmed delete of this address changes, as _stage_delete_event stages it: the
    addressed event and its following copies; for a received date kept as its own record, also the following series
    copies that carry its slot; for a whole-series or «from this date on» delete, also the series' kept dates."""
    target = store.get_event(row["master_id"]) if row.get("master_id") else row
    key = occ_key or (str(row.get("recurrence_id") or "") if row.get("master_id") else "")
    entries = list(deletion_targets(store, target or row))
    if not occ_key and not row.get("master_id") and held_series(row):
        for sib_id, _ in kept_slot_commands(store, row, kept_series_of(store, row), {**row, 'status': 'cancelled'}, True):
            entries.append(store.get_event(sib_id))
    for record in _waiting_delete_targets(store, entries[:], key, scope):
        if scope == SCOPE_THIS:
            master = kept_series_of(store, record)
            entries = [entry for entry in entries if entry['id'] != master['id']]
        entries.extend(deletion_targets(store, record))
    seen, out = set(), []
    for entry in entries:
        if entry and entry["id"] not in seen:
            seen.add(entry["id"])
            out.append({"event_id": entry["id"], "calendar_id": entry["calendar_id"]})
    return out


def _baseline_before(before, target):
    baseline = before.get(target['id'])
    if baseline is None and target.get('master_id') in before:
        master = before[target['master_id']]
        slot = parse_stored(target['recurrence_id'])
        baseline = {**master, 'start_utc': iso_utc(slot),
                    'end_utc': iso_utc(_occurrence_end(master, slot)),
                    'rrule': '', 'rdates': '', 'exdates': ''}
    return {k: v for k, v in (baseline or {}).items()
            if k not in ('raw_payload','provider','account_id','calendar_name')}


def _guest_addresses(row) -> set:
    return {calendar_address(guest.get('email')) for guest in json.loads((row or {}).get('attendees_json') or '[]')}


def _write_etag(store, calendar, event):
    if calendar['provider'] in CALDAV_PROVIDERS and event.get('master_id'):
        return str((store.get_event(event['master_id']) or {}).get('etag') or '')
    return str(event.get('etag') or '')


def _apply_changes(store, row: Dict[str, Any], changes: Dict[str, Any]) -> None:
    fields: Dict[str, Any] = {}
    for key in ("start_utc", "end_utc", "all_day", "tz", "time_kind", "title", "description", "location", "visibility",
                "availability", "rrule", "my_response", "status", "exdates", "rdates"):
        if key in changes and changes[key] is not None:
            fields[key] = changes[key]
    if 'time_kind' in fields:
        fields['time_kind'] = links.projection_time_kind({**row, **fields}, store.get_calendar(row['calendar_id']) or {})
    if "attendees" in changes and changes["attendees"] is not None:
        fields["attendees_json"] = json.dumps(changes["attendees"], ensure_ascii=False)
    if "reminders" in changes and changes["reminders"] is not None:
        fields["reminders_json"] = reminders_to_json(changes["reminders"])   # [] = none for this event, 'default' = by the rules
        store.drop_reminders_for(row["id"])
        if row.get("master_id"):
            store.drop_reminders_for_occurrence(row["master_id"], str(row.get("recurrence_id") or ""))
            store.drop_reminders_for_occurrence(row["master_id"], str(row.get("start_utc") or ""))
    if fields:
        store.update_event(row["id"], fields)
        if row.get("rrule") and fields.get("rrule") == "" and not (fields.get("rdates") or fields.get("exdates")) and not row.get("master_id"):
            store.update_event(row['id'], {'exdates': '', 'rdates': ''})
            from reminders import notice_id_for
            start_key = str(fields.get("start_utc") or row["start_utc"])
            for previous in store.settled_reminders_for_split(row["id"], ""):
                if previous["recurrence_id"] and previous["occurrence_start_utc"] == start_key:
                    store.carry_settled_reminder(previous, row["id"], start_key, "", previous["fire_at_utc"],
                        notice_id_for(row["id"], start_key, previous["offset_min"]))
            for override in store.exceptions_for(row['id']):
                store.drop_reminders_for(override['id'])
                store.delete_event(override['id'])
        if any(k in fields for k in ("start_utc", "end_utc", "status", "rrule")) and not row.get("master_id"):
            # a moved single event: its queue is replanned; for an exception the queue row stays and is re-read at delivery
            store.drop_reminders_for(row["id"])


def _sibling_changes(changes: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in changes.items() if k in links.COPY_FIELDS}


def _group_masters(store, row: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The event and its linked copies — never the stored exception rows that share the link_group_id."""
    group = row.get("link_group_id") or ""
    return store.group_masters(group) if group else [row]


def _read_only_preflight(store, rows: List[Dict[str, Any]], assignments: List[Dict[str, Any]]) -> set:
    """Read-only external calendars are refused before any local mutation; returns the ids that must be skipped."""
    blocked = set()
    for target in rows:
        disputed = next((r for r in [target] + store.exceptions_for(target['id'])
                         if r.get('sync_state') == 'conflict'
                         or any(store.needs_reconciliation(i) for i in store.intents_for_event(r['id']))), None)
        if disputed:
            blocked.add(target['id'])
            assignments.append({'calendar_id': target['calendar_id'], 'event_id': disputed['id'],
                                'status': INTENT_CONFLICT, 'message': 'сначала cal_events(id=' + disputed['id'] + '), затем выбор local/provider'})
            continue
        cal = store.get_calendar(target["calendar_id"])
        if cal is None or cal.get('deleted_at'):
            blocked.add(target['id'])
            assignments.append({'calendar_id': target['calendar_id'], 'event_id': target['id'],
                                'status': INTENT_FAILED, 'message': 'календарь удалён или отключён; запись не изменена'})
            continue
        if cal is not None and cal["provider"] != PROVIDER_LOCAL and not cal.get("writable", True):
            blocked.add(target["id"])
            assignments.append({"calendar_id": target["calendar_id"], "calendar_name": cal["name"], "event_id": target["id"], "status": INTENT_FAILED,
                                "message": "календарь только для чтения"})
    return blocked


def _series_delta(master: Dict[str, Any], changes: Dict[str, Any]) -> Optional[timedelta]:
    """How far a whole series moves when its master start changes (None when the start does not change)."""
    if not has_recurrence(master) or not changes.get("start_utc"):
        return None
    old, new = parse_stored(master.get("start_utc")), parse_stored(changes.get("start_utc"))
    if old is None or new is None or old == new:
        return None
    return recurrence_time_delta(old, new, {**master, **changes})


def _check_moved_slots(slots):
    if len(set(slots)) != len(slots):
        raise UnrepresentableSeriesMove('The series move has overlapping occurrence identities. Choose a different start.')


def _caldav_move_order(rows):
    """Vacate each destination's previous VEVENT before installing its replacement."""
    _check_moved_slots([row['recurrence_id'] for row in rows])
    _check_moved_slots([row['_previous_recurrence_id'] for row in rows])
    by_old = {row['_previous_recurrence_id']: row for row in rows}
    dependencies = {old: (new,) if new != old and new in by_old else ()
                    for old, row in by_old.items() for new in (row['recurrence_id'],)}
    try:
        return [by_old[old] for old in TopologicalSorter(dependencies).static_order()]
    except CycleError as exc:
        raise UnrepresentableSeriesMove('The series move would exchange occupied occurrence identities. Choose a different start.') from exc


def _shift_series_rows(store, master: Dict[str, Any], delta: timedelta, changes=None, pinned_slots=(), *, follow_slot=None) -> List[Dict[str, Any]]:
    """Move relative slots, but keep explicitly supplied absolute date sets.

    Provider snapshots may replace EXDATE/RDATE while moving the anchor. Owner
    moves that omit those sets still shift the existing sets with the series.
    """
    target = {**master, **(changes or {})}
    def shifted(csv: str, field: str) -> str:
        out = []
        for x in str(csv or "").split(","):
            dt = parse_stored(x) if x else None
            shift = shift_series_slot(master, target, dt, delta) if dt and field == 'exdates' else (
                shift_recurrence_time(target, dt, delta) if dt else None)
            out.append(iso_utc(shift) if shift else x)
        return ",".join(v for v in out if v)
    fields = {}
    if master.get("exdates") and 'exdates' not in (changes or {}):
        fields["exdates"] = shifted(master["exdates"], 'exdates')
    if master.get("rdates") and 'rdates' not in (changes or {}):
        fields["rdates"] = shifted(master["rdates"], 'rdates')
    if fields:
        store.update_event(master["id"], fields)
    moved: List[Dict[str, Any]] = []
    for exc in store.exceptions_for(master["id"]):
        rid, s, e = parse_stored(exc.get("recurrence_id")), parse_stored(exc.get("start_utc")), parse_stored(exc.get("end_utc"))
        upd = {}
        projection = None
        kind = event_time_kind(exc)
        effective_delta = delta
        if rid is not None:
            shifted_slot = shift_series_slot(master, target, rid, delta)
            upd["recurrence_id"] = iso_utc(shifted_slot)
            if follow_slot is not None:
                projection = follow_slot(upd['recurrence_id'])
                if projection is None:
                    raise UnrepresentableSeriesMove(
                        f'Cannot follow the source: occurrence {exc["recurrence_id"]} would move to '
                        f'{upd["recurrence_id"]}, where the source has no occurrence. The copy was left unchanged.')
            if kind == 'absolute':
                effective_delta = shifted_slot.astimezone(timezone.utc) - rid.astimezone(timezone.utc)
        if projection is not None:
            # Follow supplies the final source state. Shifting a diverged
            # interval first could reject it or freeze it in a provider intent.
            _apply_changes(store, exc, projection)
        elif s is not None and e is not None and exc.get('recurrence_id') not in pinned_slots:
            zone = get_tz(exc.get('tz') or master.get('tz') or '')
            if s == rid and kind == 'floating' and get_tz(exc.get('tz') or '') == get_tz(master.get('tz') or ''):
                shifted_start = shifted_slot  # a slot-aligned start follows the nominal wall clock through a gap
            else:
                shifted_start = _shift_instant(s, effective_delta, kind == 'date', zone, kind == 'floating')
            duration = _event_duration(s, e, kind, zone)
            shifted_end = (_shift_instant(e, effective_delta, True, zone) if kind == 'date'
                           else _end_at(shifted_start, duration, kind, zone))
            if (kind == 'floating' and exc.get('status') != 'cancelled' and not exc.get('deleted_at')
                    and nonexistent_wall(shifted_end)):
                # An imaginary end and its normalized alias serialize to the same UTC/CalDAV value.
                # Once stored, an ordinary longer override would be indistinguishable from this move.
                raise UnrepresentableSeriesMove(
                    f'Cannot preserve the duration of occurrence {exc["id"]}: its moved end '
                    f'{shifted_end:%Y-%m-%d %H:%M} does not exist in {zone}. Choose a different start '
                    'for the series or move this occurrence separately first.')
            upd.update(start_utc=iso_utc(shifted_start), end_utc=iso_utc(shifted_end))
        if upd:
            store.update_event(exc["id"], upd)
            fresh = store.get_event(exc["id"])
            if fresh is not None and (fresh.get("external_id") or fresh.get("href") or fresh.get("master_id")):
                fresh["_previous_recurrence_id"] = exc.get("recurrence_id")   # the provider still knows it under the old slot
                if projection is not None:
                    fresh['_follow_changes'] = projection
                moved.append(fresh)
    for record in store.kept_dates([master["id"]]):
        # A received date kept as its own record keeps its own time; the slot it holds moves with the series.
        rid = parse_stored(record.get("recurrence_id"))
        if rid is not None:
            store.update_event(record["id"], {"recurrence_id": iso_utc(shift_series_slot(master, target, rid, delta))})
    if (store.get_calendar(master['calendar_id']) or {}).get('provider') in CALDAV_PROVIDERS:
        return _caldav_move_order(moved)
    _check_moved_slots([row['recurrence_id'] for row in moved])
    return moved


def _shift_for_scope_all(row: Dict[str, Any], occ_key: str, scope: str, changes: Dict[str, Any], exception,
                         requested: Dict[str, Any], owner_tz, nominal_duration=None) -> Dict[str, Any]:
    """«All of them at 19:00», said about one occurrence: move the series by the same delta, never re-anchor DTSTART
    to that later date (that would silently drop every earlier occurrence)."""
    if not (occ_key and scope == SCOPE_ALL and changes.get("start_utc")):
        return changes
    effective_start = exception["start_utc"] if exception else occ_key
    occ_s, new_s = parse_stored(effective_start), parse_stored(changes.get("start_utc"))
    m_s, m_e = parse_stored(row.get("start_utc")), parse_stored(row.get("end_utc"))
    if occ_s is None or new_s is None or m_s is None:
        return changes
    new_e = parse_stored(changes.get("end_utc"))
    if changes.get('all_day', row.get('all_day')):
        zone = get_tz(changes.get('tz') or row.get('tz') or '')
        first = m_s.astimezone(zone).date() + (new_s.astimezone(zone).date() - occ_s.astimezone(zone).date())
        days = (new_e.astimezone(zone).date() - new_s.astimezone(zone).date()).days if new_e else (
            m_e.astimezone(zone).date() - m_s.astimezone(zone).date()).days
        return {**changes, 'start_utc': iso_utc(datetime.combine(first, datetime.min.time(), tzinfo=zone)),
                'end_utc': iso_utc(datetime.combine(first + timedelta(days=max(1, days)), datetime.min.time(), tzinfo=zone))}
    floating = event_time_kind({**row, **changes}) == 'floating'
    if exception is None and owner_tz is not None and floating and event_time_kind(row) == 'floating':
        zone = get_tz(row.get('tz') or '')
        first = parse_stored(requested['start_utc'])
        last = parse_stored(requested.get('end_utc'))
        # A normalized display is an alias, not a new recurrence anchor. Keep
        # the nominal slot when it was re-entered (also for an end-only edit).
        nominal = _generated_spring_alias(row, occ_s) or occ_s.astimezone(zone)
        desired = nominal if first == series_slot_time(row, occ_key, owner_tz) else first.astimezone(owner_tz)
        shifted = shift_recurrence_time(row, m_s, desired.replace(tzinfo=None) - nominal.replace(tzinfo=None))
        duration = nominal_duration if nominal_duration is not None else (
            _event_duration(first, last, 'floating', owner_tz) if last else None)
        end = _end_at(shifted, duration, 'floating', zone) if duration is not None else _occurrence_end(row, shifted)
    else:
        shifted = shift_recurrence_time(row, m_s, recurrence_time_delta(occ_s, new_s, row))
        if floating and nominal_duration is not None:
            end = _end_at(shifted, nominal_duration, 'floating', get_tz(changes.get('tz') or row.get('tz') or ''))
        elif floating and (new_e or m_e):
            end = _occurrence_end({**row, **changes} if new_e else row, shifted)
        else:
            duration = (new_e - new_s) if new_e else ((m_e - m_s) if m_e else timedelta(hours=1))
            end = _end_at(shifted, duration, 'absolute', None)
    return {**changes, 'start_utc': iso_utc(shifted), 'end_utc': _series_end_utc(end, 'floating' if floating else 'absolute')}


def _ensure_exception(store, master: Dict[str, Any], occ_key: str, changes: Dict[str, Any]) -> str:
    """One stored row per changed occurrence (RECURRENCE-ID); create it on first change."""
    from providers import materialized_event_status
    changes = {k: v for k, v in changes.items() if k != "rrule"}   # a single occurrence has no rule of its own
    for exc in store.exceptions_for(master["id"]):
        if str(exc.get("recurrence_id") or "") == occ_key:
            _apply_changes(store, exc, changes)
            return exc["id"]
    occ_start = parse_stored(occ_key) or parse_stored(master['start_utc'])
    row = {k: master.get(k) for k in ("calendar_id", "uid", "visibility", "availability", "is_primary", "title", "description", "status",
                                       "location", "tz", "time_kind", "all_day", "organizer", "attendees_json", "origin", "link_group_id", "link_state")}
    row['status'] = materialized_event_status(master, store, occurrence_key=occ_key)
    row["reminders_json"] = "[]"  # no own override: later whole-series reminder edits remain effective
    # The exception has NO provider identity of its own: Google resolves the instance id from the master + recurrence key,
    # CalDAV writes it inside the master's resource (roast/triad F01).
    row.update({"start_utc": iso_utc(occ_start), "end_utc": iso_utc(_occurrence_end(master, occ_start)), "rrule": "", "master_id": master["id"],
                "recurrence_id": occ_key, "external_id": "", "href": "", "etag": "",
                "sync_state": "synced" if not master.get("external_id") and not master.get("href") else "pending"})
    saved = store.insert_event(row)
    _apply_changes(store, saved, changes)
    return saved["id"]


def _partition_recurrence(master, cut):
    """Partition generated slots; COUNT includes EXDATE'd slots and excludes extra RDATEs."""
    first = parse_stored(master['start_utc'])
    text = str(master.get('rrule') or '')
    zone = get_tz(master.get('tz') or '')
    prefix = ''
    if text:
        from dateutil.rrule import rrulestr
        validate_rrule_interval(text)
        rule = rrulestr(normalize_rrule_until(text, zone), dtstart=first.astimezone(zone), forceset=True)
        first, before = None, 0
        for slot in rule:
            if slot >= cut:
                first = slot
                break
            before += 1
        parts = [part for part in text.split(';') if part and not part.upper().startswith(('UNTIL=', 'COUNT='))]
        if before and first is None and any(part.upper().startswith('COUNT=') for part in text.split(';')):
            parts.append('COUNT=' + str(before))
        else:
            kind = 'date' if master.get('all_day') else 'floating' if event_time_kind(master) == 'floating' else 'utc'
            bound = cut - timedelta(seconds=1)
            until = (bound.astimezone(zone).strftime('%Y%m%d' if kind == 'date' else '%Y%m%dT%H%M%S')
                     if kind != 'utc' else bound.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
            previous = next((p.split('=', 1)[1] for p in normalize_rrule_until(text, zone, kind).split(';')
                             if p.upper().startswith('UNTIL=')), '')
            parts.append('UNTIL=' + min(until, previous or until))
        prefix = ';'.join(parts)
        text = ';'.join('COUNT=' + str(int(part.split('=', 1)[1]) - before)
                        if part.upper().startswith('COUNT=') else part for part in text.split(';')) if first else ''
    elif first < cut:
        first = None
    return first, text, prefix


def _following_recurrence(master, occ_key, changes, exception):
    """Preflight the suffix; the selected union member need not be its generator anchor."""
    cut = parse_stored(occ_key)
    first, text, prefix = _partition_recurrence(master, cut)
    effective = parse_stored((exception or {}).get('start_utc')) or cut
    requested = parse_stored(changes.get('start_utc')) or effective
    target = {**master, **changes}
    new_cut = following_series_start(target, cut, effective, requested)
    delta = recurrence_time_delta(cut, new_cut, target)
    if 'rrule' in changes:
        return {'start': new_cut, 'delta': delta, 'rrule': changes['rrule'], 'prefix': prefix}
    anchor = shift_recurrence_time(target, first, delta) if first else new_cut
    basis = {**target, 'start_utc': iso_utc(first or cut), 'rrule': text}
    return {'start': anchor, 'delta': delta, 'rrule': shifted_rrule(basis, anchor), 'prefix': prefix}


def _truncate_series(store, master: Dict[str, Any], occ_key: str, keep_later_exceptions: bool = False, recurrence=None) -> List[Dict[str, Any]]:
    """End before the canonical slot, keeping UNTIL in the DTSTART value kind (RFC 5545)."""
    occ = parse_stored(occ_key)
    if occ is None:
        return []
    # A following-delete must also remove explicit extra dates past the cut;
    # RRULE truncation alone leaves RDATE occurrences live at the source.
    fields = {'rrule': recurrence['prefix'] if recurrence is not None else _partition_recurrence(master, occ)[2]}
    for field in ("rdates", "exdates"):
        fields[field] = ",".join(x for x in str(master.get(field) or "").split(",") if x and x < occ_key)
    if not master.get('rrule') and str(master.get('start_utc') or '') >= occ_key:
        fields['exdates'] = ','.join(sorted(set(filter(None, fields['exdates'].split(','))) | {master['start_utc']}))
    store.update_event(master["id"], fields)
    later = []
    for exc in store.exceptions_for(master["id"]):
        if str(exc.get("recurrence_id") or "") >= occ_key:
            if keep_later_exceptions:
                later.append(exc)
            else:
                store.delete_event(exc["id"])
    store.drop_reminders_for(master["id"])
    return later


def _split_series(store, master: Dict[str, Any], occ_key: str, changes: Dict[str, Any], recurrence, new_group: str = "", split_uid: str = "", pinned_slots=(), *, nominal_duration=None) -> List[Dict[str, Any]]:
    """«Starting from this date»: truncate the old series, start a new one carrying the changes.

    Later exceptions move to the new series (their date keeps the edit, the slot follows the new wall time);
    linked copies split together under one new link group.
    """
    from providers import materialized_event_status
    m_start, m_end = parse_stored(master["start_utc"]), parse_stored(master["end_utc"])
    occ_start = parse_stored(occ_key) or m_start
    duration = (m_end - m_start) if (m_start and m_end) else timedelta(hours=1)
    cut_exception = (next(iter(store.exceptions_for(master['id'], slots=(occ_key,))), None)
                     if occ_key not in pinned_slots else None)
    cut_start = parse_stored(cut_exception.get('start_utc')) if cut_exception else None
    # A moved cut has two times: its original recurrence slot and its effective
    # start. Even when a caller submits the displayed start with an end edit,
    # only a change from the effective start moves the following series.
    cut_effective = cut_start or occ_start
    requested_start = parse_stored(changes.get("start_utc")) or cut_effective
    elapsed_shift = requested_start - cut_effective
    target = {**master, **changes}
    new_start, slot_shift = recurrence['start'], recurrence['delta']
    requested_end = parse_stored(changes.get("end_utc"))
    new_duration = (requested_end - requested_start) if requested_end else duration
    kind = event_time_kind(target)
    if kind == 'floating' and nominal_duration is not None:
        new_end = _end_at(new_start, nominal_duration, kind, get_tz(target.get('tz') or ''))
    elif kind == 'absolute':
        new_end = _end_at(new_start, new_duration, kind, None)
    else:
        # A start-only edit moves the cut, not either endpoint used to measure the original span.
        span = {**target, 'start_utc': iso_utc(requested_start), 'end_utc': iso_utc(requested_end)} if requested_end else master
        new_end = _occurrence_end(span, new_start)
    new_end_utc = _series_end_utc(new_end, kind)
    new_cut_start = requested_start
    cut_end = parse_stored(cut_exception.get('end_utc')) if cut_exception else None
    new_cut_end = requested_end or (cut_end + elapsed_shift if cut_end else new_cut_start + duration)
    cut_basis = {**master, **(cut_exception or {}), **changes}
    cut_kind = event_time_kind(cut_basis)
    if cut_basis.get('all_day'):
        cut_span = {**cut_basis, 'start_utc': iso_utc(requested_start if requested_end else cut_effective), 'end_utc': iso_utc(requested_end or cut_end or m_end)}
        new_cut_end = _occurrence_end(cut_span, new_cut_start)
    elif cut_kind == 'floating' and cut_exception:
        if nominal_duration is not None:
            new_cut_end = _end_at(new_cut_start, nominal_duration, cut_kind, get_tz(cut_basis.get('tz') or ''))
        elif cut_end and not requested_end:
            cut_span = {**cut_basis, 'start_utc': iso_utc(cut_effective), 'end_utc': iso_utc(cut_end)}
            new_cut_end = _occurrence_end(cut_span, new_cut_start)
    edit_cut_times = cut_exception and (changes.get('start_utc') or changes.get('end_utc'))
    new_cut_end_utc = _series_end_utc(new_cut_end, cut_kind) if edit_cut_times else ''
    later = _truncate_series(store, master, occ_key, keep_later_exceptions=True, recurrence=recurrence)
    moved_slots = [(exc, iso_utc(shift_recurrence_time(target, key, slot_shift)))
                   for exc in later if (key := parse_stored(exc.get('recurrence_id'))) is not None]
    _check_moved_slots([key for _, key in moved_slots])
    # EXDATE/RDATE at/after the cut belong to the new series (shifted with it); the old one keeps only the earlier ones
    row = {k: master.get(k) for k in ("calendar_id", "visibility", "availability", "is_primary", "title", "description", "location", "tz", "time_kind",
                                       "all_day", "organizer", "attendees_json", "my_response", "reminders_json", "origin", "status")}
    row['status'] = materialized_event_status(master, store)
    def _shift_csv(csv: str) -> str:
        out = []
        for x in str(csv or "").split(","):
            if x and x >= occ_key:
                dt = parse_stored(x)
                out.append(iso_utc(shift_recurrence_time(target, dt, slot_shift)) if dt is not None else x)
        return ",".join(out)
    row.update({"uid": split_uid or new_uid(), "start_utc": iso_utc(new_start), "end_utc": new_end_utc, "link_group_id": new_group,
                "exdates": _shift_csv(master.get("exdates")), "rdates": _shift_csv(master.get("rdates")),
                "rrule": recurrence['rrule'], "sync_state": "synced"})
    saved = store.insert_event(row)
    # A following edit replaces the series ID, not the occurrence's history.
    # Carry already sent/uncertain notices into the new identity before the
    # caller replans: an unchanged meeting must not get a second push just
    # because its title or future segment changed.
    from reminders import notice_id_for
    later_by_original = {str(exc.get("recurrence_id") or ""): exc for exc in later}
    for previous in store.settled_reminders_for_split(master["id"], occ_key):
        old_effective = parse_stored(previous["occurrence_start_utc"])
        old_original = parse_stored(previous["recurrence_id"] or previous["occurrence_start_utc"])
        old_fire = parse_stored(previous["fire_at_utc"])
        if old_effective is None or old_original is None or old_fire is None:
            continue
        if not previous["recurrence_id"] and old_effective < occ_start and not any(
                str(exc.get("start_utc") or "") == iso_utc(old_effective) for exc in later):
            continue  # an identity-less earlier occurrence is not in this segment
        candidates = {iso_utc(old_original)} if old_original >= occ_start else set()
        if not previous["recurrence_id"]:
            # Legacy rows lost original-slot identity. An exception sharing
            # the effective time may have been the one sent; conservatively
            # preserve both possible terminal identities, never resend either.
            candidates.update(str(exc.get("recurrence_id") or "") for exc in later
                              if str(exc.get("start_utc") or "") == iso_utc(old_effective))
        for old_key in candidates:
            original_dt = parse_stored(old_key)
            if original_dt is None:
                continue
            exception = later_by_original.get(old_key)
            if exception is not None and (old_key != occ_key or old_key in pinned_slots):
                # Later exceptions retain their explicit start when the master
                # moves; only their recurrence key follows the new series wall time.
                effective = iso_utc(old_effective)
                fire_at = iso_utc(old_fire)
            elif exception is not None:
                # The cut exception retains its own effective time unless it moves.
                effective = iso_utc(new_cut_start)
                fire_at = iso_utc(new_cut_start - timedelta(minutes=int(previous["offset_min"])))
            else:
                effective = iso_utc(shift_recurrence_time(target, old_effective, slot_shift))
                fire_at = iso_utc(shift_recurrence_time(target, old_fire, slot_shift))
            # The owner chose a fresh reminder for a genuinely moved meeting.
            # A content-only split retains sent/unknown history; a changed effective
            # start has a new notification slot, not a retry of the old send.
            if effective != iso_utc(old_effective):
                continue
            original = iso_utc(shift_recurrence_time(target, original_dt, slot_shift))
            store.carry_settled_reminder(previous, saved["id"], effective, original, fire_at,
                                        notice_id_for(saved["id"], effective, previous["offset_min"], original))
    _apply_changes(store, saved, {k: v for k, v in changes.items() if k not in ("start_utc", "end_utc", "rrule")})
    moved: List[Dict[str, Any]] = []
    for exc, new_key in moved_slots:
        upd = {"master_id": saved["id"], "recurrence_id": new_key, "uid": saved["uid"], "link_group_id": new_group,
               **({"kept_master": saved["id"]} if exc.get("kept_master") else {}),
               "status": materialized_event_status(exc, store),
               "external_id": "", "href": "", "etag": "", "sync_state": "synced" if not master.get("external_id") and not master.get("href") else "pending"}
        if str(exc.get("recurrence_id") or "") == occ_key and occ_key not in pinned_slots:
            # Its recurrence key follows the segment, while its individual
            # effective time remains separate from the series anchor.
            if edit_cut_times:
                upd.update({"start_utc": iso_utc(new_cut_start), "end_utc": new_cut_end_utc})
            upd.update({k: v for k, v in changes.items() if k in
                        ("title", "description", "location", "visibility", "availability", "all_day", "time_kind", "tz") and v is not None})
        store.update_event(exc["id"], upd)
        moved.append(store.get_event(exc["id"]))
    for record in store.kept_dates([master["id"]]):
        # A received date kept as its own record from the cut on belongs to the new series, at its shifted slot.
        if str(record.get("recurrence_id") or "") >= occ_key:
            old_key = parse_stored(record["recurrence_id"])
            store.update_event(record["id"], {"kept_master": saved["id"],
                                              "recurrence_id": iso_utc(shift_recurrence_time(target, old_key, slot_shift))})
    # the moved exceptions are written to the provider after the new master exists (they resolve through it)
    return [store.get_event(master["id"]), store.get_event(saved["id"]), *moved]


# ── intents ─────────────────────────────────────────────────────────

def _recover_failed_create(store, birth, explicit_edit=False) -> bool:
    """A new owner edit may recover a retained, transient-unknown creation.

    Reuse the original desired snapshot and version, not the edited display row
    or an ETag imported by sync. Only the creation's verified ACK releases its
    successor. Attempts survive so a retry cannot masquerade as first revival.
    Called inside the owner's staging transaction; no provider I/O here.
    """
    if birth['state'] != INTENT_FAILED:
        return False
    payload = json.loads(birth.get('payload_json') or '{}')
    previous = json.loads(birth.get('result_json') or '{}')
    recoverable = ('network', 'server', 'retry') + (('auth', 'forbidden', 'http') if explicit_edit else ())
    if not payload.get('desired') or previous.get('kind') not in recoverable:
        return False
    store.settle_intent(birth['id'], INTENT_PENDING,
                        {'note': 'owner edit requests original creation recovery', 'previous': previous})
    return True


DATE_ADDRESS = ('start_utc', 'tz', 'time_kind', 'all_day', 'rrule', 'rdates', 'exdates')   # what names one date of a series


def _claim_creation(store, intent, event, payload):
    """What a Meet creation says as it leaves: ``(event, payload)``. One local transaction, after its token is ready.

    Google is known not to have the event yet, so it is created from the owner's latest draft, and the edits waiting
    behind it need no request of their own: its answer settles them (``in_creation``). It mails the guests of the last
    command that asked for a notice, less whoever was dropped since. A guest added quietly after that command would be
    mailed too, so the last edit stays queued to add them without a notice. A guest taken out, also by a command that
    failed, is not named at all until a later command gives the guests anew. Afterwards every write is an ordinary one.

    ``desired`` and ``send_updates`` say what was sent last, for reading it back; ``asked`` keeps the owner's own request.
    Each attempt starts from that request and the edits still waiting, so an edit refused with one attempt lends its
    notice to no other."""
    def only(row, kept):
        return json.dumps([guest for guest in json.loads(row['attendees_json'] or '[]') if calendar_address(guest.get('email')) in kept], ensure_ascii=False)
    with store.transaction() as tx:
        current = tx.current_leased_intent(intent)
        if current is None:
            raise ProviderError('retry', 'операция больше не принадлежит этой попытке; ничего не отправлено', unsent=True)
        if tx.delete_requested(event['id']):
            raise ProviderError('unsupported', 'событие удалено раньше, чем отправлено; в Google ничего не создано', unsent=True)
        creation = json.loads(current['payload_json'])
        asked = creation.get('asked') or {'desired': creation['desired'], 'send_updates': bool(creation.get('send_updates'))}
        draft, folded = asked['desired'], []
        named, out = _guest_addresses(draft), set()   # everyone named so far, and who of them was taken out
        told = set(named) if asked['send_updates'] else set()
        writes = tx.intents_for_event(event['id'])
        writes = [write for write in writes[[write['id'] for write in writes].index(intent['id']) + 1:]
                  if write['kind'] == 'update' and write['state'] in (INTENT_PENDING, INTENT_FAILED)]
        for write in writes:
            step = json.loads(write['payload_json'])
            failed, guests = write['state'] == INTENT_FAILED, _guest_addresses(step['desired'])
            if failed and not step.get('drops_guests'):   # reported as failed: it takes guests back but authorizes nothing
                continue
            if failed:
                out |= named - guests
            elif 'attendees' in (step.get('changes') or {}):
                out = named - guests
            named |= guests
            told = (told & guests) - out
            if failed:
                continue
            if any(step['desired'][key] != draft[key] for key in DATE_ADDRESS) and tx.date_edited_between(event['id'], intent['id'], write['id']):
                raise ProviderError('conflict', 'не отправлено: расписание серии изменено после правки её отдельной даты. '
                                    'Открой её через cal_events по id, сними черновик выбором provider (в Google её нет) и создай серию заново', unsent=True, reason='edited_dates')
            if step.get('send_updates'):
                told = guests - out
            draft = step['desired']
            folded.append(write)
        kept = _guest_addresses(draft) - out
        draft = {**draft, 'attendees_json': only(draft, kept)}
        if told and kept - told:
            if folded:   # otherwise the guests left out here are the ones a failed step had already dropped
                tx.amend_payload(folded.pop()['id'], desired=draft, changes={'attendees': json.loads(draft['attendees_json'])}, send_updates=False)
            draft = {**draft, 'attendees_json': only(draft, told)}
        for write in writes:   # a removal is made by the creation that does not name its guest (``left_out``)
            tx.amend_payload(write['id'], in_creation=write in folded, left_out=bool(json.loads(write['payload_json']).get('drops_guests')))
        said = {'asked': asked, 'desired': draft, 'send_updates': bool(told), 'submitted': True}
        tx.amend_payload(intent['id'], **said)
    return {**event, **draft}, {**payload, **said}


def _predecessor(store, intent: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Ordinary event ordering uses durable insertion order, not wall-clock time; a retried command keeps its place."""
    older = store.queued_before(intent, intent['event_id'])
    if older:
        return older[-1]
    event = json.loads(intent.get('payload_json') or '{}').get('desired') or store.get_event(intent['event_id'])
    if event and event.get("master_id"):
        writes = [i for i in store.queued_before(intent, event['master_id']) if i['kind'] in ('create', 'update')]
        if writes:
            return writes[-1]
    return None


def _blocked_by(store, intent: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The predecessor when it is still pending (wait), or when it died while this intent was already queued (do not run);
    a NEW intent the owner issued after the failure is a fresh attempt and passes."""
    payload = json.loads(intent.get('payload_json') or '{}')
    dependency = payload.get('after_intent_id')
    for earlier in payload.get('prior_intent_ids', []):
        predecessor = store.get_intent(earlier)
        if (predecessor and predecessor['state'] == 'resolved' and predecessor['kind'] != 'create'
                and not payload.get('source_connection')
                and json.loads(predecessor.get('result_json') or '{}').get('outcome') == 'withdrawn'):
            before = json.loads(predecessor.get('payload_json') or '{}')
            if before.get('source_connection') and not depends_on_caldav_address(payload, before):
                continue
        if predecessor is None or predecessor['state'] != INTENT_DONE:
            return predecessor or {'id': earlier, 'state': INTENT_FAILED}
    if dependency:
        predecessor = store.get_intent(dependency)
        if predecessor is None or predecessor['state'] != INTENT_DONE:
            return predecessor or {'id': dependency, 'state': INTENT_FAILED}
    event = store.get_event(intent['event_id'])
    if event and not event.get('external_id') and not event.get('href'):
        births = [i for i in store.intents_for_event(event['id']) if i['kind'] == 'create'
                  and i['state'] != 'resolved' and json.loads(i['payload_json']).get('after_intent_id')]
        if births and births[0]['id'] != intent['id'] and births[0]['state'] != INTENT_DONE:
            return births[0]
    pred = _predecessor(store, intent)
    if pred is not None and pred.get("state") == INTENT_PENDING:
        return pred
    if pred is not None and pred.get("state") in (INTENT_FAILED, INTENT_CONFLICT):
        def _op(i: Dict[str, Any]) -> str:
            try:
                return str((json.loads(i.get("payload_json") or "{}") or {}).get("op_id") or "")
            except ValueError:
                return ""
        mine, theirs = _op(intent), _op(pred)
        if mine and theirs and mine == theirs:
            return pred   # the tail of the same owner command: it shares the failure
    # A new command is a fresh attempt (and the way out of a stuck event), except towards a guest taken out before it.
    return _unmade_guest_removal(store, intent)


def _unmade_guest_removal(store, intent, waiting=True):
    desired = json.loads(intent.get('payload_json') or '{}').get('desired') or store.get_event(intent['event_id']) or {}
    return store.unmade_guest_removal(intent, desired.get('master_id') or '', waiting=waiting)


def _fail_after_predecessor(store, intent: Dict[str, Any], pred: Dict[str, Any]) -> Dict[str, Any]:
    removal = _unmade_guest_removal(store, intent, waiting=False)
    if removal is not None:   # both stay for one comparison: a retry repeats them in order, the provider's version drops both
        message = f"не отправлено: здесь гость уже убран, а у провайдера это не подтверждено; сначала cal_events(id={removal['event_id']}), затем выбор local/provider"
        store.update_event(removal['event_id'], {'sync_state': 'conflict'})
        return (_finish(store, intent, INTENT_CONFLICT, {"error": message, "blocked_by": removal["id"]}, "conflict")
                or {"status": INTENT_CONFLICT, "message": message})
    message = _after_failure(pred.get('state'))
    return (_finish(store, intent, INTENT_FAILED, {"error": message, "blocked_by": pred["id"]}, "failed")
            or {"status": INTENT_FAILED, "message": message})


def _kept_outcome(store, intent: Dict[str, Any]) -> Dict[str, Any]:
    """This attempt no longer holds the row: report the outcome recorded there, never a new one."""
    current = store.get_intent(intent['id']) or {}
    return {'status': current.get('state') or 'uncertain',
            'message': 'операция больше не принадлежит этой попытке; записанный исход не изменён'}


def _fail_folded(tx, birth) -> None:
    """The edits a refused creation was sent with fail with it: none may mail its notice after a later edit revives it."""
    for write in tx.intents_for_event(birth['event_id']) if birth['kind'] == 'create' else ():
        if write['state'] == INTENT_PENDING and json.loads(write['payload_json']).get('in_creation'):
            tx.settle_intent(write['id'], INTENT_FAILED, {'error': _after_failure(INTENT_FAILED), 'blocked_by': birth['id']})


def _after_failure(state) -> str:
    return f"предыдущая операция по событию не выполнена ({state}): сначала разберись с ней"


MEET_NOT_SHOWN = ('Google сейчас не показывает это событие (404): его там нет либо пропал доступ к календарю. Отмена не подтверждена. '
                  'Повтори, когда календарь снова виден; provider уберёт событие только здесь')


def meet_may_exist(intents, row) -> bool:
    """Whether Google had, or may have, this event created here with a Meet. Then its 404 settles nothing: only a
    cancelled copy or a 410 says that the event is gone."""
    births = [i for i in intents if i['event_id'] == row['id'] and i['kind'] == 'create' and json.loads(i['payload_json']).get('google_meet')]
    return bool(births) and bool(row.get('external_id') or any(i['state'] == 'uncertain' or Store.unknown_delivery(i) for i in births))


def _finish(store, intent: Dict[str, Any], state: str, result: Dict[str, Any], event_state: str = '') -> Optional[Dict[str, Any]]:
    """Settle the pending row this caller holds, in one write transaction. A refusal or supersession says nothing
    about an earlier write of it that may have taken effect: such a row becomes uncertain, its slot disputed."""
    with store.transaction() as tx:
        current = tx.current_leased_intent(intent, allow_uncertain=True)
        if current is None or current['state'] != INTENT_PENDING:
            return _kept_outcome(tx, intent)
        unknown = tx.unknown_delivery(current)
        if unknown:
            state, event_state = 'uncertain', 'conflict'
            result = {**result, **unknown, 'previous_result': json.loads(current['result_json'] or '{}')}
        tx.settle_intent(intent['id'], state, result)
        if state == INTENT_FAILED:
            _fail_folded(tx, intent)
        held_conflict = state == INTENT_FAILED and result.get('blocked_by') and (
            tx.get_event(intent['event_id']) or {}).get('sync_state') == 'conflict'
        if event_state and not held_conflict:
            tx.update_event(intent['event_id'], {'sync_state': event_state})
    if unknown:
        return {'status': 'uncertain', 'message': 'исход прежней записи неизвестен; сравни версии до повтора'}
    return None


def _superseded_exception_write(store, intent: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Deletion withdraws queued exception edits, not create/delete recovery."""
    if intent["kind"] not in ("update", "rsvp"):
        return None
    event = store.get_event(intent["event_id"])
    if event is None or not event.get("master_id"):
        return None
    master = store.get_event(event["master_id"])
    if (event.get("deleted_at") or event.get("sync_state") == "pending_delete" or store.delete_requested(event["id"])
            or master is None or master.get("deleted_at") or master.get("sync_state") == "pending_delete"
            or store.delete_requested(master["id"])):
        return event
    return None


def execute_intent(store, providers, intent: Dict[str, Any], owner: str, *, only_due: bool = False) -> Dict[str, Any]:
    """Lease and run one intent now; returns the per-assignment status dict."""
    if _superseded_exception_write(store, intent) is None:
        pred = _blocked_by(store, intent)
        if pred is not None:
            if pred.get("state") == INTENT_PENDING:
                return {"status": INTENT_PENDING, "message": "ждёт предыдущую операцию по этому событию"}
            return _fail_after_predecessor(store, intent, pred)
    leased = store.lease_intent(intent["id"], owner, LEASE_SECONDS, only_due=only_due)
    if leased is None:
        return _kept_outcome(store, intent)
    return run_leased_intent(store, providers, leased)


def created_content_matches(requested, observed):
    """Compare the serialized creation's meaning, not provider-added metadata.

    A matching lost-create readback acknowledges only that creation. It never
    licenses rewriting a resource another client has since changed.
    """
    if not requested or not observed:
        return False
    for key in ('title', 'description', 'location', 'start_utc', 'end_utc',
                'all_day', 'rrule', 'rdates', 'exdates', 'status', 'availability'):
        if (requested.get(key) or '') != (observed.get(key) or ''):
            return False
    def contains(wanted, actual):
        if isinstance(wanted, dict):
            return isinstance(actual, dict) and all(contains(v, actual.get(k)) for k, v in wanted.items())
        if isinstance(wanted, list):
            return isinstance(actual, list) and len(wanted) == len(actual) and all(contains(a,b) for a,b in zip(wanted,actual))
        return (wanted or '') == (actual or '')
    return all(contains(json.loads(requested.get(k) or '[]'), json.loads(observed.get(k) or '[]'))
               for k in ('attendees_json', 'reminders_json'))


def _matches_unversioned_baseline(payload, remote, adapter):
    """A first version pin cannot overwrite fields changed while we were offline.

    Ordinary Google exception PATCHes are sparse. Compare the fields they will
    replace, not unrelated provider additions; subsequent retries use the pin.
    """
    baseline = payload.get('baseline')
    if not baseline:
        return False
    if payload.get('response'):
        email = str(getattr(adapter, 'email', '')).lower()
        def response(row):
            people = json.loads(row.get('attendees_json') or '[]')
            own = next((p for p in people if p.get('self') or str(p.get('email', '')).lower() == email), {})
            return str(row.get('my_response') or own.get('status') or own.get('responseStatus') or 'needsAction').lower()
        return response(baseline) == response(remote)
    changes = payload.get('changes') or {}
    keys = {{'attendees': 'attendees_json', 'reminders': 'reminders_json'}.get(key, key) for key in changes}
    # The parser emits canonical empty values for absent wire fields. Compare
    # that projection, not raw JSON membership or local-only event metadata.
    keys.intersection_update(remote)
    keys.add('status')
    if any(k in keys for k in ('start_utc', 'end_utc', 'all_day', 'tz')):
        keys.update(('start_utc', 'end_utc', 'all_day'))
        keys.discard('tz')  # equivalent zone spellings do not change the instants
    baselines = [baseline]
    if payload.get('after_intent_id') and payload.get('baseline_after_predecessor'):
        baselines.append(payload['baseline_after_predecessor'])
    for field in keys:
        def value(row):
            if field == 'status' and 'status' not in changes:
                return row.get('status') == 'cancelled'  # Sparse edits preserve tentative/confirmed, never revive a cancellation.
            if field == 'attendees_json':
                return event_field_value(row, field, provider_observation=True)
            if field.endswith('_json'):
                return json.loads(row.get(field) or '[]')
            if field == 'availability':
                return event_field_value(row, field, provider_observation=True)
            return row.get(field) or ''
        if all(value(candidate) != value(remote) for candidate in baselines):
            return False
    return True


def run_leased_intent(store, providers, intent: Dict[str, Any]) -> Dict[str, Any]:
    current = store.current_leased_intent(intent)
    if current is None:
        return _kept_outcome(store, intent)
    intent = current
    if intent['kind'] in ('update', 'delete', 'rsvp') and store.unknown_delivery(intent):
        return (_finish(store, intent, 'uncertain', {'note': 'prior write delivery unknown'}, 'conflict')
                or {'status': 'uncertain', 'message': 'исход прежней записи неизвестен; сравни версии до повтора'})
    if _superseded_exception_write(store, intent) is not None:
        return (_finish(store, intent, INTENT_DONE, {"note": "superseded by deletion"})
                or {"status": INTENT_DONE, "message": "исключение или серия удалены"})
    event = store.get_event(intent["event_id"])
    cal = store.get_calendar(intent["calendar_id"])
    adapter = providers.adapter_for(intent["account_id"]) if providers else None
    if adapter is not None:
        begin = getattr(adapter, 'begin_operation', None)   # one outgoing operation: its unsent marks stay honest
        if callable(begin):
            begin()
    if event is None or cal is None:
        return (_finish(store, intent, INTENT_FAILED, {"error": "event or calendar vanished"})
                or {"status": INTENT_FAILED, "message": "событие или календарь исчезли"})
    pred = _blocked_by(store, intent)
    if pred is not None:
        if pred.get("state") != INTENT_PENDING:
            return _fail_after_predecessor(store, intent, pred)
        if not store.park_intent(intent["id"], 60, "waiting for an earlier write", intent):   # waiting is not an attempt
            return _kept_outcome(store, intent)
        return {"status": INTENT_PENDING, "message": "ждёт предыдущую операцию по этому событию"}
    if adapter is None:
        reason = (getattr(providers, "errors", {}) or {}).get(cal["account_id"]) or "нет секрета или гранта"
        if not store.park_intent(intent["id"], 300, f"аккаунт не подключён: {reason}", intent):   # waiting for a secret/grant is not an attempt
            return _kept_outcome(store, intent)
        return {"status": INTENT_PENDING, "message": f"аккаунт не подключён: {reason}"}
    try:
        payload = json.loads(intent.get("payload_json") or "{}")
    except ValueError:
        payload = {}
    desired = payload.get('desired')
    if desired:
        identity = {k: event.get(k) for k in ('external_id','href','etag','deleted_at')}
        event = {**event, **desired, **identity}
    if payload.get('relocated_from_master') and not payload.get('_provider_external_id'):
        # An old-resource ACK cannot re-address a relocated override backwards.
        event.update(external_id='', href='', etag='')
    if event.get("master_id"):   # every exception write resolves through its master (CalDAV: the master's resource; Google: instance id)
        master = store.get_event(event["master_id"])
        event = {**event, "master_external_id": (master or {}).get("external_id") or "", "master_href": (master or {}).get("href") or "",
                 "master_etag": (master or {}).get("etag") or "",
                 **{'master_' + key: (master or {}).get(key) for key in ('tz', 'all_day', 'time_kind')}}
    modes = store.get_setting("reminder_mode") or {}
    payload["mute_provider_reminders"] = bool(modes.get(str(cal["id"])))
    expected = intent.get('expected_etag') or ''
    payload['_expected_etag'] = expected
    try:
        if cal['provider'] == 'google' and intent['kind'] != 'create' and (event.get('external_id') or event.get('master_id')):
            if payload.get('_provider_external_id'):
                event['external_id'] = payload['_provider_external_id']
            if not expected:
                if not desired and int(intent.get('attempts') or 0) > 1:
                    raise ProviderError('conflict', 'исход прежней безусловной записи неизвестен; нужна сверка')
                observed = adapter.read_current(cal, event, payload)
                remote = observed.get('event') or {}
                if not remote.get('external_id') or not observed.get('etag'):
                    raise ProviderError('conflict', 'Google не подтвердил событие и ETag; запись не отправлена')
                if not _matches_unversioned_baseline(payload, remote, adapter):
                    raise ProviderError('conflict', 'событие изменилось до первой отправки; сравни версии перед выбором')
                pinned = store.pin_provider_version(intent, remote['external_id'], observed['etag'])
                if pinned is None:
                    return _kept_outcome(store, intent)
                intent = pinned
                payload.update(json.loads(intent['payload_json']))
                expected = intent['expected_etag']
                event['external_id'] = payload.get('_provider_external_id') or event.get('external_id')
            payload['_expected_etag'] = expected
        if store.current_leased_intent(intent) is None:
            return _kept_outcome(store, intent)
        if intent["kind"] == "create":
            res = None
            if payload.get('google_meet'):
                payload['_claim'] = lambda: _claim_creation(store, intent, event, payload)
                if payload.get('submitted'):   # an attempt, also one of an earlier intent it continues, may have landed: read its ID first
                    try:
                        res = adapter.read_creation(cal, event, payload)
                    except ProviderError as exc:
                        if exc.kind not in ('not_found', 'gone'):
                            raise
                        # Google also says 404 about a calendar it no longer shows us: this allows sending the same ID again,
                        # but an unanswered attempt stays unknown until Google accepts that ID or the owner compares.
                        if store.current_leased_intent(intent) is None:
                            return _kept_outcome(store, intent)
            res = res or adapter.create(cal, event, payload)
            # The provider may answer after an owner delete. CAS the new identity
            # and the tombstone in one SQLite transaction, never revive the row.
            if res.get("existed"):
                store.record_created_event(event['id'], res)
                if res.get('cancelled') and payload.get('google_meet'):
                    raise ProviderError('conflict', 'событие с Google Meet уже отменено в Google; оно не восстановлено и не создано заново',
                                        reason='cancelled')
                if res.get('cancelled') and (int(intent['attempts']) == 1 or expected):
                    pinned = store.pin_provider_version(intent, res.get('external_id') or '', res.get('etag') or '')
                    if pinned is None:
                        return _kept_outcome(store, intent)
                    intent, expected = pinned, pinned.get('expected_etag') or ''
                    written = adapter.update(cal, {**event, **res}, expected,
                                             {**payload, '_revive_cancelled': True, 'send_updates': False})
                    res = {**{k: v for k, v in res.items() if k != '_native_payload'}, **written}
                elif not res.get('matches'):
                    raise ProviderError('conflict', 'прежнее создание найдено, но содержимое изменилось; нужна сверка')
        elif intent["kind"] == "update":
            if cal['provider'] in CALDAV_PROVIDERS and payload.get('previous_recurrence_id'):
                payload['_pin_caldav_rekey_input'] = lambda text: store.pin_caldav_rekey_input(
                    intent, hashlib.sha256(text.encode('utf-8')).hexdigest())
            res = adapter.update(cal, event, expected, payload)
        elif intent["kind"] == "delete":
            if not event.get("external_id") and not event.get("href"):
                creates = [i for i in store.intents_for_event(event["id"]) if i["kind"] == "create"]
                if creates and any(i["state"] != INTENT_DONE for i in creates):
                    # One definite first-attempt rejection proves no remote create.
                    # A prior transient attempt could have succeeded despite its
                    # lost response: retain the tombstone for manual reconciliation.
                    def definitely_rejected(create):
                        try:
                            kind = json.loads(create.get("result_json") or "{}").get("kind")
                        except ValueError:
                            return False
                        return (create["state"] == INTENT_FAILED and int(create.get("attempts") or 0) == 1
                                and kind in ("auth", "forbidden", "unsupported", "parse", "http"))
                    if all(definitely_rejected(create) for create in creates):
                        store.delete_event(event["id"], hard=True)
                        store.settle_intent(intent["id"], INTENT_DONE, {"note": "original create definitely rejected"})
                        return {"status": INTENT_DONE, "message": "создание было отклонено, локальная запись удалена"}
                    if any(create["state"] == INTENT_PENDING for create in creates):
                        # A create that may still be in flight is settled only by its own outcome.
                        if not store.park_intent(intent["id"], 60, "waiting for the create outcome", intent):
                            return _kept_outcome(store, intent)
                        return {"status": INTENT_PENDING, "message": "ждёт исхода создания у провайдера"}
                    lookup = getattr(adapter, "lookup_created", None)
                    if not callable(lookup):
                        store.settle_intent(intent["id"], INTENT_CONFLICT, {"error": "remote create outcome or identity unknown"})
                        return {"status": INTENT_CONFLICT, "message": "создание у провайдера не подтверждено; удаление требует сверки"}
                    # The create wrote an identity derived from the event's UID: ask about exactly that one
                    # instead of guessing from a lost answer (a transient error here is retried like any write).
                    maybe_there = meet_may_exist(creates, event)
                    found = lookup(cal, event, **({'explicit': True} if maybe_there else {}))
                    if found is None:
                        store.delete_event(event["id"], hard=True)
                        store.settle_intent(intent["id"], INTENT_DONE, {"note": "provider confirmed the create never landed"})
                        return {"status": INTENT_DONE, "message": "у провайдера события нет, локальная запись удалена"}
                    store.record_created_event(event["id"], found)   # the tombstone stays: deletion is still requested
                    event = {**event, **found}
                    pinned = store.pin_provider_version(intent, found.get('external_id') or '', found.get('etag') or '')
                    if pinned is None:
                        return _kept_outcome(store, intent)
                    intent, expected = pinned, pinned.get('expected_etag') or ''
            adapter.delete(cal, event, expected, payload)
            if not store.acknowledge_write(intent, event, {}, expected, delete=True):
                return {'status': 'uncertain', 'message': 'Provider result no longer belongs to this attempt; compare before retrying'}
            return {'status': INTENT_DONE}
        elif intent["kind"] == "rsvp":
            if not event.get("external_id") and not event.get("href") and not event.get("master_external_id") and not event.get("master_href"):
                return _defer(store, intent, "ответ отправится после записи события у провайдера", kind="retry")
            res = adapter.respond(cal, event, payload)
        else:
            store.settle_intent(intent["id"], INTENT_FAILED, {"error": f"unknown intent kind {intent['kind']}"})
            return {"status": INTENT_FAILED, "message": "неизвестная операция"}
    except ProviderError as exc:
        lost = not exc.unsent and getattr(adapter, '_sent', False) is True   # a write of this attempt left and was not refused
        with store.transaction() as receipt:
            current = receipt.current_leased_intent(intent, allow_uncertain=True)
            if current is None:
                return {'status': 'uncertain', 'message': 'Provider result no longer belongs to this attempt; compare before retrying'}
            if current['state'] == 'uncertain' and exc.unsent:
                return _defer(receipt, intent, exc.message, kind=exc.kind)  # do not requeue a withdrawn attempt
            if exc.kind == 'not_found' and intent['kind'] == 'delete' and meet_may_exist(receipt.intents_for_event(event['id']), event):
                exc = ProviderError('conflict', MEET_NOT_SHOWN)
            if exc.kind == "conflict":
                receipt.update_event(event["id"], {"sync_state": "conflict"})
                receipt.settle_intent(intent["id"], INTENT_CONFLICT, {"error": exc.message, **({"reason": exc.reason} if exc.reason else {}),
                                                                      **receipt.unknown_delivery(current)})
                return {"status": INTENT_CONFLICT, "message": exc.message}
            if exc.kind in ("not_found", "gone") and intent["kind"] == "delete":
                receipt.acknowledge_write(intent, event, {'note': 'already gone'}, expected, delete=True)
                return {"status": INTENT_DONE, "message": "уже удалено на сервере"}
            if (getattr(exc, "unsent", False) and exc.kind == "auth"
                    and exc.status != 404
                    and getattr(exc, "reason", "") not in ("connection_changed", "unknown_account", "not_signed_in", "account_disconnected")):
                # The host refused the token before a write of this attempt could take effect (reads and
                # refusals, the first 401 included, change nothing): nothing of this attempt was applied,
                # so nothing failed at the provider. The intent keeps its id, desired snapshot and
                # expected version; the event keeps its row id and sync_state (pending / pending_delete).
                # Waiting is not an attempt; the companion delivers the write after the owner's
                # ordinary sign-in on the card. A disconnected or replaced connection never parks here,
                # so a future connection never inherits the write. An operation whose send may already
                # have gone out never comes here — uncertain stays uncertain, its outcome is never substituted.
                receipt.set_account_status(intent["account_id"], "auth_failed", exc.message)
                if not receipt.park_intent(intent["id"], SIGN_IN_WAIT_SEC, exc.message, intent):
                    return _kept_outcome(receipt, intent)
                return {"status": INTENT_PENDING,
                        "message": exc.message + f"; эта попытка не отправлена, запись сохранена, повтор через {SIGN_IN_WAIT_SEC} с после входа"}
            if exc.kind in ('network', 'server', 'retry', 'uncertain'):
                return _defer(receipt, intent, exc.message, kind=exc.kind, unsent=exc.unsent, lost=lost)
            # A definite refusal of an address change leaves the locally moved
            # slot unconfirmed. Keep the comparison on that operation so neither
            # waiting nor newly requested writes can mistake it for an ordinary failed edit.
            # The same holds for a guest taken out here whom the provider keeps: the next edit would reach them.
            guest_kept = payload.get('drops_guests') and not payload.get('left_out') and exc.kind not in ('not_found', 'gone')
            held = guest_kept or cal['provider'] in CALDAV_PROVIDERS and moves_occurrence_address(payload)
            state = INTENT_CONFLICT if held else INTENT_FAILED
            outcome = _finish(receipt, intent, state,
                              {"error": exc.message, "kind": exc.kind,
                               **({'http_status': exc.status} if held and exc.status is not None else {}),
                               **({"unsent": True} if exc.unsent else {}),
                               **({"reason": exc.reason} if getattr(exc, "reason", "") else {})},
                              'conflict' if held else 'pending_delete' if intent['kind'] == 'delete' else 'failed')
            if exc.kind == "auth":
                receipt.set_account_status(intent["account_id"], "auth_failed", exc.message)
            return outcome or {"status": state, "message": exc.message + (
                f"; убранный гость остаётся в событии у провайдера, следующие правки ждут выбора local/provider: cal_events(id={event['id']})" if guest_kept else '')}
    except Exception as exc:  # adapter bug: disclose, do not loop forever
        result = _defer(store, intent, f"{type(exc).__name__}: {exc}", kind='adapter_error', lost=getattr(adapter, '_sent', False) is True)
        result['message'] = f"внутренняя ошибка адаптера: {type(exc).__name__}"
        return result
    if intent['kind'] in ('create','update','rsvp'):
        if not store.acknowledge_write(intent, event, res, expected, shared_resource=cal['provider'] in CALDAV_PROVIDERS):
            return {'status': 'uncertain', 'message': 'ответ провайдера не привязан к текущей попытке; нужна сверка'}
    return {"status": INTENT_DONE}


def _defer(store, intent: Dict[str, Any], message: str, kind: str = "network", *, unsent: bool = False, lost: bool = False) -> Dict[str, Any]:
    with store.transaction() as receipt:
        current = receipt.current_leased_intent(intent, allow_uncertain=True)
        if current is None:
            return {'status': 'uncertain', 'message': 'Provider result no longer belongs to this attempt; compare before retrying'}
        if current['state'] == 'uncertain':
            receipt.settle_intent(intent['id'], 'uncertain', {'error': message, 'kind': kind,
                'previous_result': json.loads(current.get('result_json') or '{}')})
            return {'status': 'uncertain', 'message': message + '; disconnected attempt was not requeued'}
        unknown = {'delivery': 'unknown', 'delivery_error': message} if lost else {}
        unknown.update(receipt.unknown_delivery(current))   # an earlier unknown write keeps its own reason
        attempts = int(intent.get("attempts") or 1)
        final = kind == 'adapter_error' or kind == 'retry' and not unsent and attempts >= MAX_ATTEMPTS
        if kind == 'uncertain' or unknown and (intent['kind'] != 'create' or final):
            # A write that may have taken effect is not resent blindly, failed or forgotten: it waits for comparison.
            # Only a creation's stable identity lets a retry read the first write back.
            receipt.settle_intent(intent['id'], 'uncertain', {'error': message, 'kind': kind, **unknown,
                                                             'previous_result': json.loads(current.get('result_json') or '{}')})
            receipt.update_event(intent['event_id'], {'sync_state': 'conflict'})
            return {'status': 'uncertain', 'message': message + '; compare before retrying'}
        if final:
            receipt.settle_intent(intent["id"], INTENT_FAILED, {"error": message, "kind": kind, "attempts": attempts})
            _fail_folded(receipt, intent)
            receipt.update_event(intent["event_id"], {"sync_state": "pending_delete" if intent["kind"] == "delete" else "failed"})
            return {"status": INTENT_FAILED, "message": message if kind == 'adapter_error' else f"{message} (попытки исчерпаны)"}
        delay = RETRY_BACKOFF_SEC[min(max(attempts, 1), len(RETRY_BACKOFF_SEC)) - 1]
        receipt.settle_intent(intent['id'], INTENT_PENDING, {'error': message, 'kind': kind, **({'unsent': True} if unsent else {}),
                                                             **(unknown or {'delivery': 'none'})}, retry_in_sec=delay)
        phase = '; эта попытка не отправлена' if unsent else '; ответ на создание не получен, повтор по его постоянному адресу' if lost else ''
        return {'status': INTENT_PENDING, 'message': f'{message}{phase}; повтор через {delay} с'}


def retry_due_intents(store, providers, owner: str = "companion", limit: int = 20) -> List[Dict[str, Any]]:
    out = []
    for intent in store.lease_due_intents(owner, limit=limit, seconds=LEASE_SECONDS):
        out.append({"intent": intent["id"], **run_leased_intent(store, providers, intent)})
    return out


def _stage_reassign_event(store, row: Dict[str, Any], calendar_ids: List[str], scope: Optional[str] = None, *, address='',
                          expected_series_id=None) -> Dict[str, Any]:
    """Change the set of calendars an event lives in (12 A: only on explicit command).

    Copies are added/removed per the target calendars' ``publish_mode``; the primary row stays where it is —
    moving the primary itself is a delete + create the owner asks for explicitly. A received Google date
    addressed by its own ID with scope=this keeps meaning that one meeting after it joined its series: it becomes
    its own kept record again and only it is assigned (scope=all assigns the series).
    """
    from providers import materialized_event_status
    if expected_series_id is not None:
        current = store.get_event(_series_id(address)[0] if address else row['id'])
        if current is not None and not current.get('deleted_at'):
            require_series_binding(store, current, scope, expected_series_id)
    try:
        row = reassign_target(store, address, scope) if address else store.get_event(row['id'])
    except ValueError as exc:
        return {'added': [], 'removed': [], 'failed': str(exc)}
    if row is None or row.get('deleted_at') or received_cancelled(store, row, scope=scope or SCOPE_THIS):
        return {'added': [], 'removed': [], 'failed': 'дата больше не доступна для назначения'}
    series = kept_google_series(store, row) if scope == SCOPE_THIS else None
    calendar_ids, same_calendar = _one_route_each(store, calendar_ids, [row, *store.group_masters((series or row).get('link_group_id') or '')])
    if same_calendar:
        return {'added': [], 'removed': [], 'kept_primary': row['calendar_id'], 'failed': same_calendar}
    if series is not None:
        if not row.get('external_id'):
            return {'added': [], 'removed': [], 'kept_primary': row['calendar_id'],
                    'failed': 'Google ещё не подтвердил адрес этой даты; дождись синхронизации и повтори назначение даты (scope=this)'}
        # The date already appears where its series has copies; only another calendar gives it a copy of its own.
        # Which copy is the series' source does not widen this to the series.
        carried = {member["calendar_id"] for member in store.group_masters(series.get("link_group_id") or "")}
        dropped = sorted(cid for cid in carried if cid != row["calendar_id"] and cid not in calendar_ids)
        if dropped:
            names = ", ".join((store.get_calendar(cid) or {}).get("name") or cid for cid in dropped)
            return {"added": [], "removed": [], "kept_primary": row["calendar_id"],
                    "failed": f"календарь {names} эта дата получает вместе со всей серией; снять его можно только для серии (scope=all)"}
        extra = [cid for cid in calendar_ids if cid and cid != row["calendar_id"] and cid not in carried]
        if not extra:
            return {"added": [], "removed": [], "kept_primary": row["calendar_id"]}
        detached = detach_kept_date(store, row)
        if detached is None:
            return {"added": [], "removed": [], "kept_primary": row["calendar_id"],
                    "failed": "удаление этой даты ещё не подтверждено; её календари не меняются"}
        row, calendar_ids = detached, [detached["calendar_id"]] + extra
    if row.get("master_id"):
        row = store.get_event(row["master_id"]) or row   # an occurrence id means its whole series
    clicked_cal = store.get_calendar(row["calendar_id"])
    op_id = new_id("op")
    group = row.get("link_group_id") or ""
    members = store.group_masters(group) if group else [row]
    source = links.source(store, row)
    if source is None or source.get('deleted_at'):
        return {'added': [], 'removed': [], 'failed': 'Не выбран единственный действующий источник связи. Выбери источник на карточке события или в чате.'}
    row = source
    # Content follows the source selected by the owner. Slot ownership follows the native date.
    kept = next((m for m in members if held_series(m)), None)
    if kept and (_withdrawn(kept) or store.delete_requested(kept['id'])):
        return {'added': [], 'removed': [], 'failed': 'дата больше не доступна для назначения'}
    own_cal = store.get_calendar(row["calendar_id"])
    for cal_ in (clicked_cal, own_cal):
        if cal_ is not None and cal_["provider"] != PROVIDER_LOCAL and not cal_.get("writable", True):
            return {"added": [], "removed": [], "kept_primary": row["calendar_id"], "failed": "календарь события только для чтения — его копии не назначаются"}
    current = {m["calendar_id"]: m for m in members}
    added, removed = [], []
    wanted = [c for c in calendar_ids if c]
    # A copy awaiting provider deletion cannot be silently counted as kept.
    # Re-adding it needs a fresh command after the old outcome is known.
    for cid in wanted:
        if cid in current and store.delete_requested(current[cid]["id"]):
            return {"added": [{"calendar_id": cid, "status": INTENT_CONFLICT,
                                "message": "удаление копии ещё не подтверждено; дождись сверки перед повторным назначением"}],
                    "removed": [], "kept_primary": row["calendar_id"], "failed": "pending_delete"}

    if row["calendar_id"] not in wanted:
        wanted.insert(0, row["calendar_id"])
    if not group and len(wanted) > 1:
        group = new_id("lg")
        store.update_event(row["id"], {"link_group_id": group, "is_primary": 1})
        row = store.get_event(row["id"]) or row
    for cid in wanted:
        if cid in current:
            continue
        cal = store.get_calendar(cid)
        if cal is None or cal.get("deleted_at"):
            added.append({"calendar_id": cid, "status": INTENT_FAILED, "message": "календарь не найден"})
            continue
        if cal["provider"] != PROVIDER_LOCAL and not cal.get("writable", True):
            added.append({"calendar_id": cid, "calendar_name": cal["name"], "status": INTENT_FAILED, "message": "календарь только для чтения"})
            continue
        mode = cal.get("publish_mode") or PUBLISH_BUSY
        copy = {k: row.get(k) for k in ("uid", "visibility", "availability", "status", "start_utc", "end_utc", "tz", "all_day", "rrule", "exdates", "rdates")}
        if kept:
            copy["uid"] = kept_copy_uid(kept)   # the address comes from the date, not the content source
        copy['status'] = materialized_event_status(row, store)
        copy['time_kind'] = links.projection_time_kind(row, cal)
        copy.update({"calendar_id": cid, "is_primary": 0, "link_group_id": group,
                     "title": BUSY_COPY_TITLE if mode == PUBLISH_BUSY else row.get("title") or "",
                     "description": "" if mode == PUBLISH_BUSY else row.get("description") or "",
                     "location": "" if mode == PUBLISH_BUSY else row.get("location") or "",
                     "attendees_json": "[]", "reminders_json": "[]", "origin": "projection",
                     "sync_state": "synced" if cal["provider"] == PROVIDER_LOCAL else "pending"})
        saved = store.insert_event(copy)
        # a series copy carries the primary's exceptions (moved/cancelled dates), times only for busy copies
        exception_rows = []
        for exc in copied_overrides(store, row, cid):
            exc_copy = {k: exc.get(k) for k in ("visibility", "availability", "start_utc", "end_utc", "tz", "all_day", "recurrence_id", "status")}
            exc_copy['time_kind'] = links.projection_time_kind(exc, cal)
            exc_copy.update({"status": materialized_event_status(exc, store), "calendar_id": cid, "uid": saved["uid"], "master_id": saved["id"], "is_primary": 0, "link_group_id": group,
                             "title": copy["title"] if mode == PUBLISH_BUSY else exc.get("title") or copy["title"],
                             "description": "" if mode == PUBLISH_BUSY else exc.get("description") or "",
                             "location": "" if mode == PUBLISH_BUSY else exc.get("location") or "",
                             "attendees_json": "[]", "reminders_json": "[]", "origin": "projection", "rrule": "",
                             "sync_state": "synced" if cal["provider"] == PROVIDER_LOCAL else "pending"})
            exception_rows.append(store.insert_event(exc_copy))
        if cal["provider"] == PROVIDER_LOCAL:
            added.append({"calendar_id": cid, "calendar_name": cal["name"], "event_id": saved["id"], "status": INTENT_DONE})
            continue
        intent = store.add_intent("create", cal["account_id"], cid, saved["id"], {"send_updates": False}, op_id=op_id)
        outcome = {"status": INTENT_PENDING, "_intent_ids": [intent["id"]]}
        for exc_row in exception_rows:
            # A copied override is an edit of the newly created master's ordinary
            # instance, not an empty PATCH. Preserve its pre-edit comparison and
            # explicit birth dependency through offline replay and resolution.
            baseline = _baseline_before({saved['id']: saved}, exc_row)
            changes = {key: exc_row[key] for key in ('title', 'description', 'location', 'availability',
                       'start_utc', 'end_utc', 'tz', 'time_kind', 'all_day', 'status')
                       if exc_row.get(key) != baseline.get(key)}
            store.add_intent("update", cal["account_id"], cid, exc_row["id"],
                             {"scope": SCOPE_THIS, "changes": changes, "baseline": baseline,
                              "after_intent_id": intent['id'], "send_updates": False},
                             scope=SCOPE_THIS, op_id=op_id)
        added.append({"calendar_id": cid, "calendar_name": cal["name"], "event_id": saved["id"], **outcome})
    dropping = {cid for cid, m in current.items() if cid not in wanted and m['id'] != row['id']}
    restoration = _restore_series_slot(store, kept, dropping, content=row) if kept and dropping else {}
    for cid, m in current.items():
        if cid in wanted or m["id"] == row["id"]:
            continue
        prerequisite = restoration.get(cid, [])
        if any(a.get('status') == INTENT_FAILED for a in prerequisite):
            removed.append({'calendar_id': cid, 'event_id': m['id'], 'assignments': prerequisite})
            continue
        res = _stage_delete_event(store, m["id"], scope=SCOPE_ALL, cascade=False, unassigned=True)   # this copy only, never the group
        dependency = next((iid for a in prerequisite for iid in a.get('_intent_ids', [])), None)
        _after(store, res.get('assignments', []), dependency)
        removed.append({"calendar_id": cid, "calendar_name": m.get("calendar_name"), "event_id": m["id"],
                        "assignments": res.get("assignments") or [{"calendar_id": cid, "event_id": m["id"], "status": INTENT_DONE}]})
    assignments = []
    if kept is not None:
        created = {a["calendar_id"]: (a.get("_intent_ids") or [""])[0] for a in added if a.get("status") != INTENT_FAILED}
        assignments = _withdraw_series_slot(store, kept, set(created), created)
        assignments.extend(a for parts in restoration.values() for a in parts)
    return {"added": added, "removed": removed, "kept_primary": row["calendar_id"], "assignments": assignments}
