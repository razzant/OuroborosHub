"""Read a selected Calendar record as work windows; only the host owns schedules."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from hashlib import blake2b
import json
import re
import sqlite3
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import ops
from model import (CALDAV_PROVIDERS, DAV_REPLACED, PROVIDER_GOOGLE, PROVIDER_LOCAL, TOOL_RESULT_LIMIT, caldav_partstat,
                   calendar_time, effective_response, event_field_value, event_time_kind, get_tz, has_recurrence, held_series, instance_slot, iso_utc,
                   json_dumps, now_utc, native_instance, recurrence_time_delta, shift_recurrence_time, shifted_rrule)
from store import Store

FRESH_FOR = timedelta(minutes=10)
LOOKAHEAD = timedelta(days=7)
LOOKBACK = timedelta(days=1)
MAX_WINDOWS = 128
MAX_SERIES = 8
MAX_CHECKS = 8
WATCH_ARGUMENT_BYTES = 8192
MAX_LEAD_DAYS = 31
CIVIL_PAD = timedelta(days=2)  # Any two legal UTC offsets differ by less than 48 hours.
HEX = re.compile(r'[a-f0-9]{32}')
CLOCK_FIELDS = {'series_id', 'start_utc', 'tz', 'time_kind', 'all_day', 'rrule', 'rdates'}


class Unavailable(ValueError):
    """A selected identity or its timing cannot be fully established."""


class RebindRequired(Unavailable):
    """The cached, selected identity is positively superseded."""


class AccessLost(Unavailable):
    """The selected calendar or its authorization is known to be unavailable."""


class Probe(NamedTuple):
    calendar: dict
    account: dict
    event: dict
    master: dict | None
    slot: str
    owner_zone: str
    start: str
    opens: str
    response: str


def _timing(minutes_before, days_before, at, zone):
    if days_before is None and at is None and zone is None:
        if type(minutes_before) is int and 1 <= minutes_before <= MAX_LEAD_DAYS * 1440:
            return {'minutes_before': minutes_before}
    elif (minutes_before is None and type(days_before) is int and 0 <= days_before <= MAX_LEAD_DAYS
          and isinstance(at, str) and re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', at)
          and isinstance(zone, str) and 0 < len(zone) <= 64):
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise Unavailable('Choose a valid IANA time zone') from None
        return {'days_before': days_before, 'at': at, 'timezone': zone}
    raise Unavailable('Choose minutes_before=1–44640 or days_before=0–31 with at=HH:MM and an IANA timezone')


def _opens(start, timing, civil_date=None):
    if 'minutes_before' in timing:
        return start.astimezone(timezone.utc) - timedelta(minutes=timing['minutes_before'])
    zone = ZoneInfo(timing['timezone'])
    day = (civil_date or start.astimezone(zone).date()) - timedelta(days=timing['days_before'])
    # fold=0 selects the first repeated hour and the pre-transition offset in a gap.
    return datetime.combine(day, time.fromisoformat(timing['at']), tzinfo=zone).astimezone(timezone.utc)


def _clock(row):
    return {'series_id': row['id'], 'start_utc': row['start_utc'], 'tz': row['tz'],
            'time_kind': event_time_kind(row), 'all_day': bool(row['all_day']),
            'rrule': row['rrule'], 'rdates': row['rdates']}


def _anchors(values):
    clocks = {}
    if not isinstance(values, list) or len(values) > MAX_SERIES:
        raise Unavailable('Use the anchors returned by Calendar preview')
    for clock in values:
        if (not isinstance(clock, dict) or clock.keys() != CLOCK_FIELDS
                or any(not isinstance(v, str) for k, v in clock.items() if k != 'all_day')
                or clock['series_id'] in clocks or type(clock['all_day']) is not bool
                or not ops._parse_occurrence_key(clock['start_utc']) or len(clock['tz']) > 64
                or clock['time_kind'] not in ('absolute', 'date', 'floating')
                or len(clock['rrule']) + len(clock['rdates']) > 4096):
            raise Unavailable('Use the anchors returned by Calendar preview')
        clocks[clock['series_id']] = clock
    return clocks


def _selection(view, event_id, series_ids, anchors, preview):
    whole = not event_id
    if isinstance(event_id, str) and event_id and series_ids is None:
        ids = [event_id]
    elif whole and isinstance(series_ids, list) and 0 < len(series_ids) <= MAX_SERIES:
        ids = series_ids
    else:
        raise Unavailable('Select one event_id or up to eight explicit series_ids, not both')
    if any(not isinstance(i, str) or not i or len(i) > 200 for i in ids) or len(ids) != len(set(ids)):
        raise Unavailable('Use distinct exact Calendar ids, not titles')
    clocks = _anchors(anchors if anchors is not None else [])
    selected, used, addresses = [], [], []
    for address in sorted(ids):
        root, slot = ops._series_id(address)
        row = view.get_event(root)
        if row is None and not view.confirmed_delete(root):
            raise Unavailable('Selected Calendar record was not found')
        if slot and (whole or not ops._parse_occurrence_key(slot)) or '@' in address and not slot:
            raise Unavailable('Use the exact occurrence id, or a master id with series_ids')
        if row and row['master_id'] and not row['kept_master']:
            if not preview or whole or slot or not _live(row):
                raise Unavailable('Preview the exact date to bind its original series slot')
            root, slot = row['master_id'], row['recurrence_id']
            row = view.get_event(root)
            if not row or not slot:
                raise Unavailable('The event has no verifiable recurrence master')
        recurring = whole or bool(slot)
        clock = clocks.pop(root, None)
        if recurring:
            if clock is None:
                if not preview or anchors is not None:
                    raise Unavailable('Preview the selection and pass the returned arguments, including anchors')
                if row is None or not has_recurrence(row) or row['master_id']:
                    raise Unavailable('Select the exact recurring series, or one occurrence id')
                if slot:
                    try:
                        ops.resolve_occurrence(view, row, slot)
                    except ValueError:
                        raise Unavailable('Calendar could not resolve the selected occurrence id') from None
                clock = _clock(row)
            used.append(clock)
        elif clock or (preview and row and has_recurrence(row)):
            raise Unavailable('For a series use series_ids, or an id for exactly one occurrence')
        addresses.append(f'{root}@{slot}' if slot else root)
        selected.append((row, slot, clock))
    if clocks:
        raise Unavailable('Anchors must match only the selected series')
    if used:
        _anchors(used)  # Preview never returns anchors that a later probe cannot accept.
    arguments = {'series_ids': addresses} if whole else {'event_id': addresses[0]}
    if used:
        arguments['anchors'] = used
    return selected, arguments


def _live(row):
    return not row['deleted_at'] and row['status'] != 'cancelled'


def _response(row, login, master=None, *, addresses=(), verify=False):
    # A CalDAV server's own attendee status takes precedence over saved RSVP.
    if login:
        status = caldav_partstat(row, login, addresses, check_unknown=verify)
        if status is None:
            raise Unavailable('Calendar could not identify the declined attendee; check the CalDAV connection for this invitation')
        if status:
            return status
        if master and not row.get('my_response'):
            return _response(master, login, addresses=addresses, verify=verify)
    return effective_response(row, master).casefold()


def _move(clock, master):
    """Reverse a compatible recurrence translation, never a split or a changed slot set."""
    if not has_recurrence(master) or clock['tz'] != master['tz'] or clock['time_kind'] != event_time_kind(master):
        raise RebindRequired('Recurrence changed; preview and bind the intended event again')
    original, start = (ops._parse_occurrence_key(row['start_utc']) for row in (clock, master))
    if original is None or start is None:
        raise Unavailable('Calendar could not verify the recurrence anchor')
    delta = recurrence_time_delta(original, start, master)
    try:
        expected = shifted_rrule(clock, start) if delta and clock['rrule'] else clock['rrule']
        original_extra = ops._split_dates(clock['rdates'])
        extra = {iso_utc(shift_recurrence_time(master, d, delta) if delta else d) for d in original_extra}
        if (len(original_extra) == len([d for d in clock['rdates'].split(',') if d])
                and event_field_value({**master, 'rrule': expected}, 'rrule') == event_field_value(master, 'rrule')
                and extra == {iso_utc(d) for d in ops._split_dates(master['rdates'])}):
            return delta
    except ValueError:
        pass
    raise RebindRequired('Series split or its recurrence changed; preview and bind the intended selection again')


def _generated_slot(row, slot, zone):
    """Presence in the current generator, independent of cancellations and overrides."""
    instant = ops.series_slot_time(row, slot, zone)
    if instant is None:
        return False
    around = timedelta(seconds=1)
    return any(item['occurrence_start_utc'] == slot for item in ops.expand(
        [{**row, 'exdates': ''}], instant - around, instant + around, lambda _: [], owner_tz=zone, strict=True))


def _original_slots(row, clock, occurrences, delta):
    """Prove a shifted slot from the frozen generator rather than reversing a civil-time gap or fold."""
    wanted = {occ['occurrence_start_utc'] for occ in occurrences}
    spans = []
    for slot in sorted(wanted):
        near = ops._parse_occurrence_key(slot) - delta
        lo, hi = near - CIVIL_PAD, near + CIVIL_PAD
        if spans and lo <= spans[-1][1]:
            spans[-1] = (spans[-1][0], hi)
        else:
            spans.append((lo, hi))  # A far-moved override need not expand the years between slots.
    frozen = {**row, **clock, 'exdates': '', 'end_utc': iso_utc(ops._parse_occurrence_key(clock['start_utc']) + timedelta(seconds=1))}
    candidates = {}
    for lo, hi in spans:
        for occ in ops.expand([frozen], lo, hi, lambda _: [], strict=True):
            original = occ['occurrence_start_utc']
            current = iso_utc(ops.shift_series_slot(frozen, row, ops._parse_occurrence_key(original), delta))
            if current in wanted and candidates.setdefault(current, original) != original:
                raise Unavailable('The moved occurrence has more than one original slot')
    if candidates.keys() != wanted:
        raise Unavailable('The moved occurrence has no verified original slot')
    return candidates


def _occurrences(row, slot, clock, overrides, left, right, zone, login, external, delta):
    if clock is None:
        yield '', calendar_time(row, row['start_utc'], zone), row['id'], '', row['all_day'], _response(row, login)
        return
    if re.search(r'(?:^|;)FREQ=(?:MINUTELY|SECONDLY)(?:;|$)', row['rrule'], re.I):
        raise Unavailable('Minutely or secondly series cannot supply bounded work windows')
    by_slot = {exc['recurrence_id']: exc for exc in overrides}
    if slot:
        current = _translated_slot(clock, row, slot, delta)
        if current in ops.excluded_slots(row):
            return
        override = by_slot.get(current)
        if override and not _live(override):
            return
        instant = calendar_time(override, override['start_utc'], zone) if override else ops.series_slot_time(row, current, zone)
        if instant is None:
            raise Unavailable('Calendar could not verify the occurrence time')
        instant = instant.astimezone(timezone.utc)
        left, right = instant - timedelta(seconds=1), instant + timedelta(seconds=1)
    occurrences = ops.expand([row], left, right, lambda _: overrides, owner_tz=zone, strict=True)
    if slot:
        occurrences = [occ for occ in occurrences if occ['occurrence_start_utc'] == current]
        if not occurrences:
            raise Unavailable('Calendar could not establish the selected original slot')
    originals = _original_slots(row, clock, occurrences, delta) if delta and not slot else {}
    for occurrence in occurrences:
        original = current_slot = occurrence['occurrence_start_utc']
        if delta:
            original = slot or originals[current_slot]
            if external and ((current_slot in by_slot and not _generated_slot(row, current_slot, zone)) or
                             (current_slot not in by_slot and original in by_slot and not _generated_slot(row, original, zone))):
                raise Unavailable('An exception is still outside the moved series clock; verify the selected occurrence')
        override = by_slot.get(current_slot)
        yield (original, ops._parse_occurrence_key(occurrence['start_utc']), occurrence['id'], current_slot,
               occurrence['all_day'], _response(override or row, login, row if override else None))


def _translated_slot(clock, row, slot, delta):
    return iso_utc(ops.shift_series_slot(clock, row, ops._parse_occurrence_key(slot), delta)) if delta else slot


def _nearby_overrides(view, row, slot, current, left, right, delta):
    if slot:
        return view.exceptions_for(row['id'], slots=(slot, current))
    def bounds(shift, padding):
        return iso_utc(left - shift - padding), iso_utc(right - shift + padding)
    return view.exceptions_for(row['id'], window=bounds(timedelta(), CIVIL_PAD),
                               prior_window=bounds(delta, 2 * CIVIL_PAD) if delta else None)


def _check_provider_writes(view, cal, members):
    if view.unsettled_work_events(members):
        raise Unavailable('Selected Calendar event has an unsettled provider write')
    with view._conn() as conn:
        if conn.execute("SELECT 1 FROM intents WHERE calendar_id=? AND kind='calendar' AND state='uncertain'"
                        " AND json_extract(payload_json,'$.request.action')='delete' LIMIT 1", (cal['id'],)).fetchone():
            raise Unavailable('Deletion of the selected calendar is unconfirmed')


def _bound_delta(view, cal, row, clock):
    try:
        if clock:
            return _move(clock, row)
        if has_recurrence(row):
            raise RebindRequired('The selected event now repeats; preview and bind the intended series or date')
        return timedelta()
    except RebindRequired:
        # A changed cached generator may still be an optimistic provider write.
        if cal['provider'] != PROVIDER_LOCAL:
            _check_provider_writes(view, cal, [row])
        raise


def _retired_instances(view, series_id, slots):
    """Google instance IDs of this series' copies at these slots that the sync retired."""
    with view._conn() as conn:
        rows = conn.execute("SELECT DISTINCT external_id FROM events WHERE master_id=? AND deleted_at IS NOT NULL"
                            " AND external_id!='' AND recurrence_id IN (" + ','.join('?' for _ in slots) + ")",
                            (series_id, *slots)).fetchall()
    return [row[0] for row in rows]


def _shown_elsewhere(view, calendar_id, external_ids, away):
    """How another stored copy of these Google instances shows the date, now that Google's split moved it away from
    ``away`` (google_split retired that copy): 'unsettled' while the owner's work on such a copy is not confirmed (a
    pending cancellation included, and a deletion or truncation of its series, which hides the copy before Google
    confirms it), 'live', 'cancelled', or '' without such evidence. Retirement alone does not prove cancellation."""
    rows, closing, deleted = [], [], False
    with view._conn() as conn:
        for external_id in filter(None, external_ids):
            rows.extend(dict(row) for row in conn.execute(
                "SELECT e.* FROM events e LEFT JOIN events m ON m.id=e.master_id WHERE e.calendar_id=? AND e.external_id=?"
                " AND e.recurrence_id!='' AND e.deleted_at IS NULL AND e.id!=? AND e.master_id!=? AND e.kept_master!=?"
                " AND (e.master_id='' OR (m.id IS NOT NULL AND m.deleted_at IS NULL))",
                (calendar_id, external_id, away, away, away)))
            # A following-delete stages an update on the master, not a delete. _truncate_series uses the same
            # canonical slot comparison. A change after this slot cannot be what hid this exception.
            masters = conn.execute(
                "SELECT DISTINCT m.*, EXISTS (SELECT 1 FROM intents i WHERE i.event_id=m.id AND i.scope='following'"
                " AND i.state NOT IN ('done','resolved') AND json_extract(i.payload_json,'$.truncate_before')<=e.recurrence_id) AS cut"
                " FROM events e JOIN events m ON m.id=e.master_id WHERE e.calendar_id=? AND e.external_id=?"
                " AND e.recurrence_id!='' AND e.deleted_at IS NOT NULL AND e.id!=? AND m.id!=? AND m.deleted_at IS NULL",
                (calendar_id, external_id, away, away)).fetchall()
            closing.extend(dict(m) for m in masters if m['cut'] or Store._series_closed(conn, m['id']))
            # A whole-series delete hides its dates before the send and removes the master on ACK.
            # Its last intent must show this very instance among the dates it took away.
            if not deleted:
                deleted = conn.execute("""
                    SELECT 1 FROM events e JOIN intents i ON i.rowid=(
                        SELECT max(rowid) FROM intents WHERE event_id=e.master_id AND state!='resolved')
                    JOIN json_each(i.payload_json, '$.restore_rows') AS prior ON json_extract(prior.value, '$.id')=e.id
                        AND json_extract(prior.value, '$.external_id')=e.external_id
                        AND json_extract(prior.value, '$.recurrence_id')=e.recurrence_id
                    WHERE e.calendar_id=? AND e.external_id=? AND e.recurrence_id!='' AND e.deleted_at IS NOT NULL
                      AND e.id!=? AND e.master_id!=? AND e.kept_master!=? AND i.calendar_id=e.calendar_id
                      AND i.kind='delete' AND i.scope='all' AND i.state='done'
                      AND NOT EXISTS (SELECT 1 FROM events m WHERE m.id=e.master_id)
                    LIMIT 1
                """, (calendar_id, external_id, away, away, away)).fetchone() is not None
    if view.unsettled_work_events([*rows, *closing]):
        return 'unsettled'
    statuses = {row['status'] for row in rows}
    return 'live' if statuses - {'cancelled'} else 'cancelled' if statuses or deleted else ''


def _rebind_if_shown(shown, text):
    """The selected date stands elsewhere now: bind it there (``text``), or wait while the owner's work there settles."""
    if shown == 'unsettled':
        raise Unavailable('This date is being settled under another record; try again after the next sync')
    if shown == 'live':
        raise RebindRequired(text)


def _ambiguous(view, row, zone, selected=()):
    """Google names another stored series for this date than the one it stands in, and that series holds a copy of
    the same instance: until the sync settles which copy is the meeting, this one cannot be confirmed as the date. The
    same holds when that series is ``selected`` too and still generates the date itself, with no stored row in its slot:
    the selection would hold the meeting under both series. Google's IDs and slots decide, never time or title."""
    eid, home = row.get('external_id') or '', row.get('master_id') or row.get('kept_master') or ''
    parent = native_instance(row)[0] if eid and row.get('recurrence_id') else ''
    if not parent:
        return False
    with view._conn() as conn:
        named = conn.execute("SELECT * FROM events WHERE calendar_id=? AND external_id=? AND master_id='' AND recurrence_id=''"
                             " AND deleted_at IS NULL", (row['calendar_id'], parent)).fetchone()
        if named is None or named['id'] == home:
            return False
        named = dict(named)
        copies = [dict(copy) for copy in conn.execute(
            "SELECT * FROM events WHERE calendar_id=? AND external_id=? AND recurrence_id!='' AND deleted_at IS NULL"
            " AND id!=?", (row['calendar_id'], eid, row['id']))]
        if any(named['id'] in (copy['master_id'], copy['kept_master']) for copy in copies):
            # Even when the former and native addresses are cancelled, a third copy can still hold the meeting.
            if row['status'] != 'cancelled' or any(copy['status'] != 'cancelled' for copy in copies):
                return True
            homes = view.live_series(copy['master_id'] or copy['kept_master'] for copy in copies)
            return view.unsettled_work_events([named, *copies, *homes])
        if named['id'] not in selected or not has_recurrence(named):
            return False
        slot = instance_slot(row, named)
        if not slot or slot in ops.excluded_slots(named) or conn.execute(
                "SELECT 1 FROM events WHERE calendar_id=? AND recurrence_id=? AND deleted_at IS NULL"
                " AND (master_id=? OR (master_id='' AND kept_master=?)) LIMIT 1",
                (row['calendar_id'], slot, named['id'], named['id'])).fetchone() is not None:
            return False
    return _generated_slot(named, slot, zone)


def _google_waiting(view, cal, row, slot, current, left, right, delta):
    if cal['provider'] != PROVIDER_GOOGLE:
        return {}
    if slot:
        a, b = sorted(map(ops._parse_occurrence_key, (slot, current)))
        slot_window = iso_utc(a - CIVIL_PAD), iso_utc(b + CIVIL_PAD)
        effective = None
    else:
        effective = iso_utc(left - CIVIL_PAD), iso_utc(right + CIVIL_PAD)
        slot_window = (iso_utc(min(left, left-delta) - 2 * CIVIL_PAD),
                       iso_utc(max(right, right-delta) + 2 * CIVIL_PAD))
    return ops.waiting_instances(view, cal['id'], selected_series=[row], reject_ambiguous_for={row['id']},
                                 slot_window=slot_window, effective_window=effective)


def _project(view, selected, timing, now, *, key='', preview=False):
    lead = (timedelta(minutes=timing['minutes_before']) if 'minutes_before' in timing
            else timedelta(days=timing['days_before'] + 2))
    left = now - (LOOKBACK if key else timedelta())
    right = now + LOOKAHEAD + lead + timedelta(seconds=1)  # expansion has an exclusive end; due_at includes the horizon edge
    zone_id = view.get_setting('timezone') or ''
    zone = get_tz(zone_id)
    windows, has_future = {}, False
    checks, valid_until = {}, now + FRESH_FOR
    external_starts = []
    series = {row['id'] for row, _, _ in selected if row is not None}   # what the selection holds (_ambiguous)
    for row, slot, clock in selected:
        if row is None:
            continue  # a settled delete tells us why this exact ID is absent
        cid, eid = row['calendar_id'], row['id']
        cal = view.get_calendar(cid)
        if not cal or cal['deleted_at']:
            raise AccessLost('Selected calendar is disconnected or removed')
        if not _live(row):
            if row['sync_state'] == DAV_REPLACED:
                raise RebindRequired('The selected CalDAV resource was replaced; preview and bind the intended event again')
            if slot and cal['provider'] == PROVIDER_GOOGLE:
                delta = _bound_delta(view, cal, row, clock)
                current = _translated_slot(clock, row, slot, delta)
                if any(ops.kept_slot(date, row) in (slot, current) for date in view.dates_left_by_series(row)):
                    raise RebindRequired('This date survives outside its series; preview and bind its own event')
                # The series left with its copy of the date, while another series still holds that meeting.
                _rebind_if_shown(_shown_elsewhere(view, cid, _retired_instances(view, row['id'], (slot, current)), row['id']),
                                 'This date now stands under another series; preview and bind it again')
            elif (not slot and row['deleted_at'] and cal['provider'] == PROVIDER_GOOGLE and row['recurrence_id']
                  and not any(i['kind'] == 'delete' for i in view.intents_for_event(row['id']))):
                _rebind_if_shown(_shown_elsewhere(view, cid, [row['external_id']], row['id']),
                                 'This date now stands under another record; preview and bind it again')
            continue
        external = cal['provider'] != PROVIDER_LOCAL
        exact = not clock or bool(slot)
        delta = _bound_delta(view, cal, row, clock)
        current = _translated_slot(clock, row, slot, delta) if slot else ''
        overrides, master = [], None
        if clock:
            waiting = _google_waiting(view, cal, row, slot, current, left, right, delta)
            exceptions = _nearby_overrides(view, row, slot, current, left, right, delta)
            overrides = ops.copied_overrides(view, row, reject_ambiguous=True, waiting=waiting, exceptions=exceptions)
        elif row['master_id'] or row['kept_master']:
            master = ops.kept_series_of(view, row)
            if master and not _live(master):
                master = None
            if row['master_id'] and master is None:
                raise Unavailable('The attached date has no verifiable recurrence master')
        login = ''
        if external:
            account = view.get_account(cal['account_id'])
            if not account or cal['access_role'] in ('none', 'freeBusyReader'):
                raise AccessLost('The selected Calendar connection cannot read event details')
            login = account['login'].casefold() if cal['provider'] in CALDAV_PROVIDERS else ''
            members = [row, *([master] if master and row['master_id'] else [])]
            for exc in overrides:
                if slot:
                    relevant = exc['recurrence_id'] in (slot, current)
                else:
                    instants = (calendar_time(row, exc['recurrence_id'], zone), calendar_time(exc, exc['start_utc'], zone))
                    relevant = any(t is None or left <= t.astimezone(timezone.utc) <= right for t in instants)
                if relevant:
                    members.append(exc)
            _check_provider_writes(view, cal, members)
            # Before any key filter, so that a lookup by key meets the same wait.
            if cal['provider'] == PROVIDER_GOOGLE and any(_ambiguous(view, m, zone, series) for m in members if m is not master):
                raise Unavailable('This date stands under two series until the sync settles it; try again after the next sync')
        if master and row['recurrence_id'] in ops.excluded_slots(master):
            continue
        by_slot = {exc['recurrence_id']: exc for exc in overrides}
        if (slot and cal['provider'] == PROVIDER_GOOGLE and current not in by_slot and current not in ops.excluded_slots(row)
                and not _generated_slot(row, current, zone)):
            shown = _shown_elsewhere(view, cid, _retired_instances(view, row['id'], (slot, current)), row['id'])
            _rebind_if_shown(shown, 'This date now stands under another series; preview and bind it again')
            if shown == 'cancelled':
                continue   # Google cancelled the date; the series it names keeps it cancelled
        for original, start, event_id, current_slot, all_day, response in _occurrences(
                row, slot, clock, overrides, left, right, zone, login, external, delta):
            if start is None:
                raise Unavailable('Calendar could not verify the event start')
            opens = _opens(start, timing, start.astimezone(zone).date() if all_day else None)
            start = start.astimezone(timezone.utc)
            declined = response == 'declined'
            has_future |= start > now and (external or not declined)
            if opens >= start or opens > now + LOOKAHEAD:
                continue
            if preview and external and start > now:
                external_starts.extend(((max(opens, now), 1), (start, -1)))
            window_key = blake2b(json_dumps([cid, eid, original]).encode('utf-8'), digest_size=16).hexdigest()
            if key and (window_key != key or start <= left):
                continue
            override = by_slot.get(current_slot)
            if not external and override and ops.verified_occurrence_response(view, override, row) is None:
                if exact or key:
                    raise Unavailable('This older date may still copy the series reply; explicitly answer this date to confirm')
                continue
            checked = external and not preview and (bool(key) or opens <= now)
            if checked and (start > left or exact):
                event = (by_slot.get(current_slot) or {**row, 'external_id': '', 'my_response': ''}) if clock else row
                match = current_slot if clock else (row['recurrence_id'] if row['master_id'] or held_series(row) else '')
                # Snapshot only connection fields that bind this answer; ordinary account status updates are unrelated.
                binding = {k: cal[k] for k in ('id', 'provider', 'external_id', 'href', 'access_role', 'tz')}
                grant = {k: account[k] for k in ('id', 'login', 'created_at')}
                if window_key in checks or len(checks) == MAX_CHECKS:
                    raise Unavailable('Calendar work windows cannot be confirmed within this read')
                checks[window_key] = Probe(binding, grant, event, row if clock else master if row['master_id'] else None,
                                           match, zone_id, iso_utc(start), iso_utc(opens), response)
            if external and not key and start > now:
                if opens > now:  # a prediction expires at the moment it would become permission to start
                    valid_until = min(valid_until, opens)
                elif checked:
                    valid_until = min(valid_until, start)
            if start > left and (checked or not declined):
                if window_key in windows or len(windows) == MAX_WINDOWS:
                    raise Unavailable('Calendar could not provide all uniquely identified windows')
                windows[window_key] = {'key': window_key, 'due_at': iso_utc(opens), 'not_after': iso_utc(start), 'event_id': event_id}
    active = 0
    for _, change in sorted(external_starts):
        active += change   # closes sort before opens at the same time
        if active > MAX_CHECKS:
            raise Unavailable('More than eight external dates overlap; use a shorter lead time or select fewer series')
    recurring = any(clock and not slot and row and _live(row) for row, slot, clock in selected)
    return ('ready' if has_future or recurring else 'ended', valid_until,
            sorted(windows.values(), key=lambda row: (row['due_at'], row['not_after'], row['key'])), checks)


def _preview(arguments, state, windows, **fields):
    encoded = json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    text = json_dumps({'status': 'preview', 'state': state, 'arguments': arguments, 'windows': windows, **fields})
    if len(encoded) > WATCH_ARGUMENT_BYTES or len(text) > TOOL_RESULT_LIMIT:
        raise Unavailable('Calendar selection is too large to bind; choose fewer series or one exact occurrence')
    return text


def _confirmation_failure(exc):
    # Only an explicit refusal proves access loss. A changed binding cannot be
    # restored by retrying the old request, even if the new account works.
    if exc.kind != 'auth':
        return Unavailable
    if exc.status == 409:
        if exc.reason in ('account_selection_required', 'connection_changed', 'consent_changed'):
            return RebindRequired
        # At the first refresh of a moved sign-in, the Host removes the tokens
        # on identity_unavailable. A temporary identity lookup failure is 503.
        if exc.reason in ('account_disconnected', 'expired', 'handover_unconfirmed',
                          'identity_mismatch', 'identity_unavailable',
                          'insufficient_scope', 'no_client', 'not_signed_in', 'provider_approval_required',
                          'provider_refused', 'provider_scope_mismatch', 'provider_scope_unconfirmed',
                          'refresh_rejected', 'token_rejected'):
            return AccessLost
    if exc.status in (400, 401, 403) or (exc.status == 404 and exc.reason in ('unknown_account', 'not_signed_in')):
        return AccessLost
    return Unavailable


def cal_work(state_dir, action='windows', event_id='', series_ids=None, minutes_before=None, days_before=None,
             at=None, timezone=None, anchors=None, key='', *, confirm=None):
    """Preview an immutable set of arguments, read its windows, or resolve a window key."""
    try:
        if action not in ('windows', 'preview', 'lookup') or (
                action == 'lookup' and not (isinstance(key, str) and HEX.fullmatch(key)) or action != 'lookup' and key):
            raise Unavailable('Use windows, preview, or lookup with a 32-character key only for lookup')
        timing = _timing(minutes_before, days_before, at, timezone)
        now = now_utc()
        with Store.read_cache(state_dir) as view:
            selected, arguments = _selection(view, event_id, series_ids, anchors, action == 'preview')
            try:
                projection = _project(view, selected, timing, now, key=key, preview=action == 'preview')
            except Unavailable as exc:
                if action != 'preview':
                    raise
                return _preview({**arguments, **timing}, 'unavailable', [], reason=str(exc))
        state, valid_until, windows, checks = projection
        if action == 'preview':
            return _preview({**arguments, **timing}, state, windows[:8])
        if checks:
            if confirm is None:
                raise Unavailable('The selected provider cannot confirm work windows')
            try:
                withdrawn = confirm(checks, timing)
            except ops.ProviderError as exc:
                error = _confirmation_failure(exc)
                raise error('Could not confirm the selected Calendar event and time') from None
            with Store.read_cache(state_dir) as view:
                selected, _ = _selection(view, event_id, series_ids, anchors, False)
                if _project(view, selected, timing, now, key=key) != projection:
                    raise Unavailable('Calendar changed while confirming work windows')
            windows = [window for window in windows if window['key'] not in withdrawn]
            if event_id and withdrawn and not windows:
                state = 'ended'
        if now_utc() >= valid_until:
            raise Unavailable('Calendar work observation expired during this read')
        if action == 'lookup':
            return json_dumps({'status': 'ok', 'window': windows[0]} if windows else {'status': 'not_found'})
        # UTC's short ISO spelling lets the entire 128-window result fit on older hosts too.
        result = json.dumps({'state': state, 'observed_at': iso_utc(now), 'valid_until': iso_utc(valid_until),
                             'windows': [{k: v for k, v in row.items() if k != 'event_id'} for row in windows]},
                            separators=(',', ':')).replace('+00:00"', 'Z"')
        if len(result) > TOOL_RESULT_LIMIT:
            raise Unavailable('Calendar work windows exceed the tool result limit')
        return result
    except (RebindRequired, AccessLost) as exc:
        if action == 'windows':
            flag = 'rebind' if isinstance(exc, RebindRequired) else 'access_lost'
            return json_dumps({'state': 'unavailable', 'reason': str(exc), flag: True})
        reason = str(exc)
    except Unavailable as exc:
        reason = str(exc)
    except (sqlite3.DatabaseError, OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError, ImportError):
        reason = 'Calendar could not verify the selected event data'
    return json_dumps({'state': 'unavailable', 'reason': reason} if action == 'windows' else {'status': 'unavailable', 'reason': reason})
