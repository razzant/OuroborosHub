"""Shared constants, time helpers and result shaping for the calendar skill.

Everything here is stdlib-only so the companion, the per-call child and the
offline tests share one vocabulary without importing providers.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from itertools import product
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:  # zoneinfo is stdlib since 3.9; tzdata may be missing on exotic hosts.
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except Exception:  # pragma: no cover - defensive
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment,misc]

SKILL_NAME = "calendar"
LOCAL_ACCOUNT_ID = "local"
DEFAULT_LOCAL_CALENDAR_ID = "local:personal"
DEFAULT_LOCAL_CALENDAR_NAME = "Личное"

PROVIDER_LOCAL = "local"
PROVIDER_YANDEX = "yandex"
PROVIDER_GOOGLE = "google"
PROVIDER_CALDAV = 'caldav'
PROVIDERS = (PROVIDER_LOCAL, PROVIDER_YANDEX, PROVIDER_GOOGLE, PROVIDER_CALDAV)
CALDAV_PROVIDERS = (PROVIDER_YANDEX, PROVIDER_CALDAV)

VISIBILITY_SHOWN = "shown"
VISIBILITY_HIDDEN = "hidden"
AVAIL_BUSY = "busy"
AVAIL_FREE = "free"
AVAIL_SOFT = "soft"          # «обычно»: гибкое предпочтение, не бронь (4 A, 34 A)
PUBLISH_FULL = "full"
PUBLISH_BUSY = "busy"        # копия «Занят»: только интервал (11 A)
BUSY_COPY_TITLE = "Занят"
REMINDERS_OFF = "off"        # events.reminders_json = '"off"': this event explicitly has none; '[]' (the default) follows the rules
REMINDERS_DEFAULT = "default"  # a reminders change back to the calendar/default rule

SCOPE_THIS = "this"
SCOPE_FOLLOWING = "following"
SCOPE_ALL = "all"
SCOPES = (SCOPE_THIS, SCOPE_FOLLOWING, SCOPE_ALL)

SECRET_KEYS = ("YANDEX_CALDAV_ACCOUNTS", "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
               "GOOGLE_CALENDAR_CLIENT_ID", "GOOGLE_CALENDAR_CLIENT_SECRET", "CALENDAR_TOKEN_KEY")

INTENT_PENDING = "pending"
INTENT_DONE = "done"
INTENT_FAILED = "failed"
INTENT_CONFLICT = "conflict"

MAX_EVENTS = 50
MAX_WINDOW_DAYS = 62
TOOL_RESULT_LIMIT = 15_000       # host cap for tool results (tool_capabilities.py)
DEFAULT_WORKING_HOURS = "09:00-19:00"
WEEKDAY_LABELS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ── time ────────────────────────────────────────────────────────────

def system_tz():
    """The host's local zone: an IANA zone when the OS tells us its name, else the fixed local offset."""
    if ZoneInfo is not None:
        import os
        for candidate in (os.environ.get("TZ") or "", _localtime_zone_name()):
            if candidate:
                try:
                    return ZoneInfo(candidate)
                except (ZoneInfoNotFoundError, ValueError, OSError):
                    continue
    return datetime.now().astimezone().tzinfo or timezone.utc


def _localtime_zone_name() -> str:
    """macOS/Linux keep /etc/localtime as a symlink into the zoneinfo tree."""
    try:
        import os
        target = os.path.realpath("/etc/localtime")
    except OSError:
        return ""
    marker = "zoneinfo/"
    idx = target.find(marker)
    return target[idx + len(marker):] if idx >= 0 else ""


def get_tz(name: str = ""):
    """IANA zone by name, or the system zone when the name is empty/unknown."""
    text = str(name or "").strip()
    if text and ZoneInfo is not None:
        try:
            return ZoneInfo(text)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    return system_tz()


def tz_name(tz) -> str:
    key = getattr(tz, "key", None)
    if key:
        return str(key)
    now = datetime.now(tz)
    return now.tzname() or str(tz)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    """Canonical storage form: ISO 8601 in UTC with explicit +00:00."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def iso_local(value: Any, tz) -> str:
    """ISO 8601 with the owner's offset — what tools and the widget return."""
    dt = parse_stored(value)
    if dt is None:
        return ""
    return dt.astimezone(tz).replace(microsecond=0).isoformat()


def parse_stored(value: Any) -> Optional[datetime]:
    """Parse a stored UTC ISO string (or pass an aware datetime through)."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_input(value: Any, tz, default: Optional[datetime] = None) -> Tuple[Optional[datetime], bool]:
    """Parse user/agent input.

    Returns ``(aware_datetime, is_date_only)``. A bare ``YYYY-MM-DD`` means an
    all-day date at local midnight; a naive datetime is interpreted in ``tz``;
    an explicit offset is honoured. Invalid supplied text raises ``ValueError``; omission keeps the default.
    """
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=tz)), False
    text = "" if value is None else str(value).strip()
    if not text:
        return default, False
    if _DATE_RE.match(text):
        try:
            d = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"Invalid calendar date: {text!r}") from exc
        return datetime.combine(d, time(0, 0), tzinfo=tz), True
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Invalid calendar time: {text!r}; use an ISO date or datetime") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt, False


def day_bounds(day: date, tz) -> Tuple[datetime, datetime]:
    start = datetime.combine(day, time(0, 0), tzinfo=tz)
    return start, start + timedelta(days=1)


def week_bounds(day: date, tz) -> Tuple[datetime, datetime]:
    monday = day - timedelta(days=day.weekday())
    start = datetime.combine(monday, time(0, 0), tzinfo=tz)
    return start, start + timedelta(days=7)


def parse_working_hours(text: str) -> Tuple[time, time]:
    raw = str(text or DEFAULT_WORKING_HOURS)
    try:
        a, b = raw.split("-", 1)
        start = time.fromisoformat(a.strip())
        end = time.fromisoformat(b.strip())
        if end > start:
            return start, end
    except ValueError:
        pass
    return time(9, 0), time(19, 0)


# ── identity ────────────────────────────────────────────────────────

def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def new_uid() -> str:
    return f"{uuid.uuid4()}@ouroboros-calendar"


def calendar_id(provider: str, account_login: str, external: str) -> str:
    if provider == PROVIDER_LOCAL:
        return f"local:{external}"
    return f"{provider}:{account_login}:{external}"


def account_id(provider: str, login: str) -> str:
    return LOCAL_ACCOUNT_ID if provider == PROVIDER_LOCAL else f"{provider}:{login}"


# ── results ─────────────────────────────────────────────────────────

def json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def bounded_result(obj: Dict[str, Any], limit: int = TOOL_RESULT_LIMIT, list_keys: Iterable[str] = ("events", "slots", "candidates", "items")) -> str:
    """Serialize a tool result under the host cap by trimming lists, never bytes.

    Silent truncation of a JSON string breaks the parser; trimming the longest
    list and disclosing ``truncated`` keeps the answer well-formed and honest.
    """
    text = json_dumps(obj)
    if len(text) <= limit:
        return text
    trimmed = dict(obj)
    for key in list_keys:
        items = trimmed.get(key)
        if not isinstance(items, list) or not items:
            continue
        lo, hi = 0, len(items)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            probe = {**trimmed, key: items[:mid], "truncated": True, "truncated_key": key}
            if len(json_dumps(probe)) <= limit:
                lo = mid
            else:
                hi = mid - 1
        trimmed = {**trimmed, key: items[:lo], "truncated": True, "truncated_key": key, "total_" + key: len(items)}
        text = json_dumps(trimmed)
        if len(text) <= limit:
            return text
    # Next: shorten bulky nested values (long lists inside `changes`/`event`, long strings) rather than cut the JSON.
    def _shrink(value: Any, depth: int = 0) -> Any:
        if isinstance(value, str) and len(value) > 500:
            return value[:500] + "…"
        if isinstance(value, list) and len(value) > 20:
            return [_shrink(v, depth + 1) for v in value[:20]] + [f"… ещё {len(value) - 20}"]
        if isinstance(value, dict) and depth < 3:
            return {k: _shrink(v, depth + 1) for k, v in value.items()}
        return value
    trimmed = {k: _shrink(v) for k, v in trimmed.items()}
    trimmed["truncated"] = True
    text = json_dumps(trimmed)
    if len(text) <= limit:
        return text
    # Last resort: keep the status (the caller's decision depends on it) and say what happened.
    return json_dumps({"status": trimmed.get("status") or "error", "message": "ответ слишком большой даже после сокращения", "truncated": True})


def validate_rrule_interval(rule_text: str) -> None:
    """RFC 5545 INTERVAL is positive; omission means one, never a work quota."""
    for part in str(rule_text).split(';'):
        key, _, value = part.partition('=')
        if key.strip().upper() == 'INTERVAL' and int(value) <= 0:
            raise ValueError('rrule INTERVAL must be a positive integer; omit it for the default 1')


def shifted_rrule_selectors(master, new_start):
    """Translate explicit clock/weekday selectors with the series' wall-calendar move.

    Keep factored selector sets and their period meaning. A caller can supply an
    explicit replacement rule for a calendar pattern this translation cannot infer.
    """
    text = str(master.get('rrule') or '')
    validate_rrule_interval(text)
    parts = [part.partition('=') for part in text.split(';') if part]
    values = {key.upper(): value for key, _, value in parts}
    if not any(key.startswith('BY') for key in values):
        return text
    zone = get_tz(master.get('tz') or '')
    old, new = parse_stored(master['start_utc']).astimezone(zone), parse_stored(new_start).astimezone(zone)
    date_shift = (new.date() - old.date()).days
    clock_shift = (new.hour - old.hour) * 3600 + (new.minute - old.minute) * 60 + new.second - old.second
    if not date_shift and not clock_shift:
        return text
    def explicit_rule():
        raise ValueError('This move needs an explicit replacement rrule to preserve its selectors. '
                         'Pass rrule together with the requested start; no changes were made.')
    calendar_keys = {'BYDAY', 'BYMONTHDAY', 'BYYEARDAY', 'BYWEEKNO', 'BYMONTH', 'BYSETPOS'}
    frequency = values.get('FREQ', '').upper()
    if clock_shift and frequency in ('SECONDLY', 'MINUTELY', 'HOURLY') and calendar_keys.intersection(values):
        explicit_rule()
    names = ('BYHOUR', 'BYMINUTE', 'BYSECOND')
    clocks = [tuple(map(int, values[key].split(','))) if key in values else (default,)
              for key, default in zip(names, (old.hour, old.minute, old.second))]
    if any(second == 60 for second in clocks[2]):
        explicit_rule()  # A leap-second selector is not an ordinary wall-clock coordinate.
    shifted = {divmod(hour * 3600 + minute * 60 + second + clock_shift, 86400)
               for hour, minute, second in product(*clocks)}
    days = {date_shift + day for day, _ in shifted}
    if len(days) != 1 and (frequency != 'DAILY' or int(values.get('INTERVAL', '1')) != 1
                           or calendar_keys.intersection(values)):
        explicit_rule()
    times = {(stamp // 3600, stamp // 60 % 60, stamp % 60) for _, stamp in shifted}
    axes = [sorted({value[index] for value in times}) for index in range(3)]
    if len(axes[0]) * len(axes[1]) * len(axes[2]) != len(times):
        explicit_rule()  # Independent BY fields cannot encode the translated correlated pairs.
    updates = {key: ','.join(map(str, axis)) for key, axis in zip(names, axes) if key in values}
    if any(len(axis) != 1 for key, axis in zip(names, axes) if key not in values):
        explicit_rule()
    day_shift = next(iter(days)) if len(days) == 1 else 0
    if day_shift and calendar_keys.intersection(values):
        if frequency not in ('DAILY', 'WEEKLY') or (calendar_keys - {'BYDAY'}).intersection(values):
            explicit_rule()
        weekdays = ('MO', 'TU', 'WE', 'TH', 'FR', 'SA', 'SU')
        selected = values.get('BYDAY', '').upper().split(',')
        if any(day not in weekdays for day in selected):
            explicit_rule()
        positions = [weekdays.index(day) for day in selected]
        week_start = weekdays.index(values.get('WKST', 'MO').upper())
        if frequency == 'WEEKLY' and int(values.get('INTERVAL', '1')) != 1 and len({
                ((day - week_start) % 7 + day_shift) // 7 for day in positions}) != 1:
            explicit_rule()
        updates['BYDAY'] = ','.join(weekdays[(day + day_shift) % 7] for day in positions)
    return ';'.join(key + '=' + updates.get(key.upper(), value) for key, _, value in parts)


def normalize_rrule_until(rule_text: str, tz, value_kind: str = "utc") -> str:
    """Preserve the inclusive cutoff while rendering UNTIL as UTC, floating time or DATE.

    Native writers choose the kind from the DTSTART they actually emit; aware
    expansion/comparison uses UTC. ``tz`` is the record's existing time basis.
    """
    parts = rule_text.split(";")
    for index, part in enumerate(parts):
        if not part.upper().startswith("UNTIL="):
            continue
        value = part.split("=", 1)[1].strip()
        try:
            if len(value) == 8:
                until = datetime.combine(datetime.strptime(value, "%Y%m%d").date() + timedelta(days=1),
                                         datetime.min.time(), tzinfo=tz) - timedelta(seconds=1)
            elif len(value) == 15 and value[8].upper() == "T":
                until = datetime.strptime(value.upper(), "%Y%m%dT%H%M%S").replace(tzinfo=tz)
            elif len(value) == 16 and value.upper().endswith("Z"):
                until = datetime.strptime(value.upper(), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            else:
                continue
        except ValueError:
            continue  # Keep malformed legacy text visible; validation still rejects it.
        if value_kind == "date":
            bound = until.astimezone(tz).strftime("%Y%m%d")
        elif value_kind == "floating":
            bound = until.astimezone(tz).strftime("%Y%m%dT%H%M%S")
        else:
            bound = until.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        parts[index] = "UNTIL=" + bound
    return ";".join(parts)


def event_status(value):
    """Native event status is separate from each attendee's participation response."""
    value = str(value or '').lower()
    return value if value in ('tentative', 'cancelled') else 'confirmed'


def event_field_value(row, field, *, provider_observation=False):
    """Comparable event meaning; provider wire formats cannot represent local soft preference."""
    value = row.get(field)
    if field == 'attendees_json':
        try:
            people = json.loads(value or '[]') if isinstance(value, str) or value is None else value
        except (ValueError, TypeError):
            return value
        if not isinstance(people, list) or any(not isinstance(person, dict) for person in people):
            return people
        normalized = []
        for person in people:
            status = str(person.get('status') or person.get('responseStatus') or 'needsAction').lower().replace('-', '')
            role = str(person.get('role') or ('optional' if person.get('optional') else '')).lower()
            role = 'optional' if role in ('optional', 'opt-participant') else '' if role in ('', 'required', 'req-participant') else role
            normalized.append(json.dumps({'email': person.get('email') or '', 'name': person.get('name') or person.get('displayName') or '',
                'comment': person.get('comment') or '', 'status': status, 'role': role,
                'additionalGuests': person.get('additionalGuests') or 0, 'resource': bool(person.get('resource'))}, sort_keys=True))
        return tuple(sorted(normalized))
    if field == 'availability' and provider_observation:
        return AVAIL_FREE if value == AVAIL_FREE else AVAIL_BUSY
    if field == 'all_day':
        return bool(value)
    if field in ('start_utc', 'end_utc'):
        instant = parse_stored(value)
        return instant.astimezone(get_tz(row.get('tz') or '')).date() if instant and row.get('all_day') else instant
    if field in ('rdates', 'exdates'):
        values = [part.strip() for part in str(value or '').split(',') if part.strip()]
        instants = [parse_stored(part) or part for part in values]
        if row.get('all_day'):
            return frozenset(value.astimezone(get_tz(row.get('tz') or '')).date() if isinstance(value, datetime) else value for value in instants)
        return frozenset(instants)
    if field == 'rrule':
        value = normalize_rrule_until(str(value or ''), get_tz(row.get('tz') or ''),
                                      'date' if row.get('all_day') else 'utc')
        parts = []
        for part in str(value or '').upper().split(';'):
            if not part:
                continue
            key, _, entry = part.partition('=')
            parts.append((key, tuple(sorted(entry.split(','))) if key.startswith('BY') else entry))
        return tuple(sorted(parts))
    return value or ''


DAV_REPLACED = 'provider_replaced'  # A retired CalDAV resource address now serves a different UID.
LOCAL_OCCURRENCE_RSVP = '{"local_occurrence_rsvp":true}'  # Local rows have no provider receipt.


def calendar_address(value):
    return str(value or '').strip().casefold().removeprefix('mailto:')


def caldav_has_mail_addresses(addresses):
    return any(re.fullmatch(r'[^\s@:/]+@[^\s@:/]+', calendar_address(value)) for value in addresses)


def caldav_can_exclude_attendance(row, login, addresses=()):
    """A complete event can show the owner is not invited; an unrelated principal URI cannot."""
    own = {calendar_address(value) for value in (*addresses, login)} - {''}
    return (calendar_address(row.get('organizer')) in own or not json.loads(row.get('attendees_json') or '[]')
            or caldav_has_mail_addresses(addresses))


def caldav_partstat(row, login, addresses=(), *, check_unknown=False):
    """Read the owner's PARTSTAT; None means an unidentified alias may change attendance."""
    people = json.loads(row.get('attendees_json') or '[]')
    if not isinstance(people, list) or any(not isinstance(person, dict) for person in people):
        raise ValueError('invalid attendee list')
    own = {calendar_address(value) for value in (*addresses, login)} - {''}
    parts = [(calendar_address(person.get('email')), str(person.get('status') or 'needs-action').casefold())
             for person in people]
    states = {state for address, state in parts if address in own}
    if len(states) > 1:
        raise ValueError('conflicting attendee responses')
    response = next(iter(states), '')
    if check_unknown and calendar_address(row.get('organizer')) not in own and not caldav_has_mail_addresses(addresses):
        # An unidentified address matters if it could change whether the owner declined.
        if any(address and address not in own and (state == 'declined') != (response == 'declined')
               for address, state in parts):
            return None
    return response


def effective_response(row, master=None):
    """An override stores its own reply; an untouched reply follows the series."""
    return row.get('my_response') or (master or {}).get('my_response') or ''


def event_time_kind(row):
    """One effective clock: DATE first, owner-wall floating/local routines, otherwise an instant."""
    if row.get('all_day'):
        return 'date'
    if row.get('time_kind') == 'floating' or row.get('availability') == AVAIL_SOFT and row.get('origin', 'local') == 'local':
        return 'floating'
    return 'absolute'


def calendar_time(row, value, owner_tz):
    """Project the effective event's clock, without moving its canonical stored anchor."""
    instant = parse_stored(value)
    if instant is not None and owner_tz is not None:
        kind = event_time_kind(row)
        if kind == 'date':
            return datetime.combine(instant.astimezone(get_tz(row.get('tz') or '')).date(), time(), tzinfo=owner_tz)
        if kind == 'floating':
            return instant.astimezone(get_tz(row.get('tz') or '')).replace(tzinfo=owner_tz)
    return instant


def stage_event_times(effective, changes, owner_tz):
    """Translate owner-wall timed inputs once; DATE edits already use the recorded civil basis.

    The addressed exception owns effective time. Its master owns only the
    original recurrence slot and subsequent whole-series transformations.
    """
    edited = {**effective, **changes}
    staged = dict(changes)
    zone = get_tz(edited.get('tz') or '')
    kind = event_time_kind(edited)
    if kind == 'date':
        for field in ('start_utc', 'end_utc'):
            if staged.get(field):
                value = parse_stored(staged[field]).astimezone(zone)
                midnight = datetime.combine(value.date(), time(), tzinfo=zone)
                staged[field] = iso_utc(midnight + timedelta(days=1) if field == 'end_utc' and value != midnight else midnight)
        if staged.get('start_utc'):
            start = parse_stored(staged['start_utc']).astimezone(zone)
            end = parse_stored(staged.get('end_utc') or effective['end_utc'])
            staged['end_utc'] = iso_utc(max(end, start + timedelta(days=1)))
    elif kind == 'floating' and owner_tz is not None:
        for field in ('start_utc', 'end_utc'):
            if staged.get(field):
                staged[field] = iso_utc(parse_stored(staged[field]).astimezone(owner_tz).replace(tzinfo=zone))
    return staged


def recurrence_time_delta(old, new, master):
    """Original slots move in the recurrence calendar, independently of effective override clocks."""
    zone = get_tz(master.get('tz') or '')
    if master.get('all_day'):
        return timedelta(days=(new.astimezone(zone).date() - old.astimezone(zone).date()).days)
    return new.astimezone(zone).replace(tzinfo=None) - old.astimezone(zone).replace(tzinfo=None)


def event_time_delta(old, new, row):
    return recurrence_time_delta(old, new, row) if event_time_kind(row) == 'floating' else new - old


def shift_event_time(value, delta, all_day, zone, floating=False):
    """Move a value in its effective clock; an absolute value retains elapsed-time semantics."""
    if all_day:
        day = value.astimezone(zone).date() + timedelta(days=round(delta.total_seconds() / 86400))
        return datetime.combine(day, time(), tzinfo=zone)
    if floating:
        return (value.astimezone(zone).replace(tzinfo=None) + delta).replace(tzinfo=zone)
    return value + delta


def shift_recurrence_time(master, value, delta):
    return shift_event_time(value, delta, bool(master.get('all_day')), get_tz(master.get('tz') or ''), True)


def following_series_start(target, original_slot, effective_start, requested_start):
    """A moved override changes the new segment by its displayed delta, not its original displacement."""
    if effective_start == original_slot:
        return requested_start
    return shift_recurrence_time(target, original_slot, recurrence_time_delta(effective_start, requested_start, target))


def shifted_rrule(master, new_start):
    """Move inherited selectors and the inclusive end in the recurrence clock.

    A UTC UNTIL is a wire spelling, not elapsed-time semantics for zoned slots.
    """
    text = shifted_rrule_selectors(master, new_start)
    delta = recurrence_time_delta(parse_stored(master['start_utc']), parse_stored(new_start), master)
    if not delta:
        return text
    zone = get_tz(master.get('tz') or '')
    kind = 'date' if master.get('all_day') else 'floating' if event_time_kind(master) == 'floating' else 'utc'
    parts = normalize_rrule_until(text, zone, kind).split(';')
    for index, part in enumerate(parts):
        key, _, value = part.partition('=')
        if key.upper() != 'UNTIL':
            continue
        fmt = '%Y%m%d' if len(value) == 8 else '%Y%m%dT%H%M%SZ' if value.endswith('Z') else '%Y%m%dT%H%M%S'
        try:
            bound = datetime.strptime(value, fmt).replace(tzinfo=timezone.utc if value.endswith('Z') else zone)
            moved = shift_recurrence_time(master, bound, delta)
            parts[index] = key + '=' + (moved.astimezone(timezone.utc) if value.endswith('Z') else moved).strftime(fmt)
        except ValueError:
            pass  # Keep malformed legacy evidence; never turn a finite rule into an endless one.
    return ';'.join(parts)


def series_move_changes(master, changes):
    """Preflight a whole-series move using the same time basis as its moved slots."""
    if parse_stored(changes['start_utc']) == parse_stored(master['start_utc']):
        return changes
    basis = {**master, **changes, 'start_utc': master['start_utc']}
    return {**changes, 'rrule': shifted_rrule(basis, changes['start_utc'])}


def has_recurrence(row):
    """DTSTART plus any recurrence property forms a set, including EXDATE-only cancellation."""
    return not row.get('master_id') and any(row.get(field) for field in ('rrule', 'rdates', 'exdates'))


def native_instance(row):
    """(recurringEventId, originalStartTime) retained in a Google instance's native payload; ('', {}) otherwise."""
    try:
        item = json.loads(row.get('raw_payload') or '{}') or {}
    except (TypeError, ValueError):
        return '', {}
    if not isinstance(item, dict):
        return '', {}
    original = item.get('originalStartTime')
    return str(item.get('recurringEventId') or ''), original if isinstance(original, dict) else {}


def held_series(row):
    """For a held Google instance (a root that keeps its original slot), the exact series ID it names; else ''."""
    if row.get('master_id') or not row.get('recurrence_id'):
        return ''
    return native_instance(row)[0]


def instance_slot(row, master, original=None):
    """The series address of a Google instance, read once from its native ``originalStartTime``.

    A date is that civil date in the series' zone and a time is its instant, wherever the meeting itself now
    is; the stored row (whose own zone may be the moved meeting's) is used only when no native slot is kept.
    """
    original = native_instance(row)[1] if original is None else original
    try:
        if original.get('date'):
            day = date.fromisoformat(str(original['date']))
            return iso_utc(datetime.combine(day, time(), tzinfo=get_tz(master.get('tz') or '')))
        if original.get('dateTime'):
            instant = datetime.fromisoformat(str(original['dateTime']).replace('Z', '+00:00'))
            zone = str(original.get('timeZone') or '')
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=get_tz(zone or master.get('tz') or ''))
            return civil_in_basis({'recurrence_id': iso_utc(instant), 'tz': zone, '_recurrence_tz': zone or 'UTC'},
                                  master).get('recurrence_id') or ''
    except (TypeError, ValueError):
        pass
    return civil_in_basis(row, master).get('recurrence_id') or ''


def civil_in_basis(row, basis, *, recurrence_basis=None):
    """Retain effective coordinates; an exception's original slot uses its master's basis."""
    if not basis.get('tz'):
        return row
    incoming_zone, stored_zone = get_tz(row.get('tz') or ''), get_tz(basis['tz'])
    def anchor(value, zone, date_only=False, target_zone=stored_zone):
        instant = parse_stored(value)
        if instant is None:
            return value
        local = instant.astimezone(zone)
        return iso_utc(datetime.combine(local.date(), time(), tzinfo=target_zone) if date_only else local.replace(tzinfo=target_zone))
    result = dict(row)
    if (row.get('time_kind') == 'absolute' and not row.get('all_day') and '_start_tzid' in row
            and not row['_start_tzid'] and not has_recurrence(row)):
        # A native UTC instant does not replace known authoring-zone metadata.
        result['tz'] = basis['tz']
    if row.get('all_day') or row.get('time_kind') == 'floating':
        result['tz'] = basis['tz']
        for field in ('start_utc', 'end_utc'):
            if result.get(field):
                result[field] = anchor(result[field], incoming_zone, bool(row.get('all_day')))
        for field in ('exdates', 'rdates'):
            if result.get(field):
                result[field] = ','.join(anchor(value, incoming_zone, bool(row.get('all_day'))) for value in result[field].split(','))
    slot_basis = basis if recurrence_basis is None else recurrence_basis
    if result.get('recurrence_id') and (slot_basis.get('all_day') or slot_basis.get('time_kind') == 'floating'):
        result['recurrence_id'] = anchor(result['recurrence_id'], get_tz(row.get('_recurrence_tz') or row.get('tz') or ''),
                                         bool(slot_basis.get('all_day')), get_tz(slot_basis.get('tz') or basis['tz']))
    return result


def routine_time(row, value, owner_tz):
    """Compatibility entrypoint for the shared effective-event clock projection."""
    return calendar_time(row, value, owner_tz)


def event_public(row: Dict[str, Any], tz, compact: bool = True) -> Dict[str, Any]:
    """Public projection of an event row for tools and the widget."""
    def displayed(field):
        value = row.get(field)
        if row.get('_display_times') or row.get('display_occurrence_start_utc'):
            return value
        return calendar_time(row, value, tz)
    out: Dict[str, Any] = {
        "id": row.get("id"),
        "title": row.get("title") or "",
        "start": iso_local(displayed('start_utc'), tz),
        "end": iso_local(displayed('end_utc'), tz),
        "all_day": bool(row.get("all_day")),
        "calendar_id": row.get("calendar_id"),
        "calendar_name": row.get("calendar_name") or "",
        "visibility": row.get("visibility") or VISIBILITY_SHOWN,
        "availability": row.get("availability") or AVAIL_BUSY,
        "status": row.get("status") or "confirmed",
    }
    if row.get("occurrence_start_utc"):
        out["occurrence_start"] = iso_local(row.get("display_occurrence_start_utc") or row.get("occurrence_start_utc"), tz)
        out["series_id"] = row.get("series_id") or row.get("id")
    if row.get("rrule"):
        out["rrule"] = row.get("rrule")
    if row.get("link_group_id"):
        out["link_group_id"] = row.get("link_group_id")
        out["is_primary"] = bool(row.get("is_primary", 1))
        out['link_state'] = row.get('link_state') or 'following'
        if row.get('deleted_at'):
            out['missing'] = True
    if row.get("sync_state") and row.get("sync_state") != "synced":
        out["sync_state"] = row.get("sync_state")
    if not compact:
        own = own_reminders(row.get("reminders_json"))
        out.update({
            "description": row.get("description") or "",
            "location": row.get("location") or "",
            "tz": row.get("tz") or "",
            "organizer": row.get("organizer") or "",
            "attendees": _loads(row.get("attendees_json"), []),
            "my_response": row.get("my_response") or "",
            "reminders": own or [],
            "origin": row.get("origin") or "local",
            "external_id": row.get("external_id") or "",
            "updated_at": row.get("updated_at") or "",
        })
        if own == []:
            out["reminders_off"] = True   # explicitly none; an empty list alone means «by the calendar/default rule»
    else:
        loc = row.get("location") or ""
        if loc:
            out["location"] = loc[:120]
    return out


def own_reminders(reminders_json: Any) -> Optional[List[int]]:
    """An event's own reminder minutes: None = follows the calendar/default rule (the stored default '[]'),
    [] = explicitly none, otherwise its own offsets."""
    data = _loads(reminders_json, [])
    if data == REMINDERS_OFF:
        return []
    if not isinstance(data, list) or not data:
        return None
    out: List[int] = []
    for item in data:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def reminders_to_json(value: Any) -> str:
    """Stored form of a reminders change: 'default' → follow the rules, [] → explicitly none, [m, …] → own minutes."""
    if isinstance(value, str) and value.strip().lower() == REMINDERS_DEFAULT:
        return "[]"
    minutes = [int(x) for x in value]
    return json.dumps(minutes if minutes else REMINDERS_OFF)


def _loads(text: Any, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def label(ev: Dict[str, Any], tz) -> str:
    shown = event_public(ev, tz)
    s, e = parse_stored(shown['start']), parse_stored(shown['end'])
    if s is None or e is None:
        return str(ev.get("title") or "")
    if ev.get("all_day"):
        when = "весь день"
    else:
        when = f"{s.astimezone(tz):%H:%M}–{e.astimezone(tz):%H:%M}"
    return f"{when} · {ev.get('title') or ''}"
