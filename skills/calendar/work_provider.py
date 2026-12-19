"""Addressed provider observations; never reconcile or write Calendar state here."""
from datetime import timedelta
from urllib.parse import urlsplit

import ops
import work_google
from credentials import load_tokens
from model import (CALDAV_PROVIDERS, PROVIDER_GOOGLE, SECRET_KEYS, caldav_can_exclude_attendance, caldav_partstat,
                   calendar_time, civil_in_basis, event_field_value, event_time_kind, get_tz, has_recurrence, iso_utc)
from providers import ProviderError, Providers, ics_to_rows
from work_source import Unavailable, _opens, _response


def _caldav_rows(adapter, cal, base, zone):
    href = base.get('href')
    if not href or not cal['href'] or not base.get('uid'):
        raise ProviderError('parse', 'The selected CalDAV event has no exact resource address')
    if not urlsplit(href).path.startswith(urlsplit(cal['href']).path.rstrip('/') + '/'):
        raise ProviderError('parse', 'The selected resource is outside its CalDAV calendar')
    text, etag = adapter.get(href)
    warnings = []
    rows = ics_to_rows(text, cal['id'], href, etag, zone, parse_errors=warnings,
                       allow_sparse_cancel=True, allow_sparse_master=True)
    if warnings or not rows or any(row['uid'] != base['uid'] for row in rows):
        raise ProviderError('parse', 'CalDAV did not confirm the selected resource UID and contents')
    return rows


def _caldav_subject(rows, probe, zone):
    master = next((row for row in rows if not row['recurrence_id']), None)
    if not master:
        raise ProviderError('parse', 'CalDAV did not return the selected event or series')
    if master['status'] == 'cancelled':
        return master, None
    if not probe.slot:
        if len(rows) != 1 or has_recurrence(master):
            raise ProviderError('parse', 'The selected standalone CalDAV event changed shape')
        return master, None
    base = {**_confirmed_clock(master, probe.master), 'id': 'observed'}
    slots = {}
    for row in rows:
        if not row['recurrence_id']:
            continue
        slot = civil_in_basis(row, base)['recurrence_id']
        if slot in slots:
            raise ProviderError('parse', 'CalDAV returned two records for one slot')
        slots[slot] = row
    if probe.slot in ops.excluded_slots(base):
        return {'status': 'cancelled'}, None
    if probe.slot in slots:
        return slots[probe.slot], master
    start = ops.series_slot_time(base, probe.slot, zone)
    if start and has_recurrence(base):
        edge = timedelta(seconds=1)
        for row in ops.expand([base], start - edge, start + edge, lambda _: [], owner_tz=zone, strict=True):
            if row['occurrence_start_utc'] == probe.slot:
                return row, None
    raise ProviderError('parse', 'CalDAV could not verify the original recurrence slot')


def _confirmed_clock(incoming, cached):
    row = civil_in_basis(incoming, cached)
    # EXDATE and overrides can cancel or move a single date; neither reassigns slot identities.
    if (not has_recurrence(row) or event_time_kind(row) != event_time_kind(cached)
            or get_tz(row.get('tz') or '') != get_tz(cached.get('tz') or '')
            or any(event_field_value(row, field) != event_field_value(cached, field)
                   for field in ('start_utc', 'rrule', 'rdates'))):
        raise Unavailable('Calendar series changed at the provider; waiting for ordinary sync to identify its dates')
    return row


def _caldav_adapter(resolver, account):
    adapter = resolver.adapter_for(account['id'])
    if adapter is None or adapter.login.casefold() != account['login'].casefold():
        raise ProviderError('auth', 'The selected CalDAV account is unavailable')
    saved = resolver.saved_accounts.get(account['id'])

    def unchanged():
        live = load_tokens(resolver.state_dir, str(resolver.secrets.get('CALENDAR_TOKEN_KEY') or ''), create_key=False)
        if live.get(account['id']) != saved:
            raise ProviderError('auth', 'The selected CalDAV account changed during verification')

    return adapter, unchanged


def _confirmed_response(current, master, login, addresses, prior):
    response = _response(current, login, master, addresses=addresses, verify=True)
    if (response == 'declined' and master and login and not caldav_can_exclude_attendance(current, login, addresses)
            and not caldav_partstat(current, login, addresses)):
        raise Unavailable('The selected date may address an attendee alias; verify before inheriting the series decline')
    if (prior == 'declined' and not response and (not login
            or any(not caldav_can_exclude_attendance(row, login, addresses) for row in (current, master) if row))):
        raise Unavailable('The provider did not confirm a change to the declined invitation')
    return response


def confirm(api, requests, timing):
    """Return positively withdrawn keys. A failed read never confirms a cancellation."""
    settings, state_dir = api.get_settings(list(SECRET_KEYS)) or {}, api.get_state_dir()
    google = dav = None
    readers, resources, google_series, withdrawn = {}, {}, {}, set()
    discovered_addresses = {}
    for key, probe in requests.items():
        cal, account, event = probe.calendar, probe.account, probe.event
        aid, login, master, addresses = account['id'], '', None, ()
        zone = get_tz(probe.owner_zone)
        if cal['provider'] == PROVIDER_GOOGLE:
            if aid not in readers:
                google = google or work_google.resolver(settings, state_dir)
                readers[aid] = work_google._adapter(google, aid)
            adapter, guard = readers[aid]
            guard()
            # An ordinary override addresses a date of this generator even when it
            # has an exact provider ID. A separately received date owns its ID.
            if probe.master and probe.slot and not (event.get('kept_master') and event.get('external_id')):
                resource = cal['id'], probe.master['external_id']
                if resource not in google_series:
                    observed = adapter.read_work_master(cal, probe.master)
                    google_series[resource] = (observed if observed['status'] == 'cancelled'
                                               else _confirmed_clock(observed, probe.master))
                series = google_series[resource]
            else:
                series = None
            current = (series if series and series['status'] == 'cancelled' else
                       adapter.read_work_candidate(cal, event, probe.master, probe.slot))
        elif cal['provider'] in CALDAV_PROVIDERS:
            if aid not in readers:
                dav = dav or Providers(settings, state_dir, read_only_vault=True)
                readers[aid] = _caldav_adapter(dav, account)
            adapter, guard = readers[aid]
            guard()
            base = probe.master or event
            resource = cal['id'], base['href'], base['uid']
            if resource not in resources:
                resources[resource] = _caldav_rows(adapter, cal, base, zone)
            current, master = _caldav_subject(resources[resource], probe, zone)
            login = account['login'].casefold()
            addresses = discovered_addresses.get(aid, getattr(adapter, 'attendee_addresses', ()))
        else:
            raise ProviderError('unsupported', 'The selected provider cannot verify work windows')
        guard()
        if current['status'] == 'cancelled':
            withdrawn.add(key)
            continue
        try:
            response = _confirmed_response(current, master, login, addresses, probe.response)
        except Unavailable:
            if not login or aid in discovered_addresses:
                raise
            # Legacy and Yandex connections can already know their home without
            # knowing the principal's aliases. Probe only when attendance is unclear.
            addresses = discovered_addresses[aid] = adapter.read_attendee_addresses() or addresses
            guard()
            response = _confirmed_response(current, master, login, addresses, probe.response)
        if response == 'declined':
            withdrawn.add(key)
            continue
        actual = (ops._parse_occurrence_key(current['start_utc']) if current.get('display_occurrence_start_utc')
                  else calendar_time(current, current['start_utc'], zone))
        if (actual is None or iso_utc(actual) != probe.start or
                iso_utc(_opens(actual, timing, actual.astimezone(zone).date() if current['all_day'] else None)) != probe.opens):
            raise ProviderError('parse', 'The provider reports a different time; waiting for ordinary sync')
    return withdrawn
