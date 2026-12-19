"""CalDAV work windows and ordinary sync through a socket-free synthetic DAV origin."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

SKILL = str(Path(__file__).resolve().parents[1])
if SKILL not in sys.path:
    sys.path.insert(0, SKILL)
import ops
import providers
from credentials import _mutate_tokens, load_tokens
from model import DEFAULT_LOCAL_CALENDAR_ID, iso_utc, parse_stored
import reminders
from scripts import worker
from store import Store
import work_provider
import work_source

UTC = timezone.utc
NOW = datetime(2031, 5, 5, 8, tzinfo=UTC)
SITE = 'https://calendar.example.test'
LOGIN = 'owner@example.test'
ALIAS = 'member@example.test'


def attendee(email, state):
    return f'ATTENDEE;PARTSTAT={state}:mailto:{email}'


def component(*props, uid='synthetic'):
    return '\r\n'.join(['BEGIN:VEVENT', f'UID:{uid}', 'DTSTAMP:20310501T080000Z', *props, 'END:VEVENT', ''])


def wire(*components):
    return 'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Synthetic Calendar//EN\r\n' + ''.join(components) + 'END:VCALENDAR\r\n'


def multistatus(*props):
    return '<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:S="http://calendarserver.org/ns/">' + ''.join(props) + '</D:multistatus>'


def response(url, props, status='200 OK'):
    return (f'<D:response><D:href>{url}</D:href><D:propstat><D:prop>{props}</D:prop>'
            f'<D:status>HTTP/1.1 {status}</D:status></D:propstat></D:response>')


def addresses(email=ALIAS):
    return f'<C:calendar-user-address-set><D:href>MAILTO:{email.upper()}</D:href></C:calendar-user-address-set>'


def principal(href='/p/me'):
    return f'<D:current-user-principal><D:href>{href}</D:href></D:current-user-principal>'


@pytest.fixture
def dav(tmp_path, monkeypatch):
    store = Store(str(tmp_path))
    store.set_setting('timezone', 'UTC')
    for module in (providers, worker, work_source):
        monkeypatch.setattr(module, 'now_utc', lambda: NOW)
    site = SITE
    aid = 'caldav:synthetic'
    cid = 'caldav:synthetic:team'
    server, home = site + '/dav/', site + '/home/'
    href = home + 'team/'
    entry = {'provider': 'caldav', 'login': LOGIN, 'password': 'fake', 'server_url': server, 'home_url': home}
    _mutate_tokens(store.state_dir, '', lambda vault: vault.update({aid: entry}) or True)
    store.upsert_account({'id': aid, 'provider': 'caldav', 'login': LOGIN})
    store.upsert_calendar({'id': cid, 'account_id': aid, 'provider': 'caldav', 'href': href, 'external_id': 'team'})
    state = SimpleNamespace(tag='v1', text='', calls=[], discovery={server: principal(), site+'/p/me': addresses()})

    def transport(adapter, method, url, body=None, headers=None):
        adapter._check_address(url)
        state.calls.append((method, url))
        if method == 'PROPFIND' and headers['Depth'] == '1':
            assert url == home
            props = f'<D:resourcetype><C:calendar/></D:resourcetype><S:getctag>{state.tag}</S:getctag>'
            return 207, {}, multistatus(response(href, props))
        if method == 'PROPFIND':
            assert headers['Depth'] == '0' and 'calendar-user-address-set' in body
            answer = state.discovery[url]
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, tuple):
                return 207, {}, multistatus(response(url, *answer))
            return 207, {}, multistatus(response(url, answer))
        if method == 'REPORT':
            assert url == href
            props = f'<D:getetag>{state.tag}</D:getetag><C:calendar-data>{escape(state.text)}</C:calendar-data>'
            return 207, {}, multistatus(response(href+'event.ics', props))
        assert (method, url) == ('GET', href+'event.ics')
        return 200, {'etag': state.tag}, state.text

    monkeypatch.setattr(providers.CalDAVAdapter, '_request', transport)
    api = SimpleNamespace(get_settings=lambda _: {}, get_state_dir=lambda: store.state_dir)
    def sync():
        resolver = providers.Providers({}, store.state_dir, read_only_vault=True)
        return worker.sync_account(store, resolver, store.get_account(aid), UTC)

    def read(**args):
        return json.loads(work_source.cal_work(store.state_dir, **args,
                                              confirm=lambda checks, timing: work_provider.confirm(api, checks, timing)))

    return SimpleNamespace(store=store, aid=aid, cid=cid, server=server, home=home, href=href, entry=entry,
                           state=state, sync=sync, read=read)


def test_report_keeps_sparse_cancellation_and_moves_the_other_slot(dav):
    master = component('DTSTART:20310505T083000Z', 'RRULE:FREQ=DAILY;COUNT=3')
    first = component('RECURRENCE-ID:20310505T083000Z', 'DTSTART:20310505T103000Z', 'SUMMARY:Keep the observed content')
    dav.state.text = wire(master, first)
    assert not dav.sync().get('parse_errors')
    root = dav.store.find_by_external(dav.cid, uid='synthetic')
    prior, = dav.store.exceptions_for(root['id'])
    selection = dav.read(action='preview', series_ids=[root['id']], minutes_before=1500)['arguments']
    previous = {item['not_after']: item['key'] for item in dav.read(**selection)['windows']}
    dav.state.tag = 'v2'
    cancel = component('RECURRENCE-ID:20310505T083000Z', 'STATUS:CANCELLED')
    moved = component('RECURRENCE-ID:20310506T083000Z', 'DTSTART:20310506T082000Z')
    dav.state.text = wire(master, cancel, moved)
    result = dav.sync()
    assert not result.get('parse_errors'), result
    assert dav.store.get_sync_state(dav.cid)['cursor'] == 'v2'
    saved = dav.store.get_event(prior['id'])
    assert (saved['status'], saved['title'], saved['start_utc']) == ('cancelled', prior['title'], prior['start_utc'])
    windows = {item['not_after']: item['key'] for item in dav.read(**selection)['windows']}
    assert '2031-05-05T10:30:00Z' not in windows
    assert windows['2031-05-06T08:20:00Z'] == previous['2031-05-06T08:30:00Z']
    before = list(dav.state.calls)
    dav.sync()
    assert dav.state.calls == [*before, ('PROPFIND', dav.home)]  # unchanged ctag: no second REPORT


@pytest.mark.parametrize('remote_is_source', [True, False])
def test_linked_sparse_cancel_is_material_once(dav, monkeypatch, remote_is_source):
    master = component('DTSTART:20310505T083000Z', 'RRULE:FREQ=DAILY;COUNT=3')
    first = component('RECURRENCE-ID:20310505T083000Z', 'DTSTART:20310505T103000Z', 'SUMMARY:Preserved content')
    second = component('RECURRENCE-ID:20310506T083000Z', 'DTSTART:20310506T093000Z')
    dav.state.text = wire(master, first, second)
    assert dav.sync()['status'] == 'ok'
    root = dav.store.find_by_external(dav.cid, uid='synthetic')
    first, second = sorted(dav.store.exceptions_for(root['id']), key=lambda row: row['recurrence_id'])
    ids = [root['id'], first['id'], second['id']]
    link = {'link_group_id': 'series-link', 'is_primary': int(remote_is_source)}
    for event_id in ids:
        dav.store.update_event(event_id, link)
    local = dav.store.insert_event({
        **{key: root[key] for key in ('start_utc', 'end_utc', 'rrule', 'tz', 'time_kind')},
        'calendar_id': DEFAULT_LOCAL_CALENDAR_ID, 'link_group_id': 'series-link', 'is_primary': int(not remote_is_source),
    })
    address = f'{local["id"]}@{first["recurrence_id"]}'
    deletes = []
    stage_delete = ops._stage_delete_event

    def observe_delete(store, event_id, **kwargs):
        if kwargs.get('from_source'):
            deletes.append(event_id)
        return stage_delete(store, event_id, **kwargs)

    monkeypatch.setattr(ops, '_stage_delete_event', observe_delete)
    cancel = component('RECURRENCE-ID:20310505T083000Z', 'STATUS:CANCELLED')
    dav.state.tag, dav.state.text = 'v2', wire(master, cancel, component(
        'RECURRENCE-ID:20310506T083000Z', 'DTSTART:20310506T093000Z'))
    result = dav.sync()
    assert result['status'] == 'ok' and not result.get('parse_errors'), result
    saved = dav.store.get_event(first['id'])
    assert (saved['status'], saved['title'], saved['start_utc']) == ('cancelled', first['title'], first['start_utc'])
    if remote_is_source:
        assert deletes == [address]
        local_cancel, = dav.store.exceptions_for(local['id'])
        assert (local_cancel['recurrence_id'], local_cancel['status']) == (first['recurrence_id'], 'cancelled')
    else:
        assert deletes == []
        assert dav.store.exceptions_for(local['id']) == []
        assert [dav.store.get_event(event_id)['link_state'] for event_id in ids[:2]] == ['diverged', 'diverged']
        # Model a follower already reconciled with this cancellation, before the next provider readback.
        for event_id in ids[:2]:
            dav.store.update_event(event_id, {'link_state': 'following'})

    dav.state.tag, dav.state.text = 'v3', wire(master, cancel, component(
        'RECURRENCE-ID:20310506T083000Z', 'DTSTART:20310506T093000Z', attendee('guest@example.test', 'ACCEPTED')))
    result = dav.sync()
    assert result['status'] == 'ok' and not result.get('parse_errors'), result
    assert dav.store.get_sync_state(dav.cid)['cursor'] == 'v3'
    second_now = dav.store.get_event(second['id'])
    assert json.loads(second_now['attendees_json'])[0]['status'] == 'accepted'
    saved = dav.store.get_event(first['id'])
    assert (saved['etag'], saved['status'], saved['title'], saved['start_utc']) == ('v3', 'cancelled', first['title'], first['start_utc'])
    assert deletes == ([address] if remote_is_source else [])
    assert [dav.store.get_event(event_id)['link_state'] for event_id in ids[:2]] == ['following', 'following']


def test_new_sparse_slot_is_hidden_but_an_actual_parse_gap_keeps_prior_resource(dav):
    recurring = component('DTSTART;VALUE=DATE:20310505', 'RRULE:FREQ=DAILY;COUNT=3')
    sparse = component('RECURRENCE-ID;VALUE=DATE:20310506', 'STATUS:CANCELLED')
    dav.state.text = wire(recurring, sparse)
    result = dav.sync()
    assert not result.get('parse_errors')
    root = dav.store.find_by_external(dav.cid, uid='synthetic')
    saved, = dav.store.exceptions_for(root['id'])
    assert saved['status'] == 'cancelled' and saved['recurrence_id'] == '2031-05-06T00:00:00+00:00'
    assert saved['all_day'] and saved['start_utc'] == saved['recurrence_id']
    args = dav.read(action='preview', series_ids=[root['id']], minutes_before=1440)['arguments']
    assert [w['not_after'] for w in dav.read(**args)['windows']] == ['2031-05-07T00:00:00Z']
    broken = (wire(recurring, component('RECURRENCE-ID;VALUE=DATE:20310506', 'STATUS:CONFIRMED')),
              wire(component('RECURRENCE-ID;VALUE=DATE:broken', 'STATUS:CANCELLED')))
    for text in broken:
        dav.state.tag, dav.state.text = 'v2', text
        assert dav.sync().get('parse_errors') and dav.store.get_sync_state(dav.cid)['cursor'] == ''
        assert not dav.store.get_event(root['id'])['deleted_at']
        assert dav.store.get_event(saved['id'])['status'] == 'cancelled'


def test_override_alias_wins_before_master_decline(dav):
    base = component('DTSTART:20310505T082000Z', 'RRULE:FREQ=DAILY;COUNT=2', attendee(LOGIN, 'DECLINED'))
    def override(*people):
        return component('RECURRENCE-ID:20310505T082000Z', 'DTSTART:20310505T083000Z', *people)
    dav.state.text = wire(base, override(attendee(ALIAS, 'ACCEPTED')))
    assert not dav.sync().get('parse_errors')
    root = dav.store.find_by_external(dav.cid, uid='synthetic')
    args = dav.read(action='preview', event_id=f'{root["id"]}@2031-05-05T08:20:00+00:00', minutes_before=60)['arguments']
    dav.state.calls.clear()
    accepted = dav.read(**args)
    assert [w['not_after'] for w in accepted['windows']] == ['2031-05-05T08:30:00Z']
    assert [method for method, _ in dav.state.calls] == ['GET', 'PROPFIND', 'PROPFIND']
    dav.state.text = wire(base, override())
    dav.state.calls.clear()
    refused = dav.read(**args)
    assert refused['state'] == 'ended' and refused['windows'] == []
    assert [method for method, _ in dav.state.calls] == ['GET']


def test_matched_login_does_not_hide_a_conflicting_alias(dav):
    own_response = attendee(LOGIN, 'ACCEPTED')
    dav.state.text = wire(component('DTSTART:20310505T082000Z', own_response))
    assert dav.sync()['status'] == 'ok'
    row = dav.store.find_by_external(dav.cid, uid='synthetic')
    args = dav.read(action='preview', event_id=row['id'], minutes_before=30)['arguments']
    dav.state.calls.clear()
    assert dav.read(**args)['windows']
    assert dav.state.calls == [('GET', dav.href + 'event.ics')]
    dav.state.text = wire(component('DTSTART:20310505T082000Z', own_response, attendee(ALIAS, 'DECLINED')))
    result = dav.read(**args)
    assert result['state'] == 'unavailable' and 'rebind' not in result
    assert [method for method, _ in dav.state.calls] == ['GET', 'GET', 'PROPFIND', 'PROPFIND']


def test_ordinary_reminders_follow_authenticated_alias_and_do_not_poll_on_unchanged_ctag(dav):
    dav.store.set_setting(reminders.MODE_KEY, {dav.cid: True})
    def record(*props):
        return wire(component('DTSTART:20310505T082000Z', *props,
                              'BEGIN:VALARM', 'TRIGGER:-PT15M', 'ACTION:DISPLAY', 'DESCRIPTION:Synthetic', 'END:VALARM'))
    def plan():
        return reminders.plan(dav.store, lambda lo, hi: ops.expand_window(dav.store, lo, hi, owner_tz=UTC), now=NOW)
    dav.state.text = record(attendee(ALIAS, 'DECLINED'))
    assert dav.sync()['status'] == 'ok'
    row = dav.store.find_by_external(dav.cid, uid='synthetic')
    assert row['my_response'] == 'declined'
    assert plan() == 0
    assert [method for method, _ in dav.state.calls] == ['PROPFIND', 'REPORT', 'PROPFIND', 'PROPFIND']
    dav.state.calls.clear()
    dav.sync()
    assert dav.state.calls == [('PROPFIND', dav.home)]
    for tag, people, expected in [('v2', (attendee(ALIAS, 'ACCEPTED'),), 'accepted'),
                                  ('v3', (attendee(ALIAS, 'DECLINED'),), 'declined'),
                                  ('v4', (attendee('other@example.test', 'ACCEPTED'),), '')]:
        dav.state.tag, dav.state.text = tag, record(*people)
        assert dav.sync()['status'] == 'ok'
        observed = dav.store.get_event(row['id'])
        assert observed['my_response'] == expected
        plan()
        with dav.store._conn() as conn:
            pending = list(conn.execute("SELECT fire_at_utc FROM reminders WHERE state='scheduled'"))
        assert [parse_stored(item['fire_at_utc']) for item in pending] == ([] if expected == 'declined' else [NOW+timedelta(minutes=5)])
    assert load_tokens(dav.store.state_dir, '', create_key=False) == {dav.aid: dav.entry}


def test_ordinary_sync_preserves_a_decline_until_attendee_alias_is_resolved(dav):
    dav.store.set_setting(reminders.MODE_KEY, {dav.cid: True})
    target = SITE + '/p/me'

    def sync(tag, *people):
        dav.state.tag = tag
        dav.state.text = wire(component('DTSTART:20310505T082000Z', *people,
                                        'BEGIN:VALARM', 'TRIGGER:-PT15M', 'ACTION:DISPLAY', 'DESCRIPTION:Synthetic', 'END:VALARM'))
        assert dav.sync()['status'] == 'ok'
        row = dav.store.find_by_external(dav.cid, uid='synthetic')
        reminders.plan(dav.store, lambda lo, hi: ops.expand_window(dav.store, lo, hi, owner_tz=UTC), now=NOW)
        with dav.store._conn() as conn:
            scheduled = [parse_stored(r['fire_at_utc']) for r in conn.execute("SELECT fire_at_utc FROM reminders WHERE state='scheduled'")]
        return row['my_response'], scheduled

    assert sync('v1', attendee(LOGIN, 'DECLINED')) == ('declined', [])
    unavailable = ops.ProviderError('forbidden', 'fixture 403', 403)
    dav.state.discovery[target] = unavailable
    mixed = (attendee(LOGIN, 'ACCEPTED'), attendee(ALIAS, 'DECLINED'))
    dav.state.calls.clear()
    assert sync('v2', *mixed) == ('declined', [])
    assert dav.state.calls == [('PROPFIND', dav.home), ('REPORT', dav.href), ('PROPFIND', dav.server), ('PROPFIND', target)]
    dav.state.discovery[target] = addresses()
    assert sync('v3', *mixed) == ('declined', [])  # both aliases verified; contradictory responses remain unresolved
    dav.state.discovery[target] = addresses('different-owner-alias@example.test')
    assert sync('v4', *mixed) == ('accepted', [NOW + timedelta(minutes=5)])
    dav.state.discovery[target] = unavailable
    assert sync('v5', attendee(LOGIN, 'DECLINED'), attendee(ALIAS, 'ACCEPTED')) == ('declined', [])


def test_owner_organizer_with_a_declining_guest_still_has_a_work_window(dav):
    dav.state.discovery[SITE + '/p/me'] = ops.ProviderError('forbidden', 'fixture 403', 403)
    dav.state.text = wire(component('DTSTART:20310505T082000Z', f'ORGANIZER:mailto:{LOGIN}',
                                    attendee(LOGIN, 'ACCEPTED'), attendee(ALIAS, 'DECLINED')))
    dav.store.set_setting(reminders.MODE_KEY, {dav.cid: True})
    assert dav.sync()['status'] == 'ok'
    row = dav.store.find_by_external(dav.cid, uid='synthetic')
    assert row['my_response'] == 'accepted'
    assert dav.state.calls == [('PROPFIND', dav.home), ('REPORT', dav.href)]
    args = dav.read(action='preview', event_id=row['id'], minutes_before=30)['arguments']
    dav.state.calls.clear()
    assert [window['not_after'] for window in dav.read(**args)['windows']] == ['2031-05-05T08:20:00Z']
    assert dav.state.calls == [('GET', dav.href + 'event.ics')]


@pytest.mark.parametrize('baseline', ['root_missing', 'root_no_props', 'root_forbidden', 'root_auth', 'principal_denied',
                                     'principal_outside', 'principal_wins', 'principal_uri', 'failed_prop'])
def test_address_discovery_preserves_only_successful_observations(dav, baseline):
    found = (ALIAS,)
    target = SITE + '/p/me'
    dav.state.discovery[dav.home] = principal()
    if baseline == 'root_missing':
        dav.state.discovery[dav.server] = ops.ProviderError('not_found', 'fixture 404', 404)
    if baseline == 'root_no_props':
        dav.state.discovery[dav.server] = ''
    if baseline == 'root_forbidden':
        dav.state.discovery[dav.server] = ops.ProviderError('forbidden', 'fixture 403', 403)
    if baseline == 'root_auth':
        dav.state.discovery[dav.server] = ops.ProviderError('auth', 'fixture 401', 401)
        found = ()
    if baseline in ('principal_denied', 'principal_outside', 'principal_wins', 'principal_uri', 'failed_prop'):
        dav.state.discovery[dav.server] = addresses() + principal('https://outside.example.test/p' if baseline == 'principal_outside' else '/p/me')
    if baseline == 'principal_denied':
        dav.state.discovery[target] = ops.ProviderError('forbidden', 'fixture 403', 403)
    if baseline == 'failed_prop':
        dav.state.discovery[target] = (addresses('unverified@example.test'), '403 Forbidden')
    if baseline == 'principal_wins':
        found = ('principal@example.test',)
        dav.state.discovery[target] = addresses(found[0])
    if baseline == 'principal_uri':
        found = ('/p/me',)
        dav.state.discovery[target] = '<C:calendar-user-address-set><D:href>/p/me</D:href></C:calendar-user-address-set>'
    adapter = providers.Providers({}, dav.store.state_dir, read_only_vault=True).adapter_for(dav.aid)
    assert adapter.read_attendee_addresses() == found
    call_urls = [url for _, url in dav.state.calls]
    if baseline in ('root_auth', 'principal_outside'):
        expected = [dav.server]
    else:
        expected = [dav.server, dav.home, target] if baseline.startswith('root_') else [dav.server, target]
    assert call_urls == expected
    assert adapter.home == dav.home


def test_saved_home_cannot_cross_origin_even_for_address_discovery(dav):
    with pytest.raises(ops.ProviderError, match='configured server origin'):
        providers.CalDAVAdapter(LOGIN, 'fake', dav.server, home_url='https://outside.example.test/home/')
    assert dav.state.calls == []


def test_root_403_without_saved_home_does_not_change_full_discovery(dav):
    dav.state.discovery[dav.server] = ops.ProviderError('forbidden', 'fixture 403', 403)
    adapter = providers.CalDAVAdapter(LOGIN, 'fake', dav.server)
    with pytest.raises(ops.ProviderError, match='fixture 403'):
        adapter.list_calendars()
    assert dav.state.calls == [('PROPFIND', dav.server)]
