"""CalDAV adapters (including Yandex) and the resolver both processes share.

Event calls address one calendar and expose:
``list_calendars() -> [calendar dict]``, ``fetch(calendar, cursor, tz) -> (events, cursor, kind, extra)``,
``create(calendar, event, payload) -> {external_id, href, etag}``,
``update(calendar, event, expected_etag, payload) -> {etag}``,
``delete(calendar, event, expected_etag, payload)``, ``respond(calendar, event, payload) -> {etag}``.
Recurrence scopes, linked copies and leases are ``ops.py``'s job, never the adapter's.
"""

from __future__ import annotations

import base64
import copy
import http.client
import uuid
import json
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from model import (
    AVAIL_BUSY, AVAIL_FREE, PROVIDER_GOOGLE, PROVIDER_LOCAL, PROVIDER_YANDEX, PROVIDER_CALDAV, account_id as make_account_id, calendar_id as make_calendar_id,
    get_tz, tz_name as zone_name, iso_utc, now_utc, own_reminders, parse_stored, normalize_rrule_until, has_recurrence, event_status, calendar_address,
    caldav_has_mail_addresses,
)
from ops import ProviderError, never_connected
from xml.sax.saxutils import escape

YANDEX_BASE = "https://caldav.yandex.ru"
HTTP_TIMEOUT = 20
USER_AGENT = "Ouroboros-Calendar/1.0"
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav", "cs": "http://calendarserver.org/ns/"}
SYNC_WINDOW_PAST_DAYS = 30
SYNC_WINDOW_FUTURE_DAYS = 400


def sync_window(at=None):
    """The exact UTC-day query interval, shared with the ctag cache key."""
    today = (at or now_utc()).astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=SYNC_WINDOW_PAST_DAYS), today + timedelta(days=SYNC_WINDOW_FUTURE_DAYS + 1)


# ── secrets → accounts ──────────────────────────────────────────────

def parse_yandex_accounts(raw: Any) -> Tuple[List[Dict[str, str]], str]:
    """``YANDEX_CALDAV_ACCOUNTS`` is a JSON list of {login, app_password, alias?} (30 A)."""
    text = str(raw or "").strip()
    if not text:
        return [], ""
    try:
        data = json.loads(text)
    except ValueError:
        return [], "YANDEX_CALDAV_ACCOUNTS должен быть JSON-списком вида [{\"login\": \"…@yandex.ru\", \"app_password\": \"…\", \"alias\": \"личный\"}]"
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return [], "YANDEX_CALDAV_ACCOUNTS: ожидается список"
    out: List[Dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        login = str(item.get("login") or item.get("email") or item.get("user") or "").strip()
        pwd = str(item.get("app_password") or item.get("password") or "")
        if not login or not pwd:
            continue
        alias = str(item.get("alias") or login.split("@")[0]).strip()
        out.append({"login": login, "app_password": pwd, "alias": alias})
    if not out:
        return [], "YANDEX_CALDAV_ACCOUNTS: ни одной записи с login и app_password"
    return out, ""


class Providers:
    """Resolve an adapter for an account id from the secrets both processes were given."""

    def __init__(self, secrets: Dict[str, Any], state_dir: str, host: Any = None, *, read_only_vault=False):
        self.secrets = dict(secrets or {})
        self.state_dir = state_dir
        self.read_only_vault = read_only_vault
        self.yandex_accounts, self.yandex_error = parse_yandex_accounts(self.secrets.get("YANDEX_CALDAV_ACCOUNTS"))
        self._cache: Dict[str, Any] = {}
        self.errors: Dict[str, str] = {}   # account_id → why no adapter (wrong key, missing token…), for honest statuses
        self.saved_accounts = {}
        self.vault_error = ''
        self.google_host = {'host': host} if host is not None else None   # google_host's session: the Host Service client and store, on first use
        try:
            from credentials import load_tokens
            passphrase = str(self.secrets.get('CALENDAR_TOKEN_KEY') or '')
            self.saved_accounts = (load_tokens(state_dir, passphrase, create_key=False) if read_only_vault
                                   else load_tokens(state_dir, passphrase))
        except ProviderError as exc:
            self.vault_error = exc.message

    def adapter_for(self, account_id: str):
        google = account_id.startswith(PROVIDER_GOOGLE + ':')
        if not google and account_id in self._cache:
            return self._cache[account_id]
        adapter = None
        saved = self.saved_accounts.get(account_id) or {}
        try:
            if saved.get('provider') in (PROVIDER_YANDEX, PROVIDER_CALDAV):
                if not saved.get('login') or not saved.get('password'):
                    raise ProviderError('auth', 'Saved CalDAV credentials are incomplete; reconnect this account.')
                if saved['provider'] == PROVIDER_YANDEX:
                    adapter = YandexAdapter(saved['login'], saved['password'])
                else:
                    adapter = CalDAVAdapter(saved['login'], saved['password'], saved['server_url'], account_id=account_id,
                                            home_url=saved.get('home_url'))
                adapter.attendee_addresses = tuple(saved.get('attendee_addresses') or ())
            elif account_id.startswith(PROVIDER_YANDEX + ":"):
                login = account_id.split(":", 1)[1]
                for acc in self.yandex_accounts:
                    if acc["login"] == login:
                        adapter = YandexAdapter(login, acc["app_password"])
                        break
            elif google:
                import google_host
                adapter = google_host.adapter_for(self, account_id.split(':', 1)[1], cached=self._cache.get(account_id))
        except ProviderError as exc:
            self.errors[account_id] = exc.message
        except Exception as exc:
            self.errors[account_id] = f"{type(exc).__name__}: {exc}"
        if adapter is not None:
            self.errors.pop(account_id, None)
        if adapter is None and account_id != PROVIDER_LOCAL and account_id not in self.errors:
            self.errors[account_id] = self.vault_error or 'No saved credentials for this account; reconnect it to restore access.'
        self._cache[account_id] = adapter
        return adapter


# ── iCalendar helpers (icalendar library) ───────────────────────────

def _ical():
    try:
        import icalendar  # noqa: F401
        return icalendar
    except Exception as exc:  # dependency missing in this process
        raise ProviderError("unsupported", f"библиотека icalendar недоступна: {exc}")


def _as_utc(value: Any, tz_hint) -> Tuple[str, bool]:
    """icalendar decoded value → (stored UTC iso, all_day)."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=tz_hint)
        return iso_utc(dt), False
    if isinstance(value, date):
        dt = datetime.combine(value, datetime.min.time(), tzinfo=tz_hint)
        return iso_utc(dt), True
    raise ProviderError("parse", f"неизвестный тип даты {type(value).__name__}")


def _floating_start(component):
    """RFC 5545 floating DATE-TIME has neither UTC offset nor a TZID parameter."""
    value = component.decoded('DTSTART', None)
    return isinstance(value, datetime) and value.tzinfo is None and not getattr(component.get('DTSTART'), 'params', {}).get('TZID')


def _dt_list(prop: Any, tz_hint=timezone.utc, parse_errors=None) -> List[str]:
    """EXDATE/RDATE (single or list of vDDDLists) → sorted ISO-UTC strings; DATE values live in the event's zone (like DTSTART)."""
    items = prop if isinstance(prop, list) else [prop]
    out: List[str] = []
    for item in items:
        if item is None:
            continue
        dts = getattr(item, "dts", None) or []
        if not dts and parse_errors is not None:
            parse_errors.append('calendar recurrence date list could not be read')
        for d in dts:
            value = getattr(d, "dt", None)
            if isinstance(value, datetime):
                out.append(iso_utc(value if value.tzinfo else value.replace(tzinfo=tz_hint)))
            elif isinstance(value, date):
                out.append(iso_utc(datetime.combine(value, datetime.min.time(), tzinfo=tz_hint)))
            elif parse_errors is not None:
                parse_errors.append('calendar recurrence date has an unsupported form')
    return sorted(set(out))


def ics_to_rows(ics_text: str, calendar_id: str, href: str, etag: str, default_tz, *, parse_errors=None,
                allow_sparse_cancel=False, allow_sparse_master=False) -> List[Dict[str, Any]]:
    """One .ics resource → master row (+ exception rows with recurrence_id). Unknown fields ride in raw_payload."""
    icalendar = _ical()
    try:
        cal = icalendar.Calendar.from_ical(ics_text)
    except Exception as exc:
        raise ProviderError("parse", f"не удалось разобрать VCALENDAR: {exc}")
    rows: List[Dict[str, Any]] = []
    master: Optional[Dict[str, Any]] = None
    exceptions: List[Dict[str, Any]] = []
    for comp in cal.walk("VEVENT"):
        uid = str(comp.get("UID") or "")
        dtstart = comp.decoded("DTSTART", None)
        rec_id = comp.decoded('RECURRENCE-ID', None)
        status = str(comp.get('STATUS') or 'CONFIRMED').lower()
        sparse = dtstart is None and uid and status == 'cancelled' and allow_sparse_cancel
        start_prop = 'DTSTART'
        if sparse:
            if isinstance(rec_id, (date, datetime)):
                dtstart, start_prop = rec_id, 'RECURRENCE-ID'
            elif (allow_sparse_master and comp.get('RECURRENCE-ID') is None
                  and not any(name == 'RECURRENCE-ID' for name, _ in comp.errors)):
                dtstart = datetime(1970, 1, 1, tzinfo=timezone.utc)  # status-only master is never materialized
        if dtstart is None:
            if parse_errors is not None:
                parse_errors.append('VEVENT is missing DTSTART')
            continue
        if not uid and parse_errors is not None:
            parse_errors.append('VEVENT is missing UID')
        tz_hint = getattr(dtstart, "tzinfo", None) or default_tz
        start_tzid = str(getattr(comp.get(start_prop), 'params', {}).get('TZID') or '')
        floating = isinstance(dtstart, datetime) and dtstart.tzinfo is None and not start_tzid
        start_utc, all_day = _as_utc(dtstart, tz_hint)
        dtend = comp.decoded("DTEND", None)
        if dtend is None:
            dur = comp.decoded("DURATION", None)
            if isinstance(dur, timedelta):
                dtend = dtstart + dur
            else:
                dtend = dtstart + (timedelta(days=1) if all_day else timedelta(hours=1))
        end_utc, _ = _as_utc(dtend, tz_hint)
        tz_name = getattr(getattr(dtstart, "tzinfo", None), "key", "") or ""
        rrule = comp.get("RRULE")
        if isinstance(rrule, list):
            if parse_errors is not None:
                parse_errors.append('calendar event contains more than one recurrence rule')
            rrule = rrule[-1] if rrule else None
        rrule_text = rrule.to_ical().decode() if rrule is not None else ""
        if parse_errors is not None and (comp.get('EXRULE') or getattr(comp.get('RECURRENCE-ID'), 'params', {}).get('RANGE')):
            parse_errors.append('calendar recurrence contains an unsupported range or exclusion rule')
        rec_tz = getattr(rec_id, 'tzinfo', None) or default_tz
        rec_key = _as_utc(rec_id, rec_tz)[0] if rec_id is not None else ""
        attendees = []
        for att in _listify(comp.get("ATTENDEE")):
            params = getattr(att, "params", {}) or {}
            attendees.append({"email": str(att).replace("mailto:", "").replace("MAILTO:", ""), "name": str(params.get("CN") or ""),
                              "status": str(params.get("PARTSTAT") or "").lower(), "role": str(params.get("ROLE") or "").lower()})
        organizer = str(comp.get("ORGANIZER") or "").replace("mailto:", "").replace("MAILTO:", "")
        reminders: List[int] = []
        for alarm in comp.walk("VALARM"):
            trig = alarm.decoded("TRIGGER", None)
            if isinstance(trig, timedelta):
                reminders.append(int(-trig.total_seconds() // 60))
        row = {
            "calendar_id": calendar_id, "uid": uid, "external_id": uid, "href": href, "etag": etag,
            "title": str(comp.get("SUMMARY") or ""), "description": str(comp.get("DESCRIPTION") or ""),
            "location": str(comp.get("LOCATION") or ""), "start_utc": start_utc, "end_utc": end_utc, "tz": tz_name or (zone_name(tz_hint) if all_day or floating else ""),
            "time_kind": "floating" if floating else "absolute",
            "_start_tzid": start_tzid,
            "all_day": all_day, "rrule": rrule_text, "exdates": ",".join(_dt_list(comp.get("EXDATE"), tz_hint, parse_errors)),
            "rdates": ",".join(_dt_list(comp.get("RDATE"), tz_hint, parse_errors)),
            "recurrence_id": rec_key, "_recurrence_tz": zone_name(rec_tz),
            "status": event_status(status),
            "organizer": organizer, "attendees_json": json.dumps(attendees, ensure_ascii=False),
            "reminders_json": json.dumps(sorted(set(reminders))), "origin": "external",
            "availability": AVAIL_FREE if str(comp.get("TRANSP") or "OPAQUE").upper() == "TRANSPARENT" else AVAIL_BUSY,
            "sync_state": "synced", "raw_payload": ics_text if rec_key == "" else "",
        }
        if rec_key:
            if sparse:
                row['_sparse_cancel'] = True
            exceptions.append(row)
        else:
            if master is not None and parse_errors is not None:
                parse_errors.append('resource contains more than one master VEVENT')
            master = row
    if master is not None:
        rows.append(master)
    if parse_errors is not None and any(row.get('_sparse_cancel') and (not master or row['uid'] != master['uid'])
                                        for row in exceptions):
        parse_errors.append('sparse CalDAV cancellation has no matching master in its resource')
    rows.extend(exceptions)
    return rows


def materialized_event_status(event, store, occurrence_key=None):
    """Recover a legacy flattened field for a new derived event, without changing old commands.

    The retained native object is a cached observation, not a fresh provider read.
    Explicit status work (including an acknowledged choice) outranks that cache;
    a status inherited by every desired snapshot is not itself an authored choice.
    """
    status = event_status(event.get('status'))
    if status == 'cancelled' or event.get('deleted_at') or event.get('sync_state') == 'pending_delete':
        return status
    try:
        source = store.native_cache_source(event)
        if source is None:
            return status
        raw, provider = source['raw_payload'], source['provider']
        if provider == PROVIDER_GOOGLE:
            from providers_google import gevent_to_row
            native = gevent_to_row(json.loads(raw), event['calendar_id'], get_tz(source.get('tz') or ''))
            # Google Events id is calendar-scoped. Its iCalUID need not equal
            # the authored UID we keep across copies/retries.
            matches = [native] if native and event.get('external_id') and native.get('external_id') == event['external_id'] else []
        elif provider in (PROVIDER_CALDAV, PROVIDER_YANDEX):
            if not event.get('uid'):
                return status
            # Select the exact UID/component before decoding: a resource may contain
            # another master or detached occurrence with a different event status.
            matches = []
            for component in _ical().Calendar.from_ical(raw).walk('VEVENT'):
                if str(component.get('UID') or '') != event.get('uid'):
                    continue
                selected = _ical().Calendar()
                selected.add_component(component)
                matches.extend(ics_to_rows(selected.to_ical().decode('utf-8'), event['calendar_id'],
                                           source.get('href') or '', source.get('etag') or '', get_tz(source.get('tz') or '')))
        else:
            return status
        if occurrence_key is not None:
            own = [row for row in matches if row.get('recurrence_id', '') == occurrence_key]
            if own:
                return own[0]['status'] if len(own) == 1 else status
        if status != 'confirmed':
            return status
        matches = [row for row in matches if row.get('recurrence_id', '') == event.get('recurrence_id', '')]
        if len(matches) != 1 or matches[0]['status'] != 'tentative':
            return status
        explicit = None
        for intent in store.intents_for_event(event['id']):
            if intent.get('state') == 'resolved':
                continue
            payload = json.loads(intent.get('payload_json') or '{}')
            result = json.loads(intent.get('result_json') or '{}')
            if intent.get('kind') == 'delete' or 'status' in (payload.get('changes') or {}):
                explicit = (intent.get('state'), result.get('etag'))
        if explicit:
            # Current explicit work wins; a later usable native snapshot can
            # supersede a historical ACK without turning that ACK into a veto.
            if explicit[0] != 'done' or not explicit[1] or not source.get('etag') or source['etag'] == explicit[1]:
                return status
        return 'tentative'
    except (ProviderError, ValueError, TypeError, KeyError, AttributeError):
        return status  # Missing usable native/command facts cannot justify a different status.


def _listify(value: Any) -> List[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def row_to_ics(event: Dict[str, Any], prodid: str = "-//Ouroboros//calendar//RU", mute_alarms: bool = False,
               removed_exdates: Optional[List[str]] = None, cancelled_slots: Optional[List[str]] = None,
               changed_fields=None, truncate_before=None, rsvp=None) -> str:
    """Build VCALENDAR from a row; when the row carries the provider's original text, edit it in place.

    ``mute_alarms`` = the owner switched «напоминает Уроборос» on for this calendar: no VALARM goes to the provider.
    ``removed_exdates`` removes only observed replaced dates; ``cancelled_slots``
    retains separately acknowledged occurrence cancellations across rule changes.
    ``changed_fields=None`` keeps full replacement for creates/legacy callers.
    ``truncate_before`` retires detached slots only for an explicit series split/cut.
    An explicit sparse set preserves untouched raw temporal properties, guests and alarms;
    fields without a raw source are constructed from the desired row.
    """
    icalendar = _ical()
    start = parse_stored(event.get("start_utc"))
    end = parse_stored(event.get("end_utc"))
    if start is None or end is None:
        raise ProviderError("parse", "у события нет времени начала/конца")
    tz = get_tz(event.get("tz") or "")
    all_day = bool(event.get("all_day"))
    cal = None
    vevent = None
    raw = str(event.get("raw_payload") or "")
    if raw:
        try:
            cal = icalendar.Calendar.from_ical(raw)
            for comp in cal.walk("VEVENT"):
                if comp.get("RECURRENCE-ID") is None:
                    vevent = comp
                    break
        except Exception:
            cal, vevent = None, None
    alarm_source = vevent
    if cal is None or vevent is None:
        cal = icalendar.Calendar()
        cal.add("PRODID", prodid)
        cal.add("VERSION", "2.0")
        vevent = icalendar.Event()
        cal.add_component(vevent)
        keep_start = keep_end = False
    else:
        temporal = set(changed_fields) if changed_fields is not None else None
        recurrence_added = has_recurrence(event) and not (vevent.get('RRULE') or vevent.get('RDATE') or vevent.get('EXDATE'))
        keep_start = temporal is not None and not recurrence_added and not temporal.intersection(('start_utc', 'all_day', 'tz', 'time_kind'))
        keep_end = temporal is not None and not recurrence_added and not temporal.intersection(('end_utc', 'all_day', 'tz', 'time_kind'))
        if vevent.get('DURATION') is not None and temporal is not None and 'start_utc' in temporal:
            keep_end = False
        if not has_recurrence(event) and (vevent.get('RRULE') or vevent.get('RDATE')):
            for comp in list(cal.walk('VEVENT')):
                if comp.get('RECURRENCE-ID') is not None:
                    cal.subcomponents.remove(comp)
        cut = parse_stored(truncate_before)
        if cut is not None:
            for comp in list(cal.walk("VEVENT")):
                rid = comp.get("RECURRENCE-ID")
                if rid is None:
                    continue
                rid_dt = comp.decoded("RECURRENCE-ID")
                rid_utc = _as_utc(rid_dt, tz)[0] if rid_dt is not None else ""
                if rid_utc and parse_stored(rid_utc) >= cut:
                    cal.subcomponents.remove(comp)
    try:
        seq = int(vevent.get("SEQUENCE", 0)) + 1
    except (TypeError, ValueError):
        seq = 1
    live_exdates: List[str] = []
    if vevent.get("EXDATE") is not None and has_recurrence(event):
        try:
            live_start = _as_utc(vevent.decoded("DTSTART"), tz)[0]
            live_rule = vevent.get("RRULE").to_ical().decode("utf-8") if vevent.get("RRULE") is not None else ""
        except Exception:
            live_start, live_rule = "", ""
        if live_start == str(event.get("start_utc") or "") and live_rule == str(event.get("rrule") or ""):
            live_exdates = _dt_list(vevent.get("EXDATE"), tz)   # same series: cancellations that live only on the server stay
    live_exdates = [value for value in live_exdates if value not in (removed_exdates or [])]
    floating = event['time_kind'] == 'floating' if event.get('time_kind') else _floating_start(vevent)
    kept = ({'DTSTART'} if keep_start else set()) | ({'DTEND', 'DURATION'} if keep_end else set())
    if changed_fields is not None and 'status' not in changed_fields and vevent.get('STATUS') is not None:
        kept.add('STATUS')  # A legacy cached row may predate preservation of native TENTATIVE.
    for key in ("DTSTART", "DTEND", "DURATION", "SUMMARY", "DESCRIPTION", "LOCATION", "RRULE", "STATUS", "LAST-MODIFIED", "DTSTAMP", "SEQUENCE",
                "EXDATE", "RDATE", "TRANSP"):
        if key in vevent and key not in kept:
            del vevent[key]
    uid = str(event.get("uid") or event.get("external_id") or "")
    if "UID" not in vevent and uid:
        vevent.add("UID", uid)
    now = now_utc()
    def wire_time(value):
        local = value.astimezone(tz)
        return local.date() if all_day else local.replace(tzinfo=None) if floating else local if has_recurrence(event) else value.astimezone(timezone.utc)
    if not keep_start:
        vevent.add('DTSTART', wire_time(start))
    if not keep_end:
        vevent.add('DTEND', wire_time(end))
    vevent.add("SUMMARY", str(event.get("title") or ""))
    if event.get("description"):
        vevent.add("DESCRIPTION", str(event["description"]))
    if event.get("location"):
        vevent.add("LOCATION", str(event["location"]))
    if event.get("rrule"):
        rule = str(event["rrule"])
        emitted_start = vevent.decoded("DTSTART")
        until_kind = "date" if not isinstance(emitted_start, datetime) else "floating" if emitted_start.tzinfo is None else "utc"
        if until_kind != "floating" or event.get("tz"):
            rule = normalize_rrule_until(rule, tz, until_kind)
        vevent.add("RRULE", icalendar.vRecur.from_ical(rule))
    all_exdates = sorted(set([x for x in str(event.get("exdates") or "").split(",") if x] + (live_exdates if has_recurrence(event) else [])))
    if has_recurrence(event):
        all_exdates = sorted(set(all_exdates) | set(cancelled_slots or []))
    if all_exdates:
        ex = [parse_stored(x) for x in all_exdates]
        ex = [x.astimezone(tz).date() if all_day else x.astimezone(tz).replace(tzinfo=None) if floating else x.astimezone(tz) for x in ex if x]
        if ex:
            vevent.add("EXDATE", ex)
            if all_day:
                vevent["EXDATE"].params["VALUE"] = "DATE"
    if event.get("rdates"):
        rd = [parse_stored(x) for x in str(event["rdates"]).split(",") if x]
        rd = [x.astimezone(tz).date() if all_day else x.astimezone(tz).replace(tzinfo=None) if floating else x.astimezone(tz) for x in rd if x]
        if rd:
            vevent.add("RDATE", rd)
    if 'STATUS' not in kept:
        vevent.add("STATUS", event_status(event.get("status")).upper())
    vevent.add("TRANSP", "TRANSPARENT" if event.get("availability") == AVAIL_FREE else "OPAQUE")
    vevent.add("DTSTAMP", now)
    vevent.add("LAST-MODIFIED", now)
    vevent.add("SEQUENCE", seq)
    _write_event_people(vevent, event, changed_fields, source=alarm_source, rsvp=rsvp)
    _write_event_alarms(vevent, event, mute_alarms, changed_fields, source=alarm_source)
    if hasattr(cal, "add_missing_timezones"):
        try:
            cal.add_missing_timezones()
        except Exception:
            pass
    return cal.to_ical().decode("utf-8")


def _write_event_people(vevent, event, changed_fields, *, source=None, rsvp=None):
    """A sparse edit preserves native guest parameters; RSVP changes only our PARTSTAT."""
    icalendar = _ical()
    for field, key in (('organizer', 'ORGANIZER'), ('attendees', 'ATTENDEE')):
        keep = changed_fields is not None and field not in changed_fields and (field + '_json') not in changed_fields and source is not None
        original = copy.deepcopy(source.get(key)) if keep else None
        vevent.pop(key, None)
        if original is not None:
            vevent[key] = original
        if key == 'ORGANIZER' and not keep and event.get('organizer'):
            vevent.add(key, 'mailto:' + str(event['organizer']).replace('mailto:', ''))
        if key == 'ATTENDEE' and keep:
            if rsvp:
                for attendee in _listify(vevent.get(key)):
                    if str(attendee).lower().removeprefix('mailto:') == rsvp['email'].lower():
                        attendee.params['PARTSTAT'] = str(rsvp['response']).upper()
            return
    try:
        attendees = json.loads(event.get("attendees_json") or "[]")
    except ValueError:
        attendees = []
    for att in attendees:
        email = str(att.get("email") or "").strip()
        if not email:
            continue
        addr = icalendar.vCalAddress("mailto:" + email.replace("mailto:", ""))
        if att.get("name"):
            addr.params["CN"] = icalendar.vText(str(att["name"]))
        status = str(att.get("status") or att.get("responseStatus") or "").upper().replace("NEEDSACTION", "NEEDS-ACTION")
        if status in ("ACCEPTED", "DECLINED", "TENTATIVE", "NEEDS-ACTION"):
            addr.params["PARTSTAT"] = icalendar.vText(status)
        role = str(att.get("role") or "").upper()
        if role in ("OPT-PARTICIPANT", "OPTIONAL"):
            addr.params["ROLE"] = icalendar.vText("OPT-PARTICIPANT")
        elif role in ("CHAIR", "NON-PARTICIPANT"):
            addr.params["ROLE"] = icalendar.vText(role)
        if event.get('_schedule_agent'):
            addr.params['SCHEDULE-AGENT'] = event['_schedule_agent']
        vevent.add("ATTENDEE", addr, encode=0)


def _write_event_alarms(vevent, event, mute, changed_fields, *, source=None):
    """Preserve opaque provider alarm components unless the intent replaces/mutes them."""
    preserve = not mute and changed_fields is not None and 'reminders' not in changed_fields and source is not None
    if preserve and source is vevent:
        return
    alarms = [copy.deepcopy(alarm) for alarm in source.walk('VALARM')] if preserve else []
    for alarm in list(vevent.walk('VALARM')):
        vevent.subcomponents.remove(alarm)
    if preserve:
        for alarm in alarms:
            vevent.add_component(alarm)
        return
    icalendar = _ical()
    for minutes in ([] if mute else (own_reminders(event.get('reminders_json')) or [])):
        alarm = icalendar.Alarm()
        alarm.add('ACTION', 'DISPLAY')
        alarm.add('DESCRIPTION', str(event.get('title') or ''))
        alarm.add('TRIGGER', timedelta(minutes=-int(minutes)))
        vevent.add_component(alarm)


# ── Yandex CalDAV ───────────────────────────────────────────────────

def _check_yandex_address(url: str) -> None:
    """Credentials stay on the provider's HTTPS origin, not a netloc prefix."""
    try:
        address = urllib.parse.urlsplit(url)
        allowed = (address.scheme == 'https' and address.hostname == 'caldav.yandex.ru'
                   and address.port in (None, 443) and address.username is None and address.password is None)
    except ValueError:
        allowed = False
    if not allowed:
        raise ProviderError('network', 'адрес вне HTTPS caldav.yandex.ru; запрос не отправлен', unsent=True)


class _YandexRedirect(urllib.request.HTTPRedirectHandler):
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_yandex_address(newurl)
        return _redirect_request(req, fp, code, msg, headers, newurl)


class _CalDAVRedirect(urllib.request.HTTPRedirectHandler):
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def __init__(self, check):
        self.check = check

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.check(newurl)
        return _redirect_request(req, fp, code, msg, headers, newurl)


def _redirect_request(req, fp, code, msg, headers, newurl):
    """Same-origin DAV redirects retain the operation, body and conditional headers."""
    if code in (301, 302, 307, 308) and req.get_method() not in ('GET', 'HEAD'):
        return urllib.request.Request(newurl, data=req.data, headers=dict(req.header_items()),
                                      method=req.get_method(), origin_req_host=req.origin_req_host,
                                      unverifiable=True)
    return urllib.request.HTTPRedirectHandler().redirect_request(req, fp, code, msg, headers, newurl)


class CalDAVAdapter:
    """One configured CalDAV origin; principal/home discovery stays in this adapter."""

    provider = PROVIDER_CALDAV

    def __init__(self, login: str, app_password: str, server_url: str, *, account_id: str = '', home_url: str = ''):
        self.login = login.strip()
        self.attendee_addresses = ()  # Principal addresses from authenticated CalDAV discovery, when supplied.
        self._attendee_lookup = None  # One attempt per adapter (one worker pass or work read).
        self.parse_errors: List[str] = []   # resources the last fetch could not parse (surfaced in sync status)
        parsed = urllib.parse.urlsplit(server_url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ProviderError('auth', 'Нужен CalDAV server URL без встроенных учётных данных, query или fragment')
        self.server_url = server_url.rstrip('/') + '/'
        self._origin = (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
        self.account_id = account_id or make_account_id(self.provider, self.login)
        self.credential_key = self.account_id.split(':', 1)[-1]
        self.home = home_url or self.server_url
        self._discovered = bool(home_url)
        self._sent = False   # no write of the current operation may have taken effect yet
        self._check_address(self.home)
        token = base64.b64encode(f"{self.login}:{app_password}".encode("utf-8")).decode("ascii")
        self._auth = f"Basic {token}"

    def _check_address(self, url):
        parsed = urllib.parse.urlsplit(url)
        origin = (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
        if origin != self._origin or parsed.username or parsed.password:
            raise ProviderError('network', 'CalDAV credentials cannot leave the configured server origin', unsent=True)

    def _redirect(self):
        return _CalDAVRedirect(self._check_address)

    def begin_operation(self) -> None:
        """The start of one outgoing operation: only its own writes can leave its outcome unknown."""
        self._sent = False

    def _discover_home(self):
        self.attendee_addresses = self._discover_principal()
        self._discovered = True

    def read_attendee_addresses(self):
        """Read the authenticated principal without changing the configured calendar home."""
        if self._attendee_lookup is None:
            self._attendee_lookup = self._discover_principal(addresses_only=True)
        return self._attendee_lookup

    def _discover_principal(self, *, addresses_only=False):
        body = ('<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                '<d:prop><d:current-user-principal/><c:calendar-home-set/><c:calendar-user-address-set/></d:prop></d:propfind>')
        address = self.server_url
        found_home = followed = False
        home_fallback = addresses_only and self.home.rstrip('/') != address.rstrip('/')
        addresses = ()
        while True:  # depth zero at the configured endpoint, optionally its saved home, then one principal
            try:
                _, _, text = self._request('PROPFIND', address, body, {'Depth': '0', 'Content-Type': 'application/xml; charset=utf-8'})
                root = self._xml(text, 'PROPFIND')
            except ProviderError as exc:
                if not found_home and not addresses_only:
                    raise
                if home_fallback and not followed and exc.kind in ('forbidden', 'not_found', 'unsupported'):
                    address, home_fallback = self.home, False
                    continue
                break  # Addresses are optional once a calendar home is known.
            home = None if addresses_only else root.find('.//c:calendar-home-set/d:href', NS)
            if home is not None and home.text:
                self.home = urllib.parse.urljoin(address, home.text)
                self._check_address(self.home)
                found_home = True
            responses = root.findall('d:response', NS)
            props = []
            if len(responses) == 1 and not self._failed_status(responses[0].findtext('d:status', namespaces=NS)):
                props = [p for stat in responses[0].findall('d:propstat', NS)
                         if not self._failed_status(stat.findtext('d:status', namespaces=NS))
                         for p in stat.findall('d:prop', NS)]
            observed = {calendar_address(node.text) for prop in props
                        for node in prop.findall('c:calendar-user-address-set/d:href', NS)} - {''}
            if observed:
                addresses = tuple(sorted(observed))  # A successful principal set supersedes the earlier endpoint's set.
            if addresses_only:
                principal = next((node.text for prop in props for node in prop.findall('d:current-user-principal/d:href', NS)
                                  if node.text), None)
            else:
                principal = root.findtext('.//d:current-user-principal/d:href', namespaces=NS)
            target = urllib.parse.urljoin(address, principal) if principal else address
            if not followed and target.rstrip('/') != address.rstrip('/'):
                try:
                    self._check_address(target)
                except ProviderError:
                    if not found_home and not addresses_only:
                        raise
                    break
                address, followed = target, True
                continue
            if home_fallback and not followed and not caldav_has_mail_addresses(addresses):
                address, home_fallback = self.home, False
                continue
            break
        return addresses

    # transport
    def _request(self, method: str, url: str, body: Optional[str] = None, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], str]:
        self._check_address(url)
        req = urllib.request.Request(url, data=body.encode("utf-8") if body is not None else None, method=method)
        req.add_header("Authorization", self._auth)
        req.add_header("User-Agent", USER_AGENT)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        sent_before = self._sent
        if method not in ('GET', 'HEAD', 'PROPFIND', 'REPORT'):
            self._sent = True   # a write leaves: until the server refuses it, it may take effect
        try:
            with urllib.request.build_opener(self._redirect()).open(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                self._sent = sent_before   # a refusal applied nothing
            text = ""
            try:
                text = exc.read().decode("utf-8", "replace")
            except Exception:
                pass
            if exc.code == 401:
                raise ProviderError("auth", "CalDAV не принял логин или пароль приложения (401)", 401)
            if exc.code == 403:
                raise ProviderError("forbidden", "CalDAV отказал в доступе (403)", 403)
            if exc.code == 404:
                raise ProviderError("not_found", "ресурс не найден на сервере CalDAV (404)", 404)
            if exc.code == 412:
                raise ProviderError("conflict", "событие изменилось на сервере CalDAV (412)", 412)
            if exc.code in (405, 501):
                raise ProviderError("unsupported", f"метод не поддерживается сервером CalDAV ({exc.code})", exc.code)
            if exc.code in (500, 502, 503, 504, 507):
                raise ProviderError("server", f"сервер CalDAV временно не отвечает ({exc.code})", exc.code)
            raise ProviderError("http", f"HTTP {exc.code} от CalDAV: {text[:200]}", exc.code)
        except urllib.error.URLError as exc:
            if never_connected(exc):
                self._sent = sent_before   # the connection never formed: nothing of this request left
            raise ProviderError("network", f"нет связи с CalDAV: {exc.reason}", unsent=not self._sent)
        except TimeoutError:
            raise ProviderError("network", "таймаут при обращении к CalDAV", unsent=not self._sent)
        except (http.client.HTTPException, OSError) as exc:
            raise ProviderError('network', f'CalDAV connection interrupted: {type(exc).__name__}', unsent=not self._sent) from exc

    @staticmethod
    def _xml(text: str, what: str) -> ET.Element:
        try:
            return ET.fromstring(text)
        except ET.ParseError:
            raise ProviderError("parse", f"не удалось разобрать ответ {what} от CalDAV")

    @staticmethod
    def _failed_status(value):
        parts = (value or '').split()
        return bool(value and not (len(parts) >= 2 and parts[1].startswith('2')))

    # calendars
    def list_calendars(self) -> List[Dict[str, Any]]:
        if not self._discovered:
            self._discover_home()
        body = ('<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:cs="http://calendarserver.org/ns/">'
                '<d:prop><d:displayname/><c:calendar-description/><d:resourcetype/><d:current-user-privilege-set/><cs:getctag/></d:prop></d:propfind>')
        _, _, text = self._request("PROPFIND", self.home, body, {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"})
        root = self._xml(text, "PROPFIND")
        out: List[Dict[str, Any]] = []
        for resp in root.findall("d:response", NS):
            href = (resp.findtext("d:href", default="", namespaces=NS) or "").strip()
            if not href:
                continue
            props = resp.findall("d:propstat/d:prop", NS)
            if not any(p.find("d:resourcetype/c:calendar", NS) is not None for p in props):
                continue
            collection = href.rstrip("/").rsplit("/", 1)[-1] or href
            display, description, ctag, privs_seen, can_write = "", "", "", False, False
            for propstat in resp.findall('d:propstat', NS):
                p = propstat.find('d:prop', NS)
                if p is None:
                    continue
                display = (p.findtext("d:displayname", default="", namespaces=NS) or display).strip()
                description = p.findtext('c:calendar-description', default='', namespaces=NS) or description
                if not (self._failed_status(resp.findtext('d:status', namespaces=NS))
                        or self._failed_status(propstat.findtext('d:status', namespaces=NS))):
                    ctag = (p.findtext("cs:getctag", default="", namespaces=NS) or ctag).strip()
                privs = p.find("d:current-user-privilege-set", NS)
                if privs is not None and len(list(privs)):
                    privs_seen = True
                    can_write = can_write or any(pr.find("d:write", NS) is not None or pr.find("d:write-content", NS) is not None
                                                 for pr in privs.findall("d:privilege", NS))
            # no privilege set from the server = rights unknown: treat as writable and let the server answer 403 honestly
            writable = can_write if privs_seen else True
            full = urllib.parse.urljoin(self.home, href)
            out.append({"id": make_calendar_id(self.provider, self.credential_key, collection), "account_id": self.account_id,
                        "provider": self.provider, "external_id": collection, "href": full, "name": display or collection, 'description': description,
                        "writable": writable, "access_role": "owner" if writable else "reader", "ctag": ctag})
        return out

    def calendar_capabilities(self):
        return {'create': None, 'update': None, 'delete': None, 'sharing': False,
                'event_notifications': 'provider_controlled',
                'note': 'Collection management is server-dependent. Sharing needs the provider website. Existing CalDAV invitations may notify participants on edits or deletion according to server scheduling; send_updates=false cannot guarantee suppression.'}

    @staticmethod
    def _calendar_properties(changes):
        props = []
        if 'name' in changes:
            props.append('<d:displayname>' + escape(str(changes['name'])) + '</d:displayname>')
        if 'description' in changes:
            props.append('<c:calendar-description>' + escape(str(changes['description'])) + '</c:calendar-description>')
        if changes.get('timezone'):
            ical = _ical()
            zone = ical.Timezone.from_tzinfo(get_tz(str(changes['timezone'])))
            calendar = ical.Calendar()
            calendar.add('VERSION', '2.0')
            calendar.add_component(zone)
            props.append('<c:calendar-timezone>' + escape(calendar.to_ical().decode('utf-8')) + '</c:calendar-timezone>')
        return ''.join(props)

    def _check_properties_result(self, status, text):
        if status == 207:
            root = self._xml(text, 'PROPPATCH')
            failures = [node.text for node in root.findall('.//d:status', NS)
                        if node.text and not node.text.split()[1].startswith('2')]
            if failures:
                raise ProviderError('forbidden', 'CalDAV не применил свойства: ' + '; '.join(failures))

    def create_calendar(self, changes):
        if not self._discovered:
            self._discover_home()
        collection = uuid.uuid4().hex
        href = urllib.parse.urljoin(self.home.rstrip('/') + '/', collection + '/')
        body = ('<c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:set><d:prop>'
                + self._calendar_properties(changes) + '</d:prop></d:set></c:mkcalendar>')
        status, _, text = self._request('MKCALENDAR', href, body, {'Content-Type': 'application/xml; charset=utf-8'})
        self._check_properties_result(status, text)
        return {'id': make_calendar_id(self.provider, self.credential_key, collection), 'account_id': self.account_id,
                'provider': self.provider, 'external_id': collection, 'href': href, 'name': changes['name'], 'description': changes.get('description') or '',
                'tz': changes.get('timezone') or '', 'writable': True, 'access_role': 'owner'}

    def update_calendar(self, calendar, changes):
        body = ('<d:propertyupdate xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:set><d:prop>'
                + self._calendar_properties(changes) + '</d:prop></d:set></d:propertyupdate>')
        status, _, text = self._request('PROPPATCH', calendar['href'], body, {'Content-Type': 'application/xml; charset=utf-8'})
        self._check_properties_result(status, text)
        return {**calendar, **({'name': changes['name']} if 'name' in changes else {}),
                **({'description': changes['description']} if 'description' in changes else {}),
                **({'tz': changes['timezone']} if 'timezone' in changes else {})}

    def delete_calendar(self, calendar):
        status, _, text = self._request('DELETE', calendar['href'])
        if status == 207:
            root = self._xml(text, 'DELETE')
            results = [node.text or '' for node in root.findall('.//d:status', NS)]
            if not results or any(len(value.split()) < 2 or not value.split()[1].startswith('2') for value in results):
                raise ProviderError('partial', 'CalDAV не подтвердил удаление всей коллекции; часть ресурсов могла остаться. ' + '; '.join(results))
        return {'deleted': True, 'calendar_id': calendar['id']}

    def calendar_acl(self, calendar):
        raise ProviderError('unsupported', 'Настройка и просмотр доступа: сайт CalDAV-провайдера')

    def share_calendar(self, calendar, sharing):
        raise ProviderError('unsupported', 'Выдача доступа по email: сайт CalDAV-провайдера')

    def unshare_calendar(self, calendar, sharing):
        raise ProviderError('unsupported', 'Отзыв доступа по email: сайт CalDAV-провайдера')

    # events
    def fetch(self, calendar: Dict[str, Any], cursor: str = "", tz=None) -> Tuple[List[Dict[str, Any]], Optional[str], str, List[str]]:
        """Window read (calendar-query). Returns (rows, cursor, cursor_kind, hrefs_seen)."""
        tz = tz or timezone.utc
        start, end = sync_window()
        body = ('<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                '<d:prop><d:getetag/><c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
                f'<c:time-range start="{start:%Y%m%dT%H%M%SZ}" end="{end:%Y%m%dT%H%M%SZ}"/>'
                '</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>')
        _, _, text = self._request("REPORT", calendar["href"], body, {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"})
        root = self._xml(text, "REPORT")
        rows: List[Dict[str, Any]] = []
        hrefs: List[str] = []
        complete_hrefs, incomplete_hrefs = set(), set()
        self.complete_report_hrefs = set()
        self.parse_errors = []
        if root.tag != '{DAV:}multistatus':
            raise ProviderError('parse', 'Calendar REPORT is not a DAV multistatus response')
        for resp in root.findall("d:response", NS):
            href = (resp.findtext("d:href", default="", namespaces=NS) or "").strip()
            full = urllib.parse.urljoin(self.home, href)
            etag, data = "", ""
            if self._failed_status(resp.findtext('d:status', namespaces=NS)):
                self.parse_errors.append('calendar-query has an unsuccessful resource response')
                incomplete_hrefs.add(full)
                continue
            for propstat in resp.findall('d:propstat', NS):
                p = propstat.find('d:prop', NS)
                if p is None or self._failed_status(propstat.findtext('d:status', namespaces=NS)):
                    continue
                etag = (p.findtext("d:getetag", default="", namespaces=NS) or etag).strip()
                data = p.findtext("c:calendar-data", default="", namespaces=NS) or data
            if not data or not href:
                if not href or full.rstrip('/') != calendar['href'].rstrip('/'):
                    self.parse_errors.append('calendar-query response is missing its resource address or calendar-data')
                    incomplete_hrefs.add(full)
                continue
            hrefs.append(full)
            previous_errors = len(self.parse_errors)
            if not etag:
                self.parse_errors.append('calendar-query returned an event without its resource version')
            try:
                decoded = ics_to_rows(data, calendar["id"], full, etag, tz, parse_errors=self.parse_errors, allow_sparse_cancel=True)
                if not decoded:
                    self.parse_errors.append('calendar-query returned no readable event for a resource')
                rows.extend(decoded)
            except (ProviderError, ValueError, TypeError, AttributeError, OverflowError):
                self.parse_errors.append('calendar-query returned an unreadable event resource')
            if len(self.parse_errors) == previous_errors:
                complete_hrefs.add(full)
            else:
                incomplete_hrefs.add(full)
        self.complete_report_hrefs = complete_hrefs - incomplete_hrefs
        # A partial multistatus may be retried even when the server keeps the new ctag.
        return rows, None if self.parse_errors else '', 'window', hrefs

    def get(self, href: str) -> Tuple[str, str]:
        _, headers, text = self._request("GET", href)
        return text, headers.get("etag", "")

    def exists(self, href: str) -> bool:
        try:
            self._request("HEAD", href)
            return True
        except ProviderError as exc:
            if exc.kind == "not_found":
                return False
            raise

    def created_identity(self, calendar: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, str]:
        """The resource a create of this event writes: derived from its UID, so a lost answer stays addressable."""
        uid = str(event.get("uid") or "")
        if not uid:
            raise ProviderError("parse", "у события нет uid")
        return {"external_id": uid, "href": calendar["href"].rstrip("/") + "/" + urllib.parse.quote(uid, safe="") + ".ics"}

    def lookup_created(self, calendar: Dict[str, Any], event: Dict[str, Any]) -> Optional[Dict[str, str]]:
        """Identity and etag of what a create of this event wrote; None when the server confirms there is none."""
        identity = self.created_identity(calendar, event)
        try:
            _, etag = self.get(identity["href"])
        except ProviderError as exc:
            if exc.kind == "not_found":
                return None
            raise
        return {**identity, "etag": etag}

    def _create(self, calendar: Dict[str, Any], event: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        identity = self.created_identity(calendar, event)
        uid, href = identity["external_id"], identity["href"]
        # NONE is safe for a fresh resource. Changing an existing SERVER value
        # to NONE can itself send CANCEL under RFC 6638, so updates preserve it.
        ics = row_to_ics({**event, "raw_payload": "", '_schedule_agent': None if payload.get('send_updates') else 'NONE'}, mute_alarms=bool(payload.get("mute_provider_reminders")),
                         cancelled_slots=payload.get('cancelled_slots'))
        try:
            _, headers, _ = self._request("PUT", href, ics, {"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"})
        except ProviderError as exc:
            if exc.kind == "conflict":
                # A retry after a lost response: the resource already exists — read it back instead of duplicating.
                observed, etag = self.get(href)
                from ops import created_content_matches
                wanted_rows = ics_to_rows(ics, calendar['id'], href, etag, get_tz(event.get('tz') or ''))
                actual_rows = ics_to_rows(observed, calendar['id'], href, etag, get_tz(event.get('tz') or ''))
                matched = len(wanted_rows) == len(actual_rows) == 1 and created_content_matches(wanted_rows[0], actual_rows[0])
                return {"external_id": uid, "href": href, "etag": etag, "existed": True, 'matches': matched, '_native_payload': observed}
            raise
        etag = self._write_version(href, ics, headers)
        return {"external_id": uid, "href": href, "etag": etag, '_native_payload': ics}

    def _write_version(self, href, sent, headers):
        """A follow-up GET is not the PUT receipt: compare the complete body."""
        if headers.get('etag'):
            return headers['etag']
        try:
            observed, etag = self.get(href)
        except ProviderError:
            return ''
        return etag if observed == sent else ''

    def create(self, calendar: Dict[str, Any], event: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._create(calendar, event, payload)

    def update(self, calendar: Dict[str, Any], event: Dict[str, Any], expected_etag: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if event.get("master_id"):
            return self._write_exception(event, payload, expected_etag)
        href = str(event.get("href") or "")
        if not href:
            return self.create(calendar, event, payload)
        if not expected_etag:
            raise ProviderError('conflict', 'нет закреплённого ETag CalDAV; запись не отправлена')
        # A PUT replaces the whole resource. The cached raw text may predate our
        # own last ACK, so preserve unknown fields from the current pinned resource.
        try:
            live_text, live_etag = self.get(href)
            event = {**event, "raw_payload": live_text}
            if live_etag and expected_etag != live_etag:
                raise ProviderError("conflict", "событие изменилось на сервере с момента последней синхронизации")
        except ProviderError as exc:
            if exc.kind != "not_found":
                raise
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if expected_etag:
            headers["If-Match"] = expected_etag
        removed = []
        if 'exdates' in (payload.get('changes') or {}):
            previous = set(filter(None, str(payload.get('previous_exdates') or '').split(',')))
            desired = set(filter(None, str(event.get('exdates') or '').split(',')))
            removed = sorted(previous - desired)
        changed_fields = set(payload['changes']) if isinstance(payload.get('changes'), dict) and not payload.get('_revive_cancelled') else None
        sent = row_to_ics(event, mute_alarms=bool(payload.get("mute_provider_reminders")),
                          removed_exdates=removed, cancelled_slots=payload.get('cancelled_slots'), changed_fields=changed_fields,
                          truncate_before=payload.get('truncate_before'), rsvp=payload.get('_rsvp'))
        _, resp_headers, _ = self._request("PUT", href, sent, headers)
        return {"etag": self._write_version(href, sent, resp_headers), '_native_payload': sent}

    def delete(self, calendar: Dict[str, Any], event: Dict[str, Any], expected_etag: str, payload: Optional[Dict[str, Any]] = None) -> None:
        href = str(event.get("href") or "")
        if not href:
            return
        if not expected_etag:
            raise ProviderError('conflict', 'нет закреплённого ETag CalDAV; удаление не отправлено')
        self._request("DELETE", href, None, {"If-Match": expected_etag})

    def read_current(self, calendar, event, payload=None):
        href = event.get('master_href') if event.get('master_id') else event.get('href')
        if not href:
            raise ProviderError('not_found', 'у события нет адреса провайдера', 404)
        text, etag = self.get(href)
        rows = ics_to_rows(text, calendar['id'], href, etag, get_tz(event.get('master_tz') or event.get('tz') or ''))
        key = event.get('recurrence_id') or ''
        row = next((r for r in rows if r.get('recurrence_id', '') == key), None)
        excluded = False
        if row is None and key:
            master = next((r for r in rows if not r.get('recurrence_id')), None)
            if master and has_recurrence(master):
                from ops import _expand_master, excluded_slots
                start = parse_stored(key)
                excluded = key in excluded_slots(master)
                exceptions = [{**r, 'id': r['recurrence_id']} for r in rows if r.get('recurrence_id')]
                candidate = {**master, 'id': 'provider-master', **({'exdates': ''} if excluded else {})}
                expanded = _expand_master(candidate, start,
                                          start + timedelta(days=2), exceptions, strict=True)
                row = next((r for r in expanded if r.get('occurrence_start_utc') == key), None)
                if row:
                    row = {**row, 'rrule': '', 'rdates': '', 'exdates': '', 'recurrence_id': key, 'raw_payload': ''}
                    if excluded:
                        row['status'] = 'cancelled'
        return {'event': row, 'etag': etag, **({'excluded_occurrence': True} if excluded and row else {})}

    def respond(self, calendar: Dict[str, Any], event: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        """RSVP the CalDAV way: rewrite our own ATTENDEE PARTSTAT in the resource. Whether Yandex notifies the organizer
        from that is the server's business (probe on a test calendar); we do not claim a sent reply."""
        response = str(payload.get("response") or event.get("my_response") or "").lower()
        mapping = {"accepted": "accepted", "declined": "declined", "tentative": "tentative"}
        if response not in mapping:
            raise ProviderError("unsupported", "response: accepted | declined | tentative")
        current = self.read_current(calendar, event, payload)
        expected = payload.get('_expected_etag') or event.get('master_etag') or event.get('etag') or ''
        if not current['event'] or current.get('excluded_occurrence') or not expected or current['etag'] != expected:
            raise ProviderError('conflict', 'приглашение изменилось на сервере', 412)
        attendees = json.loads(current['event'].get('attendees_json') or '[]')
        me = self.login.lower()
        hit = False
        for att in attendees:
            if str(att.get("email") or "").lower() == me:
                att["status"] = response
                hit = True
        if not hit:
            raise ProviderError("unsupported", "среди участников события нет этого аккаунта — ответить нечем")
        observed_attendees = json.dumps(attendees, ensure_ascii=False)
        return {**self.update(calendar, {**event, **current['event'], 'master_id': event.get('master_id') or '',
                                        'attendees_json': observed_attendees}, expected,
                              {**payload, 'changes': {'my_response': response}, '_rsvp': {'email': self.login, 'response': response}}),
                '_rsvp_attendees': observed_attendees}

    def _write_exception(self, event: Dict[str, Any], payload: Dict[str, Any], expected_etag: str = '') -> Dict[str, Any]:
        """One changed/cancelled date of a series lives INSIDE the master's .ics: cancelled → EXDATE on the master,
        changed → a VEVENT with RECURRENCE-ID next to it. The whole resource is PUT back under If-Match."""
        href = str(event.get("master_href") or event.get("href") or "")
        if not href:
            raise ProviderError("retry", "серия ещё не записана на сервер — исключение подождёт её")
        text, etag = self.get(href)
        cached = str(expected_etag or event.get("master_etag") or "")
        if not cached or not etag:
            raise ProviderError('conflict', 'нет закреплённого ETag серии; запись не отправлена')
        if cached and etag and cached != etag:
            raise ProviderError("conflict", "серия изменилась на сервере с момента последней синхронизации")
        icalendar = _ical()
        try:
            cal = icalendar.Calendar.from_ical(text)
        except Exception as exc:
            raise ProviderError("parse", f"не удалось разобрать серию с сервера: {exc}")
        master = next((c for c in cal.walk("VEVENT") if c.get("RECURRENCE-ID") is None), None)
        if master is None:
            raise ProviderError("parse", "в ресурсе нет мастер-события серии")
        rec = parse_stored(event.get("recurrence_id"))
        if rec is None:
            raise ProviderError("parse", "у исключения нет даты вхождения")
        tz = get_tz(event.get("master_tz") or event.get("tz") or "")
        master_start = master.decoded('DTSTART')
        slot_tz = getattr(master_start, 'tzinfo', None) or tz
        rec_local = rec.astimezone(slot_tz)
        slot_date = isinstance(master_start, date) and not isinstance(master_start, datetime)
        slot_floating = _floating_start(master)
        new_key = iso_utc(rec)
        prev = parse_stored(payload.get("previous_recurrence_id"))
        old_key = iso_utc(prev) if prev is not None else new_key
        alarm_source = master
        temporal_source = None
        changed_fields = set(payload['changes']) if isinstance(payload.get('changes'), dict) and not payload.get('_revive_cancelled') else None
        for comp in list(cal.walk("VEVENT")):
            rid = comp.decoded("RECURRENCE-ID", None)
            if rid is None:
                continue
            key = _as_utc(rid, slot_tz)[0]
            if key == old_key:
                alarm_source = comp
                temporal_source = comp
                cal.subcomponents.remove(comp)
            elif key == new_key:
                raise ProviderError('conflict', 'у новой даты уже есть отдельное исключение CalDAV; запись не отправлена')
        if str(event.get("status") or "") == "cancelled":
            if prev is None:
                self._set_exception_exdates(master, slot_tz, slot_date, slot_floating, add=new_key)
        else:
            # The predecessor master PUT already wrote the final EXDATE set for a move.
            # An old RECURRENCE-ID may now be another date's authoritative exclusion.
            if prev is None:
                self._set_exception_exdates(master, slot_tz, slot_date, slot_floating, remove=new_key)
            retained = ''
            if temporal_source is not None:
                retained_calendar = icalendar.Calendar()
                retained_event = copy.deepcopy(temporal_source)
                retained_event.pop('RECURRENCE-ID', None)
                retained_calendar.add_component(retained_event)
                retained = retained_calendar.to_ical().decode('utf-8')
            status = (event_status(alarm_source.get('STATUS')) if changed_fields is not None and 'status' not in changed_fields
                      else event_status(event.get('status')))
            exc_cal = icalendar.Calendar.from_ical(row_to_ics({**event, "raw_payload": retained, "rrule": "", "exdates": "", "rdates": "", 'status': status, "uid": str(master.get("UID") or event.get("uid") or "")},
                                                              mute_alarms=bool(payload.get("mute_provider_reminders")),
                                                              changed_fields=changed_fields, rsvp=payload.get('_rsvp')))
            vevent = next(c for c in exc_cal.walk("VEVENT"))
            _write_event_people(vevent, event, changed_fields, source=alarm_source, rsvp=payload.get('_rsvp'))
            _write_event_alarms(vevent, event, bool(payload.get('mute_provider_reminders')), changed_fields, source=alarm_source)
            vevent.add("RECURRENCE-ID", rec_local.date() if slot_date else rec_local.replace(tzinfo=None) if slot_floating else rec_local)
            cal.add_component(vevent)
        if hasattr(cal, "add_missing_timezones"):
            try:
                cal.add_missing_timezones()
            except Exception:
                pass
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        headers["If-Match"] = cached
        sent = cal.to_ical().decode("utf-8")
        pin_input = payload.get('_pin_caldav_rekey_input')
        if old_key != new_key and pin_input is not None and not pin_input(text):
            raise ProviderError('retry', 'попытка переноса больше не владеет записью; PUT не отправлен', unsent=True)
        _, resp_headers, _ = self._request("PUT", href, sent, headers)
        new_etag = self._write_version(href, sent, resp_headers)
        return {"etag": new_etag, "external_id": str(event.get("uid") or ""), "href": href, "master_etag": new_etag, '_native_payload': sent}

    @staticmethod
    def _set_exception_exdates(master, zone, is_date, floating, *, add='', remove=''):
        existing = master.get('EXDATE')
        old = set(_dt_list(existing, zone)) if existing is not None else set()
        desired = (old - {remove}) | ({add} if add else set())
        if desired == old:
            return
        master.pop('EXDATE', None)
        if desired:
            dates = [parse_stored(d).astimezone(zone) for d in sorted(desired)]
            master.add('EXDATE', [d.date() if is_date else d.replace(tzinfo=None) if floating else d for d in dates])
            if is_date:
                master['EXDATE'].params['VALUE'] = 'DATE'


class YandexAdapter(CalDAVAdapter):
    """The Yandex preset preserves established account ids and the HTTPS origin."""
    provider = PROVIDER_YANDEX

    def __init__(self, login: str, app_password: str):
        home = f"{YANDEX_BASE}/calendars/{urllib.parse.quote(login.strip(), safe='')}/"
        super().__init__(login, app_password, YANDEX_BASE, account_id=make_account_id(PROVIDER_YANDEX, login.strip()), home_url=home)

    def _check_address(self, url):
        _check_yandex_address(url)

    def _redirect(self):
        return _YandexRedirect()
