"""Linked copies retain temporal meaning through birth, source updates and explicit follow."""
import asyncio
import json
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from test_calendar_temporal_roundtrip import context, floating_context
from test_calendar_provider_divergence import FakeCalDAV, FakeGoogle, add_google_calendar, run_open_intents
from test_calendar_atomic_replay import instance
from test_calendar_provider_divergence import _day
from test_calendar_round2 import OneAdapterProviders, Request, RouteAPI, add_external_calendar, add_local_calendar
from test_sync_atomicity import FeedAdapter
import links
import model
import ops
import providers
import providers_google
import routes
import tools
from scripts.worker import reconcile_calendar
from store import Store


def linked_context(tmp_path, representation, target, mode, *, override=False):
    ctx, source, _ = floating_context(tmp_path, representation)
    server = FakeCalDAV()
    server.resources[source['href']] = (source['raw_payload'], source['etag'])
    ctx.providers = OneAdapterProviders(server.attach(providers.YandexAdapter('fixture', 'fixture')))
    if override:
        key = model.iso_utc(datetime(2026, 10, 25, 0 if representation == 'date' else 9, tzinfo=ctx.tz))
        if representation == 'utc':
            key = '2026-10-25T07:00:00+00:00'
        changes = {'start': '2026-10-26', 'end': '2026-10-27'} if representation == 'date' else {
            'start': '2026-10-25T12:00:00+01:00', 'end': '2026-10-25T13:00:00+01:00'}
        edited = json.loads(tools.cal_update(ctx, id=source['id']+'@'+key, title='Override', confirm=True, **changes))
        assert edited['status'] == 'updated', edited
    if target == 'google':
        source_adapter = ctx.providers.adapter_for(source['account_id'])
        cid = add_google_calendar(ctx.store)
        ctx.store.update_calendar(cid, {'publish_mode': mode})
        server = FakeGoogle()
        adapter = server.attach(providers_google.GoogleAdapter('fixture', 'token', 'refresh', model.now_utc(), 'client', '', None))
        ctx.providers = SimpleNamespace(adapter_for=lambda aid: source_adapter if aid == source['account_id'] else adapter)
    else:
        cid = add_local_calendar(ctx.store, 'copy', mode) if target == 'local' else add_external_calendar(ctx.store, 'copy', mode)
    result = json.loads(tools.cal_update(ctx, id=source['id'], calendars=[source['calendar_id'], cid], scope='all', confirm=True))
    assert result['status'] == 'updated', result
    run_open_intents(ctx, 2)  # Overrides wait for the new master's provider identity.
    copied = ctx.store.get_event(result['reassign']['added'][0]['event_id'])
    return ctx, ctx.store.get_event(source['id']), copied, server


def assert_visible_times_match(ctx, source, copy):
    for zone in ('Europe/Berlin', 'America/New_York'):
        ctx.tz = model.get_tz(zone)
        result = json.loads(tools.cal_events(ctx, start='2026-10-24', end='2026-10-29'))
        times = {cid: sorted((row['start'], row['end']) for row in result['events'] if row['calendar_id'] == cid)
                 for cid in (source['calendar_id'], copy['calendar_id'])}
        assert times[source['calendar_id']] == times[copy['calendar_id']], (zone, times)


@pytest.mark.parametrize('representation', ['floating', 'tzid', 'date', 'utc'])
@pytest.mark.parametrize('target', ['local', 'caldav'])
@pytest.mark.parametrize('mode', ['full', 'busy'])
def test_copy_master_and_override_keep_time_basis(tmp_path, representation, target, mode):
    ctx, source, copy, server = linked_context(tmp_path, representation, target, mode, override=True)
    source_exc, = ctx.store.exceptions_for(source['id'])
    copy_exc, = ctx.store.exceptions_for(copy['id'])
    for original, duplicate in ((source, copy), (source_exc, copy_exc)):
        assert (duplicate['time_kind'], duplicate['tz']) == (original['time_kind'], original['tz'])
        assert (duplicate['start_utc'], duplicate['end_utc']) == (original['start_utc'], original['end_utc'])
        assert duplicate['uid'] == source['uid'] and duplicate['id'] != original['id']
        assert duplicate['attendees_json'] == duplicate['reminders_json'] == '[]'
        assert duplicate['title'] == (model.BUSY_COPY_TITLE if mode == 'busy' else original['title'])
    assert copy_exc['recurrence_id'] == source_exc['recurrence_id']
    if target == 'caldav':
        wire, etag = server.resources[copy['href']]
        observed = providers.ics_to_rows(wire, copy['calendar_id'], copy['href'], etag, ctx.tz)
        assert {row['time_kind'] for row in observed} == {source['time_kind']}
        assert {row['start_utc'] for row in observed} == {source['start_utc'], source_exc['start_utc']}
    ctx.store = Store(ctx.state_dir)
    assert_visible_times_match(ctx, source, copy)
    start = datetime(2026, 10, 25, tzinfo=ctx.tz)
    end = datetime(2026, 10, 26, tzinfo=ctx.tz)
    combined, _ = ops.busy_intervals(ctx.occurrences(start, end))
    source_only, _ = ops.busy_intervals(ctx.occurrences(start, end, [source['calendar_id']]))
    assert combined == source_only


@pytest.mark.parametrize('scope', ['this', 'all'])
@pytest.mark.parametrize('mode', ['full', 'busy'])
def test_explicit_follow_repairs_existing_copy_basis_without_readdressing(tmp_path, scope, mode):
    ctx, source, copy, _ = linked_context(tmp_path, 'floating', 'local', mode, override=True)
    source_exc, = ctx.store.exceptions_for(source['id'])
    copy_exc, = ctx.store.exceptions_for(copy['id'])
    # Existing copies can predate time_kind propagation; explicit follow must repair them.
    selected = [copy_exc] if scope == 'this' else [copy, copy_exc]
    for row in selected:
        ctx.store.update_event(row['id'], {'time_kind': '', 'link_state': links.DIVERGED})
    addressed = copy['id']+'@'+source_exc['recurrence_id'] if scope == 'this' else copy['id']
    result = json.loads(tools.cal_update(ctx, id=addressed, link_action='follow', scope=scope, confirm=True))
    assert result['status'] == 'ok', result
    for row in (copy, copy_exc):
        current = ctx.store.get_event(row['id'])
        assert current['time_kind'] == 'floating' and current['link_state'] == links.FOLLOWING
        for field in ('id', 'uid', 'master_id', 'recurrence_id', 'start_utc', 'end_utc'):
            assert current[field] == row[field]
    assert_visible_times_match(ctx, source, copy)


@pytest.mark.parametrize('target', ['local', 'caldav', 'google'])
def test_source_feed_kind_change_reaches_copy_and_retains_existing_intents(tmp_path, target):
    ctx, source, copy, _ = linked_context(tmp_path, 'tzid', target, 'full')
    before = ctx.store.intents_for_event(source['id'])
    incoming = {**source, 'time_kind': 'floating', 'etag': '"remote-floating"'}
    feed = FeedAdapter([incoming], seen=[source['href']])
    result = reconcile_calendar(ctx.store, ctx.providers, feed, ctx.store.get_calendar(source['calendar_id']), ctx.tz)
    assert result[2] == 1, result
    assert ctx.store.get_event(copy['id'])['time_kind'] == ('absolute' if target == 'google' else 'floating')
    assert ctx.store.intents_for_event(source['id']) == before
    if target != 'google':
        assert_visible_times_match(ctx, source, copy)


@pytest.mark.parametrize('source_occurrence', ['generated', 'override', 'exdate'])
def test_follow_uses_final_source_interval_when_copy_shift_would_end_in_spring_gap(tmp_path, source_occurrence):
    ctx = context(tmp_path, 'Europe/Paris')
    cid = add_external_calendar(ctx.store)
    server = FakeCalDAV()
    adapter = server.attach(providers.YandexAdapter('fixture', 'fixture'))
    ctx.providers = OneAdapterProviders(adapter)
    created = json.loads(tools.cal_create(ctx, title='Floating', availability='soft', start='2031-03-23T03:45',
        duration_min=120, rrule='FREQ=WEEKLY;COUNT=2', calendars=[model.DEFAULT_LOCAL_CALENDAR_ID, cid], confirm=True))
    assert created['status'] == 'created', created
    source_id = created['event']['id']
    source = ctx.store.get_event(source_id)
    copy = next(row for row in ctx.store.group_masters(source['link_group_id']) if row['id'] != source_id)

    def edit(eid, **changes):
        return json.loads(tools.cal_update(ctx, id=eid, confirm=True, **changes))

    old_slot = '2031-03-30T01:45:00+00:00'
    new_slot = '2031-03-30T00:45:00+00:00'
    result = edit(f"{copy['id']}@{old_slot}", end='2031-03-30T04:15')
    assert result['status'] == 'updated', result
    stale, = ctx.store.exceptions_for(copy['id'])
    assert (stale['start_utc'], stale['end_utc']) == (old_slot, '2031-03-30T02:15:00+00:00')
    assert ctx.store.get_event(copy['id'])['link_state'] == links.DIVERGED

    if source_occurrence == 'override':
        result = edit(f'{source_id}@{old_slot}', start='2031-03-30T05:00', end='2031-03-30T06:00')
        assert result['status'] == 'updated', result
    elif source_occurrence == 'exdate':
        ctx.store.update_event(source_id, {'exdates': old_slot})  # a provider can report an EXDATE instead of an override
    result = edit(source_id, scope='all', start='2031-03-23T01:45')
    assert result['status'] == 'updated', result
    source = ctx.store.get_event(source_id)

    writes = []
    def record(method, href, body=None, headers=None):
        if method == 'PUT' and href == copy['href']:
            writes.append(body)
        return server.request(method, href, body, headers)

    adapter._request = record
    # The same move as an ordinary owner edit still cannot keep the original 30 minutes.
    result = edit(copy['id'], scope='all', start='2031-03-23T01:45')
    assert result['status'] == 'argument_required' and result['argument'] == 'start', result
    assert ctx.store.exceptions_for(copy['id']) == [stale] and writes == []

    result = edit(copy['id'], scope='all', link_action='follow')
    assert result['status'] == 'ok' and result['link']['state'] == links.FOLLOWING, result
    run_open_intents(ctx, 2)
    assert ctx.store.get_event(source_id) == source
    wire, etag = server.resources[copy['href']]
    final = providers.ics_to_rows(wire, cid, copy['href'], etag, ctx.tz)
    for body in writes:
        rows = providers.ics_to_rows(body, cid, copy['href'], etag, ctx.tz)
        # The first master write can retain the old provider exception; any
        # write to its new slot must already carry the final source state.
        assert all(row['recurrence_id'] != new_slot or row in final for row in rows if row.get('recurrence_id'))
    assert len(writes) == 2
    assert all(row.get('recurrence_id') != old_slot for row in final)
    master = next(row for row in final if not row.get('recurrence_id'))
    restored, = ctx.store.exceptions_for(copy['id'])
    assert (restored['id'], restored['recurrence_id'], restored['sync_state']) == (stale['id'], new_slot, 'synced')
    if source_occurrence == 'exdate':
        assert new_slot in ops.excluded_slots(master)
        assert restored['status'] == 'cancelled' and not any(row.get('recurrence_id') for row in final)
    else:
        projected, = [row for row in final if row.get('recurrence_id')]
        expected = ((new_slot, '2031-03-30T01:45:00+00:00') if source_occurrence == 'generated'
                    else ('2031-03-30T01:00:00+00:00', '2031-03-30T02:00:00+00:00'))
        assert (projected['start_utc'], projected['end_utc']) == (restored['start_utc'], restored['end_utc']) == expected


def make_follow_series(tmp_path, start, *, duration=120, rrule='FREQ=WEEKLY;COUNT=6', login='fixture'):
    ctx = context(tmp_path, 'Europe/Paris')
    cid = add_external_calendar(ctx.store)
    server = FakeCalDAV()
    adapter = server.attach(providers.YandexAdapter(login, 'fixture'))
    ctx.providers = OneAdapterProviders(adapter)
    created = json.loads(tools.cal_create(ctx, title='Series', availability='soft', start=start,
        duration_min=duration, rrule=rrule, calendars=[model.DEFAULT_LOCAL_CALENDAR_ID, cid], confirm=True))
    assert created['status'] == 'created', created
    source = ctx.store.get_event(created['event']['id'])
    copy = next(row for row in ctx.store.group_masters(source['link_group_id']) if row['id'] != source['id'])
    return ctx, source, copy, server, adapter


@pytest.mark.parametrize('direction', ['forward', 'backward'])
@pytest.mark.parametrize('cancellation', ['override', 'exdate'])
def test_follow_rekeys_adjacent_caldav_overrides_without_losing_exdates(tmp_path, direction, cancellation):
    old, new = '2031-03-16T01:45', '2031-03-23T01:45'
    if direction == 'backward':
        old, new = new, old
    ctx, source, copy, server, adapter = make_follow_series(tmp_path, old)
    src_id, dst_id, href, cid = source['id'], copy['id'], copy['href'], copy['calendar_id']

    def edit(event_id, **changes):
        return json.loads(tools.cal_update(ctx, id=event_id, confirm=True, **changes))

    def slots(start):
        first = datetime.fromisoformat(start).replace(tzinfo=ctx.tz)
        return [model.iso_utc(first + timedelta(weeks=i)) for i in range(6)]

    old_keys, new_keys = slots(old), slots(new)
    for i, key in enumerate(old_keys[:4]):
        # The forward second override's old 02:15 end would land in the spring gap.
        times = {'end': '2031-03-23T02:15'} if direction == 'forward' and i == 1 else {}
        result = edit(f'{dst_id}@{key}', title=f'Diverged {i}', attendees=[f'guest{i}@example.test'], reminders=[i + 5], **times)
        assert result['status'] == 'updated', result
    before = {row['recurrence_id']: row['id'] for row in ctx.store.exceptions_for(dst_id)}
    assert set(before) == set(old_keys[:4])
    assert edit(src_id, scope='all', start=new)['status'] == 'updated'
    cancelled_index = 0 if direction == 'forward' else 1
    cancelled = new_keys[cancelled_index]
    far = new_keys[5]  # independent master EXDATE, no corresponding moved exception
    if cancellation == 'override':
        result = json.loads(tools.cal_delete(ctx, id=f'{src_id}@{cancelled}', scope='this', confirm=True))
        assert result['status'] == 'deleted', result
    result = ops.update_event(ctx.store, ctx.providers, src_id, {'exdates': far if cancellation == 'override'
                                                              else ','.join([cancelled, far])}, scope='all')
    assert result['status'] == 'ok', result
    source_before = ctx.store.get_event(src_id), ctx.store.exceptions_for(src_id), ctx.store.intents_for_event(src_id)
    writes = []

    def record(method, target, body=None, headers=None):
        if method == 'PUT':
            assert target == href and headers['If-Match'] == server.resources[href][1]
            writes.append(body)
        return server.request(method, target, body, headers)

    adapter._request = record
    result = edit(dst_id, scope='all', link_action='follow')
    assert result['status'] == 'ok' and result['link']['state'] == links.FOLLOWING, result
    run_open_intents(ctx, 3)
    assert len(writes) == 5 and not ctx.store.open_intents()
    for body in writes:
        ical = providers._ical().Calendar.from_ical(body)
        native_master = next(c for c in ical.walk('VEVENT') if not c.get('RECURRENCE-ID'))
        dates = [providers._as_utc(date.dt, ctx.tz)[0]
                 for group in providers._listify(native_master['EXDATE']) for date in group.dts]
        assert sorted(dates) == sorted([cancelled, far])
    wire, etag = server.resources[href]
    assert ctx.store.get_event(dst_id)['etag'] == etag
    master, *observed = providers.ics_to_rows(wire, cid, href, etag, ctx.tz)
    live = {row['recurrence_id']: row for row in observed}
    expected = set(new_keys[:4]) - {cancelled}
    assert len(observed) == len(live) and set(live) == expected
    local = {row['recurrence_id']: row for row in ctx.store.exceptions_for(dst_id)}
    for i, (old_key, new_key) in enumerate(zip(old_keys[:4], new_keys[:4])):
        assert local[new_key]['id'] == before[old_key] and local[new_key]['sync_state'] == 'synced'
        if new_key in expected:
            row = live[new_key]
            end = model.iso_utc(ops._occurrence_end(source_before[0], model.parse_stored(new_key)))
            assert (row['title'], row['start_utc'], row['end_utc']) == ('Series', new_key, end)
            assert [person['email'] for person in json.loads(row['attendees_json'])] == [f'guest{i}@example.test']
            assert model.own_reminders(row['reminders_json']) == [i + 5]
    assert not (set(old_keys[:4]) - set(new_keys[:4])) & set(local)
    projected = ops._expand_master({**master, 'id': dst_id}, model.parse_stored(new_keys[0]),
                                   model.parse_stored(far) + timedelta(days=1),
                                   [{**row, 'id': key} for key, row in live.items()], strict=True)
    assert {e['occurrence_start_utc'] for e in projected} == set(new_keys) - {cancelled, far}

    # Make the real reader process the full resource after ACK, not take an ETag fast path.
    server.edit(href, lambda _: None)
    reconcile_calendar(ctx.store, ctx.providers, adapter, ctx.store.get_calendar(cid), ctx.tz)
    assert ctx.store.get_event(dst_id)['etag'] == server.resources[href][1]
    assert ctx.store.get_event(dst_id)['link_state'] == links.FOLLOWING
    after = ctx.store.exceptions_for(dst_id)
    assert {row['recurrence_id']: row['id'] for row in after} == {key: row['id'] for key, row in local.items()}
    assert [row['recurrence_id'] for row in after if row['status'] == 'cancelled'] == [cancelled]
    assert ctx.store.get_event(src_id) == source_before[0]
    assert ctx.store.exceptions_for(src_id) == source_before[1] and ctx.store.intents_for_event(src_id) == source_before[2]
    assert len(writes) == 5 and not ctx.store.open_intents()


@pytest.mark.parametrize('fault_at,refusal,applied,prior_edit', [
    (None, None, False, None), (1, None, False, None), (2, None, False, None), (1, 403, False, None),
    (2, 429, False, None), (1, 403, True, None), (1, None, True, None), (1, 403, False, 'first'),
    (1, None, True, 'second'), (1, None, True, 'second-and-sync'),
])
def test_follow_caldav_waits_for_rekey_before_writing_vacated_slot(tmp_path, fault_at, refusal, applied, prior_edit):
    login = 'fixture@example.test'
    ctx, source, copy, server, adapter = make_follow_series(tmp_path, '2031-03-09T01:45', login=login)
    src_id, dst_id, href = source['id'], copy['id'], copy['href']
    first, second, third = (f'2031-03-{day}T00:45:00+00:00' for day in (16, 23, 30))
    guest1, guest2 = 'first@example.test', 'second@example.test'

    def edit(event_id, **changes):
        return json.loads(tools.cal_update(ctx, id=event_id, confirm=True, **changes))

    def readback():
        wire, etag = server.resources[href]
        return {r['recurrence_id']: r for r in providers.ics_to_rows(wire, copy['calendar_id'], href, etag, ctx.tz)}

    for key, guest in ((first, guest1), (second, guest2)):
        result = edit(f'{dst_id}@{key}', title='Diverged', attendees=[
            {'email': login, 'status': 'tentative'}, {'email': guest, 'status': 'accepted'}])
        assert result['status'] == 'updated', result
    before = {r['recurrence_id']: r['id'] for r in ctx.store.exceptions_for(dst_id)}
    if prior_edit:
        def deny_title(method, target, body=None, headers=None):
            if method == 'PUT':
                raise ops.ProviderError('forbidden', 'independent title write refused', 403)
            return server.request(method, target, body, headers)

        adapter._request = deny_title
        rejected_event_id = before[first if prior_edit == 'first' else second]
        assert edit(rejected_event_id, title='Independently edited title')['status'] == 'failed'
        rejected_title = ctx.store.intents_for_event(rejected_event_id)[-1]
        assert rejected_title['state'] == 'failed'
        adapter._request = server.request
    assert edit(src_id, scope='all', start='2031-03-16T01:45')['status'] == 'updated'
    assert edit(f'{src_id}@{first}', title='New first slot')['status'] == 'updated'
    puts, faults, failed_writes = [], [], []
    no_receipt_after_commit = applied and not refusal

    def request(method, target, body=None, headers=None):
        assert target == (href.rsplit('/', 1)[0] + '/' if method == 'REPORT' else href)
        if method == 'GET' and len(puts) == 1 and not faults:
            faults.append(True)
            raise ops.ProviderError('network', 'rekey GET temporarily unavailable', unsent=True)
        if method == 'PUT' and len(puts) == fault_at and not failed_writes:
            if no_receipt_after_commit:
                server.request(method, target, body, headers)
                # Even the old ETag cannot prove the bytes did not change.
                server.resources[href] = (server.resources[href][0], headers['If-Match'])
            failed_writes.append(server.resources[href])
            if refusal:
                raise ops.ProviderError('forbidden' if refusal == 403 else 'http', 'rekey PUT refused', refusal)
            adapter._sent = True  # the client cannot tell; the fixture leaves the body and ETag unchanged
            raise ops.ProviderError('network', 'rekey PUT response lost')
        result = server.request(method, target, body, headers)
        if method == 'PUT':
            puts.append(body)
        return result

    adapter._request = request
    api = RouteAPI()
    routes.register_routes(api, lambda: ctx)
    follow = asyncio.run(api.routes['event/link'](Request({'id': dst_id, 'scope': 'all', 'action': 'follow'})))
    assert follow.status_code == 200, follow.body
    assignments = json.loads(follow.body)['assignments']
    assert faults == [True] and len(puts) == 1  # the master wrote; no later PUT crossed the failed GET
    assert [a['status'] for a in assignments] == ['done', 'pending', 'pending', 'pending']
    open_rows = ctx.store.open_intents()
    assert len(open_rows) == 3
    assert [json.loads(i['payload_json'])['desired']['recurrence_id'] for i in open_rows] == [third, second, first]
    assert [i['attempts'] for i in open_rows] == [1, 0, 0]

    # The later RSVP uses the moved date's local identity and waits for its
    # own rekey; after recovery it must update only that participant and slot.
    address = f'{dst_id}@{second}'
    assert edit(address, response='accepted')['status'] == 'pending'
    reply = ctx.store.intents_for_event(before[first])[-1]
    if fault_at:
        assert edit(before[first], title='Queued ordinary edit')['status'] == 'pending'
    assert len(puts) == 1
    ctx.store = Store(ctx.state_dir)
    rekey = open_rows[1]
    # The companion can pick the new edit while the older GET is in backoff;
    # the persisted dependency must park it before any external read/write.
    calls = list(server.calls)
    leased = ctx.store.lease_intent(open_rows[-1]['id'], 'companion')
    assert leased is not None
    assert ops.run_leased_intent(ctx.store, ctx.providers, leased)['status'] == 'pending'
    assert server.calls == calls and ctx.store.get_intent(leased['id'])['attempts'] == 0
    run_open_intents(ctx, 2)
    after = json.loads(ctx.store.get_intent(reply['id'])['payload_json'])
    assert rekey['id'] in [after.get('after_intent_id'), *after.get('prior_intent_ids', [])]
    if fault_at:
        head = open_rows[fault_at - 1]
        assert ctx.store.get_intent(head['id'])['state'] == ('conflict' if refusal else 'uncertain')
        assert ctx.store.get_event(head['event_id'])['sync_state'] == 'conflict'
        assert ctx.store.get_intent(reply['id'])['state'] == 'failed'
        assert server.resources[href] == failed_writes[0] and len(puts) == fault_at
        old_key, old_guest = ((third if no_receipt_after_commit else second), guest2) if fault_at == 1 else (first, guest1)
        assert {a['email']: a['status'] for a in json.loads(readback()[old_key]['attendees_json'])} == {
            login: 'tentative', old_guest: 'accepted'}
        calls = list(server.calls)
        assert edit(address, title='New command after refusal')['status'] == 'conflict'
        ordinary = ctx.store.intents_for_event(before[first])[-1]
        assert ordinary['kind'] == 'update' and ordinary['state'] == 'failed'
        assert server.calls == calls
        if prior_edit == 'second-and-sync':
            def unrelated_override(calendar):
                component = deepcopy(next(c for c in calendar.walk('VEVENT')
                    if c.get('RECURRENCE-ID') and c.decoded('RECURRENCE-ID').day == 30))
                rid = component.pop('RECURRENCE-ID').dt
                component.add('RECURRENCE-ID', rid.replace(day=23))
                component['SUMMARY'] = 'Someone else on the old slot'
                calendar.add_component(component)

            server.edit(href, unrelated_override)
            wire, etag = server.resources[href]
            # REPORT's XML parser normalizes newlines. GET may also return LF,
            # in which case the mutable cache exactly matches the new resource.
            server.resources[href] = wire.replace('\r\n', '\n'), etag
            reconcile_calendar(ctx.store, ctx.providers, adapter, ctx.store.get_calendar(copy['calendar_id']), ctx.tz, '')
            cached = ctx.store.get_event(dst_id)
            assert cached['etag'] != failed_writes[0][1]
            assert 'Someone else on the old slot' in cached['raw_payload']
            assert cached['raw_payload'] == readback()['']['raw_payload']
        else:
            assert server.resources[href] == failed_writes[0]
        for alias in (before[first], address):
            comparison = json.loads(tools.cal_events(ctx, id=alias))['event']['conflict']
            assert comparison['event_id'] == head['event_id'] and comparison['delivery_outcome_unknown'] == (not refusal)
            assert {head['id'], reply['id']} <= {item['id'] for item in comparison['operations']}
            if not refusal:
                local = edit(alias, resolution='local', resolution_token=comparison['resolution_token'])
                assert local['status'] == 'conflict' and 'queued' not in local, local
            if not no_receipt_after_commit:
                assert not comparison.get('unbound_events'), comparison
        if applied and refusal:
            # An external edit of the same resource changes the comparison, not the intended address.
            server.edit(href, lambda cal: next(c for c in cal.walk('VEVENT') if not c.get('RECURRENCE-ID')).update(SUMMARY='Remote title'))
            comparison = json.loads(tools.cal_events(ctx, id=address))['event']['conflict']
        provider_before_choice = server.resources[href]
        saved_master = ctx.store.get_event(dst_id)
        assert saved_master['origin'] == 'projection' and saved_master['availability'] == 'soft'
        result = edit(address, resolution='provider', resolution_token=comparison['resolution_token'])
        assert result['status'] == 'resolved', result
        assert ctx.store.get_event(dst_id)['start_utc'] == first  # retain the acknowledged master move
        assert ctx.store.get_intent(reply['id'])['state'] == ctx.store.get_intent(ordinary['id'])['state'] == 'resolved'
        assert server.resources[href] == provider_before_choice
        assert ctx.store.get_event(before[first])['recurrence_id'] == first
        assert not ctx.store.get_event(before[first])['deleted_at']
        if prior_edit:
            assert ctx.store.get_intent(rejected_title['id']) == rejected_title
            assert ctx.store.get_event(rejected_event_id)['title'] == 'Independently edited title'
        for field in ('availability', 'visibility', 'reminders_json'):
            assert ctx.store.get_event(dst_id)[field] == saved_master[field], field
        assert ctx.store.get_event(dst_id)['etag'] == provider_before_choice[1]
        if applied and refusal:
            assert ctx.store.get_event(dst_id)['title'] == 'Remote title'
        if no_receipt_after_commit:
            assert ctx.store.get_event(before[second])['deleted_at']
            assert before[second] in comparison['unbound_events']
            calls = list(server.calls)
            assert edit(before[second], title='Stale ID')['status'] == 'not_found'
            assert server.calls == calls
            cal = ctx.store.get_calendar(copy['calendar_id'])
            reconcile_calendar(ctx.store, ctx.providers, adapter, cal, ctx.tz, '')
        else:
            assert ctx.store.get_event(before[second])['recurrence_id'] == (second if fault_at == 1 else third)
        fresh = {r['recurrence_id']: r['id'] for r in ctx.store.exceptions_for(dst_id)}
        neighbor = third if no_receipt_after_commit or fault_at == 2 else second
        slots = {first, neighbor}
        if prior_edit == 'second-and-sync':
            slots.add(second)
            assert fresh[second] != before[second]
            assert readback()[second]['title'] == 'Someone else on the old slot'
        assert fresh[first] == before[first] and set(fresh) == slots
        assert (fresh[neighbor] != before[second]) == no_receipt_after_commit
        assert readback()[first]['title'] != 'Queued ordinary edit'
        assert edit(before[first], title='Fresh ordinary edit')['status'] == 'updated'
        assert edit(before[first], response='accepted')['status'] == 'updated'
        wire = readback()
        assert wire[first]['title'] == 'Fresh ordinary edit' and wire[neighbor]['title'] != 'Fresh ordinary edit'
        for key, guest, response in ((first, guest1, 'accepted'), (neighbor, guest2, 'tentative')):
            assert {a['email']: a['status'] for a in json.loads(wire[key]['attendees_json'])} == {
                login: response, guest: 'accepted'}
        if no_receipt_after_commit:
            assert edit(fresh[neighbor], title='Reopened date')['status'] == 'updated'
            assert edit(fresh[neighbor], response='declined')['status'] == 'updated'
            assert readback()[neighbor]['title'] == 'Reopened date'
            assert {a['email']: a['status'] for a in json.loads(readback()[neighbor]['attendees_json'])} == {
                login: 'declined', guest2: 'accepted'}
        return
    assert len(puts) == 5 and not ctx.store.open_intents()
    wire = readback()
    assert set(wire) == {'', first, second, third}
    assert wire[first]['title'] == 'New first slot' and json.loads(wire[first]['attendees_json']) == []
    for key, guest, response in ((second, guest1, 'accepted'), (third, guest2, 'tentative')):
        assert {a['email']: a['status'] for a in json.loads(wire[key]['attendees_json'])} == {
            login: response, guest: 'accepted'}
    saved = {r['recurrence_id']: r for r in ctx.store.exceptions_for(dst_id)}
    assert set(saved) == {first, second, third} and all(r['sync_state'] == 'synced' for r in saved.values())
    assert saved[second]['id'] == before[first] and saved[third]['id'] == before[second]
    assert saved[first]['id'] not in before.values() and saved[second]['my_response'] == 'accepted'
    assert ctx.store.get_event(dst_id)['etag'] == server.resources[href][1]


@pytest.mark.parametrize('retry_local', [False, True], ids=['report-before-choice', 'local-then-provider'])
def test_follow_provider_recovery_preserves_original_override(tmp_path, retry_local):
    ctx, source, copy, server, adapter = make_follow_series(tmp_path, '2031-03-09T01:45')
    root, href = copy['id'], copy['href']
    first, second, third = (f'2031-03-{day}T00:45:00+00:00' for day in (16, 23, 30))

    def edit(eid, **changes):
        return json.loads(tools.cal_update(ctx, id=eid, confirm=True, **changes))

    def choose(eid, choice):
        comparison = json.loads(tools.cal_events(ctx, id=eid))['event']['conflict']
        assert not comparison.get('unbound_events'), comparison
        return edit(eid, resolution=choice, resolution_token=comparison['resolution_token'])

    def sync():
        reconcile_calendar(ctx.store, ctx.providers, adapter, ctx.store.get_calendar(copy['calendar_id']), ctx.tz, '')

    for slot in (first, second):
        assert edit(f'{root}@{slot}', title=f'Original {slot}', availability='soft')['status'] == 'updated'
    old = {r['recurrence_id']: r for r in ctx.store.exceptions_for(root)}
    independent_slot = second if retry_local else first
    eid = old[independent_slot]['id']
    rejected = []

    def deny_put(method, target, body=None, headers=None):
        if method == 'PUT':
            rejected.append(body)
            raise ops.ProviderError('forbidden', 'independent title refused', 403)
        return server.request(method, target, body, headers)

    adapter._request = deny_put
    assert edit(eid, title='Independent title')['status'] == 'failed'
    prior = ctx.store.intents_for_event(eid)[-1]
    assert prior['state'] == 'failed' and len(rejected) == 1
    adapter._request = server.request
    assert edit(source['id'], scope='all', start='2031-03-16T01:45')['status'] == 'updated'

    def deny_rekey(method, target, body=None, headers=None):
        if method == 'PUT' and third in {r['recurrence_id'] for r in
                providers.ics_to_rows(body, copy['calendar_id'], href, headers['If-Match'], ctx.tz)}:
            rejected.append(body)
            raise ops.ProviderError('forbidden', 'rekey refused', 403)
        return server.request(method, target, body, headers)

    adapter._request = deny_rekey
    assert edit(root, scope='all', link_action='follow')['status'] == 'ok'
    failed = ctx.store.intents_for_event(old[second]['id'])[-1]
    assert failed['state'] == 'conflict' and len(rejected) == 2
    master_ack = ctx.store.intents_for_event(root)[-1]
    assert master_ack['state'] == 'done' and ctx.store.get_event(root)['start_utc'] == first

    ctx.store = Store(ctx.state_dir)
    if retry_local:
        retry = choose(old[second]['id'], 'local')
        assert retry['status'] == 'pending' and failed['id'] not in retry['queued']
        assert all(ctx.store.get_intent(i)['event_id'] != root for i in retry['queued'])
        assert ctx.store.get_intent(failed['id'])['state'] == 'resolved'
        run_open_intents(ctx, 2)
        assert ctx.store.get_intent(retry['queued'][0])['state'] == 'conflict' and len(rejected) == 3
        ctx.store = Store(ctx.state_dir)
    else:
        sync()  # a full REPORT still contains the old 16th slot ahead of the provider choice
        assert server.calls[-1][0] == 'REPORT'

    before_choice = server.resources[href]
    wire, etag = before_choice
    assert all(r['availability'] == 'busy' for r in providers.ics_to_rows(wire, copy['calendar_id'], href, etag, ctx.tz))
    result = choose(old[second]['id'], 'provider')
    assert result['status'] == 'resolved' and server.resources[href] == before_choice
    assert ctx.store.get_intent(prior['id']) == prior and ctx.store.get_intent(master_ack['id']) == master_ack
    ctx.store = Store(ctx.state_dir)
    for sync_now in (False, True):
        if sync_now:
            sync()
        restored = ctx.store.exceptions_for(root)
        assert [(r['recurrence_id'], r['id']) for r in restored] == [(s, old[s]['id']) for s in (first, second)]
        independent = ctx.store.get_event(eid)
        assert independent['title'] == 'Independent title'
        assert (independent['start_utc'], independent['end_utc']) == (old[independent_slot]['start_utc'], old[independent_slot]['end_utc'])
        assert all(r['availability'] == 'soft' for r in restored)
    adapter._request = server.request
    assert edit(eid, title='Fresh title')['status'] == 'updated'
    wire, etag = server.resources[href]
    overrides = {r['recurrence_id']: r for r in providers.ics_to_rows(wire, copy['calendar_id'], href, etag, ctx.tz) if r['recurrence_id']}
    assert set(overrides) == {first, second}
    assert {slot for slot, r in overrides.items() if r['title'] == 'Fresh title'} == {independent_slot}


def test_follow_missing_moved_occurrence_rolls_back_tool_and_widget(tmp_path):
    ctx, source, copy, server, _ = make_follow_series(tmp_path, '2031-03-16T01:45')
    src_id, dst_id = source['id'], copy['id']
    edits = [('2031-03-16T00:45:00+00:00', {}), ('2031-03-23T00:45:00+00:00', {'end': '2031-03-23T02:15'})]
    for slot, changes in edits:
        result = json.loads(tools.cal_update(ctx, id=f'{dst_id}@{slot}', title='Diverged', confirm=True, **changes))
        assert result['status'] == 'updated', result
    result = json.loads(tools.cal_update(ctx, id=src_id, scope='all', start='2031-03-23T01:45',
                                       rrule='FREQ=WEEKLY;COUNT=1', confirm=True))
    assert result['status'] == 'updated', result
    rows = ctx.store.get_event(dst_id), ctx.store.exceptions_for(dst_id)
    intents = {row['id']: ctx.store.intents_for_event(row['id']) for row in (rows[0], *rows[1])}
    resource = server.resources[copy['href']]
    server.calls.clear()
    result = json.loads(tools.cal_update(ctx, id=dst_id, scope='all', link_action='follow', confirm=True))
    assert result['status'] == 'error' and 'source has no occurrence' in result['message'], result
    api = RouteAPI()
    routes.register_routes(api, lambda: ctx)
    response = asyncio.run(api.routes['event/link'](Request({'id': dst_id, 'scope': 'all', 'action': 'follow'})))
    assert response.status_code == 400 and json.loads(response.body) == result
    assert (ctx.store.get_event(dst_id), ctx.store.exceptions_for(dst_id)) == rows
    assert all(ctx.store.intents_for_event(eid) == old for eid, old in intents.items())
    assert server.resources[copy['href']] == resource and server.calls == []


@pytest.mark.parametrize('ambiguous', [True, False])
def test_follow_hourly_gap_rejects_ambiguous_destination_atomically(tmp_path, ambiguous):
    ctx, source, copy, server, _ = make_follow_series(tmp_path, '2031-03-23T01:30',
                                                      duration=10, rrule='FREQ=HOURLY;COUNT=4')
    src_id, dst_id = source['id'], copy['id']
    # The 02:30 override is unambiguous on March 23, while both 02:30 and
    # 03:30 resolve to 01:30 UTC on March 30. 04:30 remains unambiguous.
    old = '2031-03-23T01:30:00+00:00' if ambiguous else '2031-03-23T03:30:00+00:00'
    new = '2031-03-30T01:30:00+00:00' if ambiguous else '2031-03-30T02:30:00+00:00'
    assert json.loads(tools.cal_update(ctx, id=f'{dst_id}@{old}', title='Diverged', confirm=True))['status'] == 'updated'
    assert json.loads(tools.cal_update(ctx, id=src_id, scope='all', start='2031-03-30T01:30', confirm=True))['status'] == 'updated'
    rows = ctx.store.get_event(dst_id), ctx.store.exceptions_for(dst_id)
    intents = {r['id']: ctx.store.intents_for_event(r['id']) for r in (rows[0], *rows[1])}
    occurrence = model.parse_stored(old)
    assert ctx.store.schedule_reminder(dst_id, old, 5, model.iso_utc(occurrence - timedelta(minutes=5)),
                                       'follow-rollback', old)
    notices = ctx.store.upcoming_reminders(occurrence - timedelta(hours=1))
    assert any(item['notice_id'] == 'follow-rollback' for item in notices)
    resource = server.resources[copy['href']]
    server.calls.clear()
    if ambiguous:
        result = json.loads(tools.cal_update(ctx, id=dst_id, scope='all', link_action='follow', confirm=True))
        assert result['status'] == 'error' and 'same stored slot' in result['message'], result
    api = RouteAPI()
    routes.register_routes(api, lambda: ctx)
    response = asyncio.run(api.routes['event/link'](Request({'id': dst_id, 'scope': 'all', 'action': 'follow'})))
    if ambiguous:
        assert response.status_code == 400 and json.loads(response.body) == result
        assert (ctx.store.get_event(dst_id), ctx.store.exceptions_for(dst_id)) == rows
        assert ctx.store.upcoming_reminders(occurrence - timedelta(hours=1)) == notices
        assert all(ctx.store.intents_for_event(eid) == old_intents for eid, old_intents in intents.items())
        assert server.resources[copy['href']] == resource and not server.calls and not ctx.store.open_intents()
    else:
        assert response.status_code == 200 and json.loads(response.body)['status'] == 'ok'
        run_open_intents(ctx)
        saved, = ctx.store.exceptions_for(dst_id)
        assert (saved['id'], saved['recurrence_id'], saved['sync_state']) == (rows[1][0]['id'], new, 'synced')
        wire, etag = server.resources[copy['href']]
        _, override = providers.ics_to_rows(wire, copy['calendar_id'], copy['href'], etag, ctx.tz)
        assert override['recurrence_id'] == new and override['title'] == 'Series'


def test_scope_all_hourly_gap_refuses_ambiguous_key_but_can_move_by_another(tmp_path):
    ctx = context(tmp_path, 'Europe/Paris')
    created = json.loads(tools.cal_create(ctx, title='Hourly', availability='soft', start='2031-03-30T01:30',
        duration_min=10, rrule='FREQ=HOURLY;COUNT=4', confirm=True))
    assert created['status'] == 'created', created
    eid = created['event']['id']
    before = ctx.store.get_event(eid)
    refused = json.loads(tools.cal_update(ctx, id=f'{eid}@2031-03-30T01:30:00Z', scope='all',
                                         start='2031-03-30T03:45', confirm=True))
    assert refused['status'] == 'argument_required' and 'same stored slot' in refused['message'], refused
    assert ctx.store.get_event(eid) == before and not ctx.store.intents_for_event(eid)
    accepted = json.loads(tools.cal_update(ctx, id=f'{eid}@2031-03-30T02:30:00Z', scope='all',
                                          start='2031-03-30T04:45', confirm=True))
    assert accepted['status'] == 'updated', accepted
    assert ctx.store.get_event(eid)['start_utc'] == '2031-03-30T00:45:00+00:00'


@pytest.mark.parametrize('consumer', ['tool', 'widget'])
def test_floating_series_start_only_move_does_not_adopt_normalized_gap_end(tmp_path, consumer):
    ctx = context(tmp_path, 'Europe/Paris')
    event = json.loads(tools.cal_create(ctx, title='Weekly', availability='soft', start='2031-03-23T01:15',
                                       duration_min=30, rrule='FREQ=WEEKLY;COUNT=3', confirm=True))['event']
    event_id = event['id'] + '@2031-03-30T00:15:00+00:00'
    if consumer == 'tool':
        result = json.loads(tools.cal_update(ctx, id=event_id, start='2031-03-30T01:45', scope='all', confirm=True))
        assert result['status'] == 'updated', result
    else:
        api = RouteAPI()
        routes.register_routes(api, lambda: ctx)
        # The card omits unchanged fields, including the end.
        response = asyncio.run(api.routes['event/update'](Request({'id': event_id, 'scope': 'all', 'start': '2031-03-30T01:45'})))
        assert response.status_code == 200 and json.loads(response.body)['status'] == 'ok', response.body
    saved = ctx.store.get_event(event['id'])
    assert (saved['start_utc'], saved['end_utc']) == ('2031-03-23T00:45:00+00:00', '2031-03-23T01:15:00+00:00')
    visible = json.loads(tools.cal_events(ctx, start='2031-03-23', end='2031-04-07'))['events']
    assert [(e['start'][11:16], e['end'][11:16]) for e in visible] == [
        ('01:45', '02:15'), ('01:45', '03:15'), ('01:45', '02:15')]


@pytest.mark.parametrize('recorded', ['Europe/Paris', 'UTC'])
def test_scope_all_keeps_nominal_duration_and_rejects_explicit_gap_end(tmp_path, recorded):
    ctx = context(tmp_path, 'Europe/Paris')
    zone = model.get_tz(recorded)
    first = datetime(2031, 3, 23, 1, 30, tzinfo=zone)
    row = ctx.store.insert_event({'calendar_id': model.DEFAULT_LOCAL_CALENDAR_ID, 'title': 'Weekly',
        'tz': recorded, 'time_kind': 'floating', 'rrule': 'FREQ=WEEKLY;COUNT=3',
        'start_utc': model.iso_utc(first), 'end_utc': model.iso_utc(first + timedelta(minutes=30))})
    row = ctx.store.get_event(row['id'])  # Compare the same projection before and after refusal.
    address = row['id'] + '@' + model.iso_utc(first + timedelta(weeks=1))
    result = json.loads(tools.cal_update(ctx, id=address, scope='all', end='2031-03-30T02:45', confirm=True))
    assert result['status'] == 'error' and 'does not exist' in result['message'], result
    assert ctx.store.get_event(row['id']) == row and not ctx.store.intents_for_event(row['id'])
    result = json.loads(tools.cal_update(ctx, id=address, scope='all', duration_min=75, confirm=True))
    assert result['status'] == 'updated', result
    updated = ctx.store.get_event(row['id'])
    assert updated['start_utc'] == row['start_utc'] and updated['end_utc'] == model.iso_utc(first + timedelta(minutes=75))
    result = json.loads(tools.cal_events(ctx, start='2031-03-23', end='2031-04-07'))
    assert [(item['start'][11:16], item['end'][11:16]) for item in result['events']] == [
        ('01:30', '02:45'), ('01:30', '03:45'), ('01:30', '02:45')]


@pytest.mark.parametrize('scope', ['all', 'following'])
@pytest.mark.parametrize('edit', ['duration', 'tool_start', 'widget_start'])
def test_floating_master_refuses_nominal_gap_end_before_writing(tmp_path, scope, edit):
    first, duration = ('2031-03-23', 30) if scope == 'following' else ('2031-03-30', 20)
    ctx, source, copy, server, _ = make_follow_series(tmp_path, first + 'T01:30', duration=duration,
                                                      rrule='FREQ=WEEKLY;COUNT=3')
    address = source['id'] + ('@2031-03-30T00:30:00+00:00' if scope == 'following' else '')
    api = RouteAPI()
    routes.register_routes(api, lambda: ctx)

    def edit_time(**times):
        if edit == 'widget_start':
            response = asyncio.run(api.routes['event/update'](Request({'id': address, 'scope': scope, **times})))
            return response.status_code, json.loads(response.body)
        return None, json.loads(tools.cal_update(ctx, id=address, scope=scope, confirm=True, **times))

    def day():
        response = asyncio.run(api.routes['agenda'](Request(query={'date': '2031-04-06', 'show_hidden': 'true',
                                                                  'calendars': source['calendar_id']})))
        data = json.loads(response.body)
        assert response.status_code == 200 and data['events_complete'], data
        return [(item['start'][11:16], item['end'][11:16]) for item in data['usual']]

    rows = ctx.store.group_masters(source['link_group_id'])
    intents = ctx.store.intents_for_event(copy['id'])
    resources = dict(server.resources)
    server.calls.clear()
    if edit == 'duration':
        bad, good, bad_end = {'duration_min': 75}, {'duration_min': 90}, '02:45'
        expected = ('01:30', '03:00')
    else:
        bad_time, bad_end = ('01:45', '02:15') if duration == 30 else ('01:50', '02:10')
        bad, good = {'start': f'2031-03-30T{bad_time}'}, {'start': '2031-03-30T03:15'}
        expected = ('03:15', '03:45' if duration == 30 else '03:35')
    before = [('01:30', '02:00' if duration == 30 else '01:50')]
    assert day() == before
    code, refused = edit_time(**bad)
    assert code == (400 if edit == 'widget_start' else None)
    assert refused['status'] == 'argument_required' and refused['argument'] == 'start', refused
    assert f'2031-03-30 {bad_end} does not exist in Europe/Paris' in refused['message'], refused
    assert ctx.store.group_masters(source['link_group_id']) == rows
    assert ctx.store.intents_for_event(copy['id']) == intents and not ctx.store.open_intents()
    assert server.resources == resources and not server.calls
    assert day() == before
    code, accepted = edit_time(**good)
    assert code == (200 if edit == 'widget_start' else None)
    assert accepted['status'] == ('ok' if edit == 'widget_start' else 'updated'), accepted
    assert day() == [expected]


@pytest.mark.parametrize('scope', ['all', 'following'])
@pytest.mark.parametrize('by_id', [True, False])
@pytest.mark.parametrize('consumer,span', [('tool', None), ('widget', None), ('tool', 'end'),
                                           ('widget', 'end'), ('tool', 'duration')])
def test_address_preservation_series_and_exception_keep_separate_spans(tmp_path, scope, by_id, consumer, span):
    ctx, _, master, server, _ = make_follow_series(tmp_path, '2031-03-23T01:15', duration=30,
                                                  rrule='FREQ=WEEKLY;COUNT=3')
    first_id = master['id']
    address = f'{first_id}@2031-03-30T00:15:00+00:00'
    assert json.loads(tools.cal_update(ctx, id=address, end='2031-03-30T01:25', confirm=True))['status'] == 'updated'
    exception, = ctx.store.exceptions_for(first_id)
    api = RouteAPI()
    routes.register_routes(api, lambda: ctx)

    def edit(**changes):
        target = exception['id'] if by_id else address
        if consumer == 'tool':
            return None, json.loads(tools.cal_update(ctx, id=target, scope=scope, confirm=True, **changes))
        response = asyncio.run(api.routes['event/update'](Request({'id': target, 'scope': scope, **changes})))
        return response.status_code, json.loads(response.body)

    start = '2031-03-30T01:45'
    if scope == 'following' and span is None:
        rows = ctx.store.get_event(first_id), ctx.store.exceptions_for(first_id)
        resources = dict(server.resources)
        server.calls.clear()
        code, refused = edit(start=start)
        assert code == (400 if consumer == 'widget' else None)
        assert refused['status'] == 'argument_required' and refused['argument'] == 'start', refused
        assert '2031-03-30 02:15 does not exist in Europe/Paris' in refused['message']
        assert (ctx.store.get_event(first_id), ctx.store.exceptions_for(first_id)) == rows
        assert server.resources == resources and server.calls == [] and not ctx.store.open_intents()
        start = '2031-03-30T01:25'
    fields = {'end': '2031-03-30T01:59'} if span == 'end' else {'duration_min': 14} if span else {}
    code, accepted = edit(start=start, **fields)
    assert code == (200 if consumer == 'widget' else None)
    assert accepted['status'] == ('ok' if consumer == 'widget' else 'updated'), accepted
    ctx.store = Store(ctx.state_dir)
    cut = ctx.store.get_event(exception['id'])
    new_master = ctx.store.get_event(cut['master_id'])
    duration = timedelta(minutes=14 if span else 30)
    assert (new_master['id'] == first_id) == (scope == 'all')
    assert model.parse_stored(new_master['end_utc']) - model.parse_stored(new_master['start_utc']) == duration
    assert model.parse_stored(cut['end_utc']) - model.parse_stored(cut['start_utc']) == timedelta(
        minutes=14 if span and scope == 'following' else 10)
    if scope == 'following':
        assert ctx.store.get_event(first_id)['end_utc'] == master['end_utc']
    wire, etag = server.resources[new_master['href']]
    native_master, native_override = providers.ics_to_rows(wire, master['calendar_id'], new_master['href'], etag, ctx.tz)
    for stored, observed in [(new_master, native_master), (cut, native_override)]:
        assert (observed['start_utc'], observed['end_utc'], observed['recurrence_id']) == (
            stored['start_utc'], stored['end_utc'], stored['recurrence_id'])
    current_address = new_master['id'] + '@' + cut['recurrence_id']
    by_slot = json.loads(tools.cal_events(ctx, id=current_address))['event']
    by_widget = asyncio.run(api.routes['event/get'](Request(query={'id': cut['id']})))
    assert by_widget.status_code == 200
    visible = json.loads(by_widget.body)['event']
    assert (by_slot['start'], by_slot['end']) == (visible['start'], visible['end'])
    assert by_slot['start'][:16] == start


@pytest.mark.parametrize('scope', ['all', 'following'])
def test_address_preservation_absolute_master_keeps_elapsed_span_at_dst(tmp_path, scope):
    ctx = context(tmp_path, 'Europe/Paris')
    series = json.loads(tools.cal_create(ctx, title='Weekly', start='2031-03-23T01:30+01:00',
        end='2031-03-23T03:30+01:00', rrule='FREQ=WEEKLY;COUNT=3', confirm=True))['event']['id']
    slot = series + '@2031-03-23T00:30:00Z'
    def edit(event_id, **changes):
        return json.loads(tools.cal_update(ctx, id=event_id, confirm=True, **changes))

    assert edit(slot, all_day=True, start='2031-03-23', end='2031-03-24')['status'] == 'updated'
    date, = ctx.store.exceptions_for(series)
    assert date['all_day'] and not ctx.store.get_event(series)['all_day']
    assert edit(date['id'], scope=scope, start='2031-03-30')['status'] == 'updated'
    date = ctx.store.get_event(date['id'])
    assert date['all_day'] and model.calendar_time(date, date['start_utc'], ctx.tz).date().isoformat() == '2031-03-30'
    master = ctx.store.get_event(date['master_id'])
    assert not master['all_day']
    assert master['start_utc'] == '2031-03-30T00:30:00+00:00'
    assert master['end_utc'] == '2031-03-30T02:30:00+00:00'


def test_address_preservation_adds_rekey_to_pending_birth_dependency(tmp_path):
    ctx, _, copy, _, _ = make_follow_series(tmp_path, '2031-03-23T01:15', duration=30)
    ctx.providers = OneAdapterProviders(None)
    result = json.loads(tools.cal_create(ctx, title='Pending birth', start='2031-03-23T01:45',
                                        calendars=[copy['calendar_id']], confirm=True))
    event_id = result['event']['id']
    birth, = ctx.store.intents_for_event(event_id)
    assert birth['state'] == 'pending'
    assert json.loads(tools.cal_update(ctx, id=event_id, title='Later', confirm=True))['status'] == 'pending'
    cal = ctx.store.get_calendar(copy['calendar_id'])
    with ctx.store.transaction() as tx:
        rekey = tx.add_intent('update', cal['account_id'], cal['id'], copy['id'], {})
        pending = tx.intents_for_event(event_id)[-1]
        ops._after(tx, [{'_intent_ids': [pending['id']]}], rekey['id'])
    ctx.store = Store(ctx.state_dir)
    pending = ctx.store.get_intent(pending['id'])
    assert ops._blocked_by(ctx.store, pending)['id'] in (birth['id'], rekey['id'])
    ctx.store.settle_intent(rekey['id'], 'done')
    assert ops._blocked_by(ctx.store, pending)['id'] == birth['id']
    ctx.store.settle_intent(rekey['id'], 'failed')
    ctx.store.settle_intent(birth['id'], 'done')
    assert ops._blocked_by(ctx.store, pending)['id'] == rekey['id']


def test_address_preservation_materialized_gap_does_not_become_master_duration(tmp_path):
    ctx, _, master, _, _ = make_follow_series(tmp_path, '2031-03-23T01:45', duration=30)
    addressed = master['id'] + '@2031-03-30T00:45:00+00:00'
    assert json.loads(tools.cal_update(ctx, id=addressed, title='Only the title', confirm=True))['status'] == 'updated'
    cut, = ctx.store.exceptions_for(master['id'])
    materialized = json.loads(tools.cal_events(ctx, id=cut['id']))['event']
    assert (materialized['start'][11:16], materialized['end'][11:16]) == ('01:45', '03:15')
    result = json.loads(tools.cal_update(ctx, id=cut['id'], scope='all', start='2031-03-30T00:15', confirm=True))
    assert result['status'] == 'updated', result
    moved = json.loads(tools.cal_events(ctx, id=master['id']))['event']
    assert (moved['start'][11:16], moved['end'][11:16]) == ('00:15', '00:45')


def test_address_preservation_observed_copy_keeps_both_prerequisites(tmp_path):
    from scripts.worker import _stage_sync_copy

    ctx, _, copy, _, _ = make_follow_series(tmp_path, '2031-03-09T01:45')
    root, cid = copy['id'], copy['calendar_id']
    first, second, other = (f'2031-03-{day}T00:45:00+00:00' for day in (16, 23, 30))
    assert json.loads(tools.cal_update(ctx, id=f'{root}@{first}', title='Override', confirm=True))['status'] == 'updated'
    # A preserved override can be present in an otherwise following copy.
    stored, = ctx.store.exceptions_for(root)
    for eid in (root, stored['id']):
        ctx.store.update_event(eid, {'link_state': links.FOLLOWING})
    old = ctx.store.get_event(root)
    with ctx.store.transaction() as tx:
        result = _stage_sync_copy(tx, tx.sync_basis(cid), root, [
            ('update', root, {k: model.iso_utc(model.parse_stored(old[k]) + timedelta(days=7))
                              for k in ('start_utc', 'end_utc')}, 'all'),
            ('update', f'{root}@{other}', {'title': 'Other override'}, 'this'),
            ('update', f'{root}@{second}', {'title': 'Moved override'}, 'this'),
        ])
        assert result['status'] == 'ok', result
    ctx.store = Store(ctx.state_dir)
    master, rekey, previous, last = ctx.store.open_intents()
    payload = json.loads(last['payload_json'])
    assert {master['id'], rekey['id'], previous['id']} == {payload['after_intent_id'], *payload['prior_intent_ids']}
    for item in (master, rekey):
        ctx.store.settle_intent(item['id'], 'done')
    ctx.store.settle_intent(previous['id'], 'failed')
    assert ops._blocked_by(ctx.store, last)['id'] == previous['id']


@pytest.mark.parametrize('scope', ['all', 'following'])
def test_address_preservation_rejects_colliding_detached_slots(tmp_path, scope):
    if scope == 'all':
        ctx = context(tmp_path, 'Europe/Paris')
        master = json.loads(tools.cal_create(ctx, title='Series', availability='soft', start='2031-03-29T20:30',
            duration_min=10, rrule='FREQ=HOURLY;COUNT=16', confirm=True))['event']
        server = FakeCalDAV()
    else:
        ctx, _, master, server, _ = make_follow_series(tmp_path, '2031-03-29T20:30', duration=10,
                                                      rrule='FREQ=HOURLY;COUNT=16')
    eid = master['id']
    slots = ('2031-03-30T02:30:00+00:00', '2031-03-30T03:30:00+00:00')  # 04:30 and 05:30 wall time
    for n, slot in enumerate(slots):
        assert json.loads(tools.cal_update(ctx, id=f'{eid}@{slot}', title=f'Distinct {n}', confirm=True))['status'] == 'updated'
    rows = ctx.store.get_event(eid), ctx.store.exceptions_for(eid)
    resources = dict(server.resources)
    server.calls.clear()
    cut = eid if scope == 'all' else eid + '@2031-03-29T19:30:00+00:00'  # 20:30 wall time, before the jump
    result = json.loads(tools.cal_update(ctx, id=cut, scope=scope, start='2031-03-29T18:30', confirm=True))
    assert result['status'] == 'argument_required' and 'overlapping occurrence identities' in result['message'], result
    assert (ctx.store.get_event(eid), ctx.store.exceptions_for(eid)) == rows
    assert server.resources == resources and not server.calls and not ctx.store.open_intents()
    result = json.loads(tools.cal_update(ctx, id=cut, scope=scope, start='2031-03-29T19:30', confirm=True))
    assert result['status'] == 'updated', result
    saved = [ctx.store.get_event(exc['id']) for exc in rows[1]]
    assert [exc['recurrence_id'] for exc in saved] == ['2031-03-30T01:30:00+00:00', *slots[:1]]
    assert saved[0]['master_id'] == saved[1]['master_id']
    assert (saved[0]['master_id'] == eid) == (scope == 'all')


def test_address_preservation_ordinary_failed_edit_does_not_block_new_reply(tmp_path):
    login, guest = 'fixture@example.test', 'guest@example.test'
    ctx, _, master, server, adapter = make_follow_series(tmp_path, '2031-03-23T01:15', login=login)
    address = master['id'] + '@2031-03-30T00:15:00+00:00'
    assert json.loads(tools.cal_update(ctx, id=address, attendees=[{'email': login, 'status': 'tentative'},
        {'email': guest, 'status': 'accepted'}], confirm=True))['status'] == 'updated'

    def reject(method, href, body=None, headers=None):
        if method == 'PUT':
            raise ops.ProviderError('forbidden', 'ordinary edit refused', 403)
        return server.request(method, href, body, headers)

    adapter._request = reject
    assert json.loads(tools.cal_update(ctx, id=address, title='Ordinary title', confirm=True))['status'] == 'failed'
    adapter._request = server.request
    assert json.loads(tools.cal_update(ctx, id=address, response='accepted', confirm=True))['status'] == 'updated'
    wire, etag = server.resources[master['href']]
    _, override = providers.ics_to_rows(wire, master['calendar_id'], master['href'], etag, ctx.tz)
    assert {a['email']: a['status'] for a in json.loads(override['attendees_json'])} == {login: 'accepted', guest: 'accepted'}


def test_copy_follow_keeps_offline_birth_identity_and_payload(tmp_path):
    ctx, source, _ = floating_context(tmp_path, 'floating')
    cid = add_external_calendar(ctx.store, 'offline', 'busy')
    ctx.providers = OneAdapterProviders(None)
    result = json.loads(tools.cal_update(ctx, id=source['id'], calendars=[source['calendar_id'], cid], scope='all', confirm=True))
    copy = ctx.store.get_event(result['reassign']['added'][0]['event_id'])
    birth, = ctx.store.intents_for_event(copy['id'])
    assert birth['state'] == 'pending'
    ctx.store.update_event(copy['id'], {'time_kind': '', 'link_state': links.DIVERGED})
    json.loads(tools.cal_update(ctx, id=copy['id'], link_action='follow', scope='all', confirm=True))
    current = ctx.store.get_event(copy['id'])
    assert current['time_kind'] == 'floating'
    assert (current['uid'], current['id']) == (copy['uid'], copy['id'])
    retained = next(intent for intent in ctx.store.intents_for_event(copy['id']) if intent['id'] == birth['id'])
    assert retained['payload_json'] == birth['payload_json'] and retained['state'] == birth['state']


@pytest.mark.parametrize('mode', ['full', 'busy'])
def test_google_copy_and_follow_keep_the_actual_zoned_wire(tmp_path, mode):
    ctx, source, copy, server = linked_context(tmp_path, 'floating', 'google', mode)
    ctx.tz = model.get_tz('America/New_York')
    calls = list(server.calls)
    visible = json.loads(tools.cal_events(ctx, start='2026-10-25', end='2026-10-26'))['events']
    times = {event['calendar_id']: event['start'] for event in visible}
    assert times[source['calendar_id']].endswith('09:00:00-04:00')
    assert times[copy['calendar_id']].endswith('04:00:00-04:00')
    assert server.calls == calls  # Owner-zone/display changes never move the provider event.
    availability = json.loads(tools.cal_free(ctx, start='2026-10-25T00:00', end='2026-10-26T00:00',
        duration_min=30, working_hours='00:00-23:59', max_slots=10))
    assert availability['availability_complete']
    for event in visible:
        start, end = model.parse_stored(event['start']), model.parse_stored(event['end'])
        assert not any(model.parse_stored(slot['start']) < end and start < model.parse_stored(slot['end'])
                       for slot in availability['slots'])
    assert server.calls == calls
    assert copy['time_kind'] == 'absolute'
    ctx.store.update_event(copy['id'], {'link_state': links.DIVERGED, 'time_kind': ''})
    result = json.loads(tools.cal_update(ctx, id=copy['id'], link_action='follow', scope='all', confirm=True))
    assert result['status'] == 'ok', result
    adapter = ctx.providers.adapter_for(copy['account_id'])
    reconcile_calendar(ctx.store, ctx.providers, adapter, ctx.store.get_calendar(copy['calendar_id']), ctx.tz)
    saved = ctx.store.get_event(copy['id'])
    assert (saved['time_kind'], saved['link_state']) == ('absolute', links.FOLLOWING)
    wire = server.events[saved['external_id']]
    parsed = providers_google.gevent_to_row(wire, copy['calendar_id'], ctx.tz)
    assert parsed['start_utc'] == saved['start_utc'] and parsed['tz'] == saved['tz']


@pytest.mark.parametrize('source_kind', ['floating', 'absolute'])
def test_caldav_follow_changes_master_and_override_wire_kind(tmp_path, source_kind):
    ctx, source, copy, server = linked_context(tmp_path, 'tzid' if source_kind == 'floating' else 'floating', 'caldav', 'full', override=True)
    for row in [source] + ctx.store.exceptions_for(source['id']):
        ctx.store.update_event(row['id'], {'time_kind': source_kind})
    ctx.store.update_event(copy['id'], {'link_state': links.DIVERGED})
    result = json.loads(tools.cal_update(ctx, id=copy['id'], link_action='follow', scope='all', confirm=True))
    assert result['status'] == 'ok', result
    run_open_intents(ctx, 2)
    wire, etag = server.resources[copy['href']]
    parsed = providers.ics_to_rows(wire, copy['calendar_id'], copy['href'], etag, ctx.tz)
    assert len(parsed) == 2 and {row['time_kind'] for row in parsed} == {source_kind}
    for row in [copy] + ctx.store.exceptions_for(copy['id']):
        saved = ctx.store.get_event(row['id'])
        assert saved['time_kind'] == source_kind and saved['link_state'] == links.FOLLOWING
    assert_visible_times_match(ctx, source, copy)


@pytest.mark.parametrize('edited', [False, True])
def test_legacy_type_enrichment_alone_does_not_diverge_copy(tmp_path, edited):
    ctx, source, copy, server = linked_context(tmp_path, 'tzid', 'caldav', 'full')
    ctx.store.update_event(copy['id'], {'time_kind': ''})
    if edited:
        server.edit(copy['href'], lambda cal: cal.walk('VEVENT')[0].__setitem__('SUMMARY', 'Remote change'))
    adapter = ctx.providers.adapter_for(copy['account_id'])
    reconcile_calendar(ctx.store, ctx.providers, adapter, ctx.store.get_calendar(copy['calendar_id']), ctx.tz)
    saved = ctx.store.get_event(copy['id'])
    assert saved['time_kind'] == 'absolute'
    assert saved['link_state'] == (links.DIVERGED if edited else links.FOLLOWING)
    assert ctx.store.get_event(source['id'])['title'] == source['title']


@pytest.mark.parametrize('representation,path,concurrent', [
    ('tzid', 'feed', ''), ('floating', 'feed', ''), ('tzid', 'follow', ''), ('tzid', 'create', ''),
    ('tzid', 'feed', 'before_read'), ('tzid', 'feed', 'after_read'),
])
def test_google_linked_occurrence_pins_wire_fields_and_etag(tmp_path, representation, path, concurrent):
    import icalendar
    ctx, source, copy, server = linked_context(tmp_path, representation, 'google', 'full')
    adapter = ctx.providers.adapter_for(source['account_id'])
    source_server = adapter._request.__self__
    calendar = ctx.store.get_calendar(source['calendar_id'])
    if path == 'create':
        created = json.loads(tools.cal_create(ctx, title='Created series', start='2026-10-24T09:00', duration_min=60,
            rrule='FREQ=DAILY;COUNT=5', calendars=[source['calendar_id'], copy['calendar_id']], confirm=True))
        assert created['status'] == 'created', created
        source = ctx.store.get_event(created['event']['id'])
        copy = next(row for row in ctx.store.group_masters(source['link_group_id']) if row['id'] != source['id'])
        reconcile_calendar(ctx.store, ctx.providers, adapter, calendar, ctx.tz)
        run_open_intents(ctx, 2)
        copy = ctx.store.get_event(copy['id'])
    slot = datetime(2026, 10, 25, 9, tzinfo=ctx.tz)
    key = model.iso_utc(slot)
    ext = copy['external_id'] + '_' + model.parse_stored(key).strftime('%Y%m%dT%H%M%SZ')
    server.events[ext] = {**server.events[copy['external_id']], 'id': ext, 'etag': server._etag(),
        'start': {'dateTime': slot.isoformat(), 'timeZone': 'Europe/Berlin'},
        'end': {'dateTime': (slot + timedelta(hours=1)).isoformat(), 'timeZone': 'Europe/Berlin'},
        'originalStartTime': {'dateTime': slot.isoformat()}, 'recurringEventId': copy['external_id']}
    server.events[ext].pop('recurrence', None)
    assert 'time_kind' not in providers_google.gevent_to_row(server.events[ext], copy['calendar_id'], ctx.tz)
    # Equal-ETag type enrichment is local to its source, so a created copy may retain the default absolute kind.
    assert copy['time_kind'] in ('', 'absolute') if path == 'create' else copy['time_kind'] == 'absolute'
    before_intents = ctx.store.intents_for_event(copy['id'])
    if concurrent == 'before_read':
        server.events[ext].update(summary='Another client', etag=server._etag())
    pinned_etag = server.events[ext]['etag']
    google = ctx.providers.adapter_for(copy['account_id'])
    request = google._request
    races = []
    def race(method, *args, **kwargs):
        if concurrent == 'after_read' and method == 'PATCH':
            races.append(True)
            server.events[ext].update(summary='Another client', etag=server._etag())
        return request(method, *args, **kwargs)
    google._request = race
    def moved_occurrence(cal):
        event = icalendar.Event()
        event.add('UID', source['uid'])
        event.add('SUMMARY', 'Moved at source')
        native_slot = slot.replace(tzinfo=None) if representation == 'floating' else slot
        event.add('RECURRENCE-ID', native_slot)
        event.add('DTSTART', native_slot + timedelta(hours=3))
        event.add('DTEND', native_slot + timedelta(hours=4))
        cal.add_component(event)
    source_server.edit(source['href'], moved_occurrence)
    if path == 'follow':
        ctx.store.update_event(copy['id'], {'link_state': links.DIVERGED})
    call_count = len(server.calls)
    reconcile_calendar(ctx.store, ctx.providers, adapter, calendar, ctx.tz)
    if path == 'follow':
        assert not ctx.store.exceptions_for(copy['id'])
        json.loads(tools.cal_update(ctx, id=copy['id'], link_action='follow', scope='all', confirm=True))
    run_open_intents(ctx, 2)
    child, = ctx.store.exceptions_for(copy['id'])
    intent, = ctx.store.intents_for_event(child['id'])
    assert child['recurrence_id'] == key and child['master_id'] == copy['id']
    assert child['link_group_id'] == source['link_group_id']
    assert all(ctx.store.get_intent(item['id']) == item for item in before_intents)
    assert (intent['state'], child['sync_state']) == (('conflict', 'conflict') if concurrent else ('done', 'synced'))
    assert server.events[ext]['summary'] == ('Another client' if concurrent else 'Moved at source')
    if concurrent == 'before_read':
        assert not any(call[0] == 'PATCH' for call in server.calls[call_count:])
    else:
        assert intent['expected_etag'] == pinned_etag
        assert bool(races) == (concurrent == 'after_read')
        if not concurrent:
            assert model.parse_stored(server.events[ext]['start']['dateTime']) == slot + timedelta(hours=3)


@pytest.mark.parametrize('availability', [model.AVAIL_BUSY, model.AVAIL_SOFT, model.AVAIL_FREE])
@pytest.mark.parametrize('shift_hours', [0, 6])
def test_linked_busy_dedup_keeps_distinct_intervals_and_availability(availability, shift_hours):
    start = datetime(2026, 11, 26, 9, tzinfo=model.get_tz('UTC'))
    end = start + timedelta(hours=1)
    source = {'link_group_id': 'group', 'occurrence_start_utc': model.iso_utc(start),
        'start_utc': model.iso_utc(start), 'end_utc': model.iso_utc(end), 'availability': availability, 'title': 'Meeting'}
    delta = timedelta(hours=shift_hours)
    copy = {**source, 'start_utc': model.iso_utc(start+delta), 'end_utc': model.iso_utc(end+delta)}
    cancelled = {**source, 'status': 'cancelled', 'start_utc': model.iso_utc(start-delta)}
    expected = [(start, end)] + ([(start+delta, end+delta)] if shift_hours else [])
    for rows in ([cancelled, source, copy], [cancelled, copy, source]):
        hard, soft = ops.busy_intervals(rows)
        assert hard == (expected if availability == model.AVAIL_BUSY else [])
        assert sorted(soft) == ([(s, e, 'Meeting') for s, e in expected] if availability == model.AVAIL_SOFT else [])


def google_first_write_context(tmp_path, *, hidden=False):
    ctx = context(tmp_path, 'UTC')
    cid = add_google_calendar(ctx.store)
    server = FakeGoogle()
    adapter = server.attach(providers_google.GoogleAdapter('owner@example.test', 'token', 'refresh',
        model.now_utc() + timedelta(days=1), 'client', '', None))
    ctx.providers = OneAdapterProviders(adapter)
    created = json.loads(tools.cal_create(ctx, title='Series', start=_day(2).isoformat(), duration_min=60,
        rrule='FREQ=DAILY;COUNT=5', calendars=[cid], description='Original details', location='Original room',
        attendees=['old@example.test'], reminders=[15], hidden=hidden, confirm=True))
    assert created['status'] == 'created', created
    # An accepted newer provider snapshot supplies canonical guest metadata.
    created_row = ctx.store.get_event(created['event']['id'])
    server.events[created_row['external_id']]['etag'] = server._etag()
    reconcile_calendar(ctx.store, ctx.providers, adapter, ctx.store.get_calendar(cid), ctx.tz)
    row = ctx.store.get_event(created['event']['id'])
    ext, addressed = instance(ctx, server, row['id'])
    return ctx, row, server, ext, addressed


@pytest.mark.parametrize('field,new_value,canonical,empty', [
    ('description', 'New details', 'description', ''), ('location', 'New room', 'location', ''),
    ('attendees', ['new@example.test'], 'attendees_json', '[]'), ('reminders', [30], 'reminders_json', '[]'),
])
@pytest.mark.parametrize('deleted_at_provider', [False, True])
def test_google_first_pin_retains_deleted_wire_field_conflicts(tmp_path, field, new_value, canonical, empty, deleted_at_provider):
    ctx, row, server, ext, addressed = google_first_write_context(tmp_path)
    assert row[canonical] != empty
    server.down = True
    result = json.loads(tools.cal_update(ctx, id=addressed, confirm=True, **{field: new_value}))
    assert result['status'] == 'pending', result
    server.down = False
    if deleted_at_provider:
        server.events[ext].pop(field)
        server.events[ext]['etag'] = server._etag()
    observed = providers_google.gevent_to_row(server.events[ext], row['calendar_id'], ctx.tz)
    assert canonical in observed  # Missing raw fields are empty values, not missing canonical fields.
    assert observed[canonical] == (empty if deleted_at_provider else row[canonical])
    expected_etag = server.events[ext]['etag']
    adapter = ctx.providers.adapter_for('')
    request, sent = adapter._request, []
    def record(method, path, params=None, body=None, headers=None, **kwargs):
        if method == 'PATCH':
            sent.append((dict(body), dict(headers)))
        return request(method, path, params, body, headers, **kwargs)
    adapter._request = record
    run_open_intents(ctx, 2)
    child, = ctx.store.exceptions_for(row['id'])
    intent, = ctx.store.intents_for_event(child['id'])
    assert (intent['state'], child['sync_state']) == (('conflict', 'conflict') if deleted_at_provider else ('done', 'synced'))
    if deleted_at_provider:
        assert not sent and field not in server.events[ext]
        assert not intent['expected_etag']
    else:
        assert len(sent) == 1 and sent[0][1] == {'If-Match': expected_etag}
        assert intent['expected_etag'] == expected_etag
        expected = ([{'email': 'new@example.test'}] if field == 'attendees' else
                    {'useDefault': False, 'overrides': [{'method': 'popup', 'minutes': 30}]} if field == 'reminders' else new_value)
        assert sent[0][0][field] == server.events[ext][field] == expected


@pytest.mark.parametrize('hidden', [False, True])
@pytest.mark.parametrize('remote_status', ['confirmed', 'omitted', 'cancelled'])
def test_google_first_pin_local_visibility_keeps_status_and_widget_filtering(tmp_path, hidden, remote_status):
    ctx, row, server, ext, addressed = google_first_write_context(tmp_path, hidden=not hidden)
    if remote_status == 'omitted':
        server.events[ext].pop('status')
    else:
        server.events[ext]['status'] = remote_status
    server.events[ext]['visibility'] = 'private'  # Google privacy is unrelated to local display hiding.
    expected_etag = server.events[ext]['etag']
    before = len(server.calls)
    result = json.loads(tools.cal_update(ctx, id=addressed, hidden=hidden, confirm=True))
    run_open_intents(ctx, 2)
    child, = ctx.store.exceptions_for(row['id'])
    intent, = ctx.store.intents_for_event(child['id'])
    assert child['visibility'] == ('hidden' if hidden else 'shown')
    assert ctx.store.get_event(row['id'])['visibility'] == row['visibility']
    assert server.events[ext]['visibility'] == 'private'
    if remote_status == 'cancelled':
        assert result['status'] == child['sync_state'] == intent['state'] == 'conflict'
        assert not any(call[0] == 'PATCH' for call in server.calls[before:])
    else:
        assert result['status'] == 'updated' and (child['sync_state'], intent['state']) == ('synced', 'done')
        assert intent['expected_etag'] == expected_etag
        # Exercise the widget's actual agenda projection without starting a browser.
        day = _day(3).date().isoformat()
        shown = routes.agenda_payload(ctx, 'day', day, [row['calendar_id']], True)
        normal = routes.agenda_payload(ctx, 'day', day, [row['calendar_id']], False)
        assert [event['id'] for event in shown['events']] == [child['id']]
        assert shown['events'][0]['visibility'] == child['visibility']
        assert [event['id'] for event in normal['events']] == ([] if hidden else [child['id']])
        assert bool(normal['hidden_busy']) == hidden
