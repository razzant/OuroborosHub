"""Google's "this and following" split, synced: one Google instance ID, one stored meeting.

Google ends series A and starts series B; an instance of A past the cut keeps its ID and names B. Calendar 2.2.0
imported it under B and kept A's override, which A still listed outside its new end. These tests use an in-memory
Google change feed with synthetic events; no account, token or network. ``calendar_2_2_0`` reproduces that version.
"""
import json
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest

from test_calendar_provider_divergence import _day, run_open_intents
from test_calendar_round2 import Channel, add_local_calendar
from test_held_google_instances import (_moved_kept_date, add_second_google_calendar, cancelled, free, google_feed,
                                        instance, listed, meeting, pull, series, update, writes_since)
from model import AVAIL_SOFT, get_tz
from providers_google import gevent_to_row
from scripts import worker
import google_split
import links
import ops
import tools
import work_source
import reminders as rem

WEEK = timedelta(days=7)
MOVED = ('Weekly sync', '13:00', '14:00')


@contextmanager
def calendar_2_2_0():
    """The companion as Calendar 2.2.0 read a split: the instance imported under its new series, nothing settled."""
    saved = google_split.rebind, google_split.settle, google_split.exact_reads
    google_split.rebind = lambda *args, **kwargs: True
    google_split.settle = lambda *args, **kwargs: None
    google_split.exact_reads = lambda *args, **kwargs: {}
    try:
        yield
    finally:
        google_split.rebind, google_split.settle, google_split.exact_reads = saved


def split(server, parent, cut):
    """Google's "this and following" at ``cut``: the series ends before it, a new one starts there, and the
    instances from the cut on keep their IDs and name the new series."""
    item = server.events[parent]
    rule = ';'.join(part for part in item['recurrence'][0][len('RRULE:'):].split(';') if not part.startswith(('UNTIL=', 'COUNT=')))
    server.put({**item, 'recurrence': ['RRULE:' + rule + ';UNTIL=' + (cut - timedelta(seconds=1)).strftime('%Y%m%dT%H%M%SZ')]})
    new = parent.split('_R')[0] + '_R' + cut.strftime('%Y%m%dT%H%M%S')
    server.put({**series(new, cut, rule), 'summary': item['summary']})
    for other in list(server.events.values()):
        original = (other.get('originalStartTime') or {}).get('dateTime')
        if other.get('recurringEventId') == parent and original and datetime.fromisoformat(original) >= cut:
            server.put({**other, 'recurringEventId': new})
    return new


def moved_date(ctx, cid, server, week=2, *, muted=False):
    """A weekly series from ``first`` whose date in ``week`` Google moved 11:00 → 13:00, read once."""
    first = _day(5, 11)
    original = first + week * WEEK
    item = instance('weekly', original, original + timedelta(hours=2))
    if muted:   # Ouroboros delivers this calendar's notices, so its writes mute Google's own alarms
        item['reminders'] = {'useDefault': False, 'overrides': []}
    server.put(series('weekly', first, 'FREQ=WEEKLY'))
    server.put(item)
    pull(ctx, cid)
    return first, original, item['id']


def left_by_2_2_0(ctx, cid, server, splits, **kwargs):
    """``splits`` Google splits before the moved date, each read by Calendar 2.2.0: a copy under every series."""
    first, original, eid = moved_date(ctx, cid, server, week=splits + 1, **kwargs)
    parent = 'weekly'
    with calendar_2_2_0():
        for week in range(1, splits + 1):
            parent = split(server, parent, first + week * WEEK)
            pull(ctx, cid)
    return original - timedelta(hours=11), original, eid, parent


def copies(ctx, cid, eid):
    return google_split._instance_copies(ctx.store, cid, eid)


def homes(ctx, cid, eid):
    """The Google series each live stored copy of the instance stands in."""
    return sorted(ctx.store.get_event(c['master_id'] or c['kept_master'])['external_id'] for c in copies(ctx, cid, eid))


def event_reads(server, since=0):
    """Exact reads of single events (not listings) since call ``since``."""
    return [urllib.parse.unquote(path.rsplit('/', 1)[-1]) for method, path, _, _ in server.calls[since:]
            if method == 'GET' and path.count('/') == 4]


def test_copies_left_by_three_google_splits_heal_on_an_empty_read_with_one_exact_read():
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 3)
    # Unrelated: another series with its own moved date and a one-off meeting that day ...
    server.put({**series('standup', day - WEEK + timedelta(hours=9), 'FREQ=WEEKLY'), 'summary': 'Standup'})
    standup = server.put(instance('standup', day + timedelta(hours=9), day + timedelta(hours=9, minutes=30), title='Standup'))
    server.put(meeting('lunch', day + timedelta(hours=16), 'Lunch'))
    with calendar_2_2_0():
        pull(ctx, cid)
    # ... and another calendar of the account holding the same instance ID twice; it is not read here.
    work = add_second_google_calendar(ctx.store)
    masters = {parent: ctx.store.insert_provider_master(gevent_to_row(server.events[parent], work, get_tz('UTC')))['id']
               for parent in ('weekly', last)}
    untouched = [ctx.store.insert_provider_exception(
        masters[parent], gevent_to_row({**server.events[eid], 'recurringEventId': parent}, work, get_tz('UTC')))['id']
        for parent in ('weekly', last)]
    untouched += [*masters.values(), *(ctx.store.find_by_external(cid, external_id=i)['id'] for i in ('standup', 'lunch')),
                  *(c['id'] for c in copies(ctx, cid, standup['id']))]
    before = {i: ctx.store.get_event(i) for i in untouched}
    others = [('Standup', '09:30', '10:30'), ('Lunch', '16:00', '17:00')]
    assert len(set(homes(ctx, cid, eid))) == 4
    assert listed(ctx, day, calendars=[cid]) == [others[0], MOVED, MOVED, MOVED, MOVED, others[1]]
    calls, intents = len(server.calls), ctx.store.open_intents()
    report = pull(ctx, cid)                     # an ordinary read: Google has nothing new to say
    assert report['status'] == 'ok' and not report.get('parse_errors')
    assert [(method, path.rsplit('/', 1)[-1]) for method, path, _, _ in server.calls[calls:]] == [('GET', 'events'), ('GET', eid)]
    assert homes(ctx, cid, eid) == [last]
    assert listed(ctx, day, calendars=[cid]) == [others[0], MOVED, others[1]]
    assert {i: ctx.store.get_event(i) for i in untouched} == before
    assert ctx.store.get_sync_state(cid)['cursor'] and ctx.store.open_intents() == intents
    with ctx.store._conn() as c:   # the retired copies stay as history
        assert c.execute('SELECT COUNT(*) FROM events WHERE calendar_id=? AND external_id=? AND deleted_at IS NOT NULL',
                         (cid, eid)).fetchone()[0] == 3
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [] and homes(ctx, cid, eid) == [last]


def test_a_fresh_split_keeps_one_copy_with_its_sent_notice_and_settings_and_so_does_its_return():
    ctx, cid, server = google_feed()
    ctx.store.set_setting(rem.MODE_KEY, {cid: True})   # «напоминает Уроборос» for this Google calendar
    first, original, eid = moved_date(ctx, cid, server, muted=True)
    day, at = original - timedelta(hours=11), original + timedelta(hours=2) - timedelta(minutes=10)
    (before,) = copies(ctx, cid, eid)
    assert update(ctx, id=before['id'], reminders=[10])['status'] in ('updated', 'pending')
    run_open_intents(ctx)
    pull(ctx, cid)
    ctx.store.update_event(before['id'], {'availability': AVAIL_SOFT})   # «обычно»: listed, not busy
    channel = Channel()
    rem.plan(ctx.store, lambda start, end: ctx.occurrences(start, end), now=at)
    assert rem.deliver_due(ctx.store, channel, ctx.tz, now=at)['sent'] == 1
    hours, calls = free(ctx, day), len(server.calls)
    new = split(server, 'weekly', first + WEEK)
    assert not pull(ctx, cid).get('parse_errors')
    (copy,) = copies(ctx, cid, eid)
    assert ctx.store.get_event(copy['master_id'])['external_id'] == new and copy['id'] != before['id']
    assert json.loads(copy['reminders_json']) == [10] and copy['availability'] == AVAIL_SOFT
    assert listed(ctx, day) == [MOVED] and free(ctx, day) == hours
    rem.plan(ctx.store, lambda start, end: ctx.occurrences(start, end), now=at)
    assert rem.deliver_due(ctx.store, channel, ctx.tz, now=at)['sent'] == 0 and len(channel.sent) == 1
    # The organizer undoes the split: the old series runs on, the new one is gone, the date names the old one again.
    server.put({**server.events['weekly'], 'recurrence': ['RRULE:FREQ=WEEKLY']})
    server.put({'id': new, 'status': 'cancelled'})
    server.put({**server.events[eid], 'recurringEventId': 'weekly'})
    pull(ctx, cid)
    (back,) = copies(ctx, cid, eid)
    assert ctx.store.get_event(back['master_id'])['external_id'] == 'weekly'
    assert json.loads(back['reminders_json']) == [10] and back['availability'] == AVAIL_SOFT
    assert listed(ctx, day) == [MOVED] and free(ctx, day) == hours
    rem.plan(ctx.store, lambda start, end: ctx.occurrences(start, end), now=at)
    assert rem.deliver_due(ctx.store, channel, ctx.tz, now=at)['sent'] == 0 and len(channel.sent) == 1
    assert writes_since(server, calls) == []


@pytest.mark.parametrize('arrival', ['fresh', 'healed'])
@pytest.mark.parametrize('own_copy', [False, True], ids=['attached', 'waiting'])
def test_a_received_date_keeps_its_record_and_moves_to_the_series_google_names(arrival, own_copy, monkeypatch):
    ctx, cid, server = google_feed()
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='busy')
    day = _day(5, 0) + 2 * WEEK
    record, original = _moved_kept_date(ctx, cid, server, day)
    if own_copy:   # a copy of its own elsewhere keeps the date a separate record waiting at its series' slot
        assert update(ctx, id=record['id'], calendars=[cid, mirror])['status'] == 'updated'
    server.put(series('weekly', original - 2 * WEEK, 'FREQ=WEEKLY'))
    pull(ctx, cid)
    assert listed(ctx, day, calendars=[cid]) == [MOVED]
    calls = len(server.calls)
    if arrival == 'healed':
        with calendar_2_2_0():
            new = split(server, 'weekly', original - WEEK)
            pull(ctx, cid)
        # The simulated 2.2.0 pull left the old binding. The current reader already suppresses
        # a second virtual hour, but cannot retire a second stored copy until Google confirms it.
        held = ctx.store.get_event(record['id'])
        assert ctx.store.get_event(held['kept_master'])['external_id'] == 'weekly'
        assert len(copies(ctx, cid, record['external_id'])) == (1 if own_copy else 2)
        assert listed(ctx, day, calendars=[cid]) == ([MOVED] if own_copy else [MOVED, MOVED])
        calls = len(server.calls)
        pull(ctx, cid)
        assert event_reads(server, calls) == [record['external_id']]
    else:
        new = split(server, 'weekly', original - WEEK)
        pull(ctx, cid)
        assert event_reads(server, calls) == []
    moved = ctx.store.get_event(record['id'])
    target = ctx.store.find_by_external(cid, external_id=new)['id']
    assert moved['kept_master'] == target and moved['master_id'] == ('' if own_copy else target)
    assert [c['id'] for c in copies(ctx, cid, record['external_id'])] == [record['id']]
    assert listed(ctx, day, calendars=[cid]) == [MOVED]
    if own_copy:
        assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [('13:00', '14:00')]
    assert writes_since(server, calls) == []
    expanded = []   # a record in the series it names costs an ordinary sync no recurrence expansion
    monkeypatch.setattr(google_split, '_generates', lambda *args: expanded.append(args))
    pull(ctx, cid)
    assert expanded == [] and [c['id'] for c in copies(ctx, cid, record['external_id'])] == [record['id']]


def test_received_date_waits_under_its_own_id_when_new_master_arrives_later():
    ctx, cid, server = google_feed()
    day = _day(5, 0) + 2 * WEEK
    record, original = _moved_kept_date(ctx, cid, server, day)
    server.put(series('weekly', original - 2 * WEEK, 'FREQ=WEEKLY'))
    pull(ctx, cid)
    calls = len(server.calls)
    new = split(server, 'weekly', original - WEEK)
    parent = server.events.pop(new)
    server.changed.remove(new)
    pull(ctx, cid)
    (held,) = copies(ctx, cid, record['external_id'])
    assert held['id'] == record['id'] and not held['master_id'] and not held['kept_master']
    assert listed(ctx, day) == [MOVED]
    server.put(parent)
    pull(ctx, cid)
    (joined,) = copies(ctx, cid, record['external_id'])
    assert joined['id'] == record['id'] and joined['master_id'] == ctx.store.find_by_external(cid, external_id=new)['id']
    assert listed(ctx, day) == [MOVED] and not writes_since(server, calls)


@pytest.mark.parametrize('retire', [False, True])
def test_target_slot_of_another_event_cannot_receive_a_split_date(retire):
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    new = split(server, 'weekly', first + WEEK)
    server.changed.remove(eid)
    server.put({**instance(new, original, title='Other event'), 'id': 'distinct'})
    pull(ctx, cid)
    before = copies(ctx, cid, 'distinct') + copies(ctx, cid, eid)
    assert len(before) == 2
    server.changed = [eid]
    if retire:
        server.put({'id': 'weekly', 'status': 'cancelled'})
    report = pull(ctx, cid)
    assert any('another event' in gap for gap in report['parse_errors'])
    assert copies(ctx, cid, 'distinct') + copies(ctx, cid, eid) == before
    pull(ctx, cid)   # a point read may not replace another meeting either
    assert copies(ctx, cid, 'distinct') + copies(ctx, cid, eid) == before


@pytest.mark.parametrize('older_splits', [0, 2])
def test_an_exact_read_can_finish_import_when_a_split_delta_omitted_the_version(older_splits):
    ctx, cid, server = google_feed()
    day, original, eid, latest = left_by_2_2_0(ctx, cid, server, older_splits)
    old = homes(ctx, cid, eid)
    assert len(set(old)) == older_splits + 1
    new = split(server, latest, original)
    version = server.events[eid].pop('etag')
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == old
    server.events[eid]['etag'] = version   # no new delta
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid] and not writes_since(server, calls)
    assert homes(ctx, cid, eid) == [new] and listed(ctx, day) == [MOVED]


@pytest.mark.parametrize('draft', [False, True])
def test_an_exact_read_keeps_the_live_date_before_its_new_series_arrives(draft):
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    day = original - timedelta(hours=11)
    (old,) = copies(ctx, cid, eid)
    new = split(server, 'weekly', first + WEEK)
    parent = server.events.pop(new)
    server.changed.remove(new)
    version = server.events[eid].pop('etag')  # the split feed names the new series without a complete version
    pull(ctx, cid)
    assert copies(ctx, cid, eid) == [old] and listed(ctx, day) == [MOVED]
    server.events[eid]['etag'] = version  # only an exact read can see the complete version
    if draft:
        ctx.store.set_setting('widget_draft', {'event': {'id': old['id']}, 'inputs': {'title': 'Unsent edit'}})
        calls = len(server.calls)
        pull(ctx, cid)
        assert event_reads(server, calls) == [] and copies(ctx, cid, eid) == [old]
        ctx.store.delete_setting('widget_draft')
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid] and ctx.store.get_event(old['id'])['deleted_at']
    (held,) = copies(ctx, cid, eid)
    assert not held['master_id'] and not held['kept_master'] and held['etag'] == version
    assert listed(ctx, day) == [MOVED]
    server.put(parent)
    pull(ctx, cid)
    (joined,) = copies(ctx, cid, eid)
    assert joined['id'] == held['id'] and homes(ctx, cid, eid) == [new] and listed(ctx, day) == [MOVED]
    assert writes_since(server, calls) == []


@pytest.mark.parametrize('arrival', ['together', 'new_first', 'old_first'])
def test_an_exact_read_remembers_a_plain_date_when_neither_series_has_arrived(arrival):
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    day = original - timedelta(hours=11)
    (old,) = copies(ctx, cid, eid)
    unchanged = server.events['weekly']
    new = split(server, 'weekly', first + WEEK)
    ended, parent = server.events['weekly'], server.events.pop(new)
    server.events['weekly'], server.changed = unchanged, [eid]
    server.events[eid].pop('etag')
    pull(ctx, cid)
    assert copies(ctx, cid, eid) == [old]
    server.events[eid].update(etag=server._etag(), start={'dateTime': (original + timedelta(hours=4)).isoformat()},
                              end={'dateTime': (original + timedelta(hours=5)).isoformat()})
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid]
    (waiting,) = copies(ctx, cid, eid)
    assert waiting['id'] == old['id'] and waiting['etag'] == old['etag'] and listed(ctx, day) == [MOVED]
    assert json.loads(waiting['raw_payload'])['recurringEventId'] == new
    calls = len(server.calls)
    for _ in range(google_split.TWIN_RETRIES + 1):
        pull(ctx, cid)
    if arrival != 'together':
        server.put(parent if arrival == 'new_first' else ended)
        pull(ctx, cid)
    assert event_reads(server, calls) == [] and copies(ctx, cid, eid) == [waiting]
    assert listed(ctx, day) == [MOVED]
    if arrival != 'new_first':
        server.put(parent)
    if arrival != 'old_first':
        server.put(ended)
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid] and writes_since(server, calls) == []
    assert homes(ctx, cid, eid) == [new] and ctx.store.get_event(old['id'])['deleted_at']
    assert listed(ctx, day) == [('Weekly sync', '15:00', '16:00')]
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == []


def test_an_exact_read_joins_a_loose_legacy_record_to_the_series_it_names_now():
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    day = original - timedelta(hours=11)
    (old,) = copies(ctx, cid, eid)
    with calendar_2_2_0():
        middle = split(server, 'weekly', first + WEEK)
        server.events.pop(middle)
        server.changed.remove(middle)
        pull(ctx, cid)  # 2.2.0 keeps the plain override under A and imports the same date loose under absent B
    (loose,) = [c for c in copies(ctx, cid, eid) if c['id'] != old['id']]
    assert not loose['master_id'] and not loose['kept_master']
    last = 'weekly_later'
    server.put(series(last, original, 'FREQ=WEEKLY'))
    newest = server.put({**server.events[eid], 'recurringEventId': last, 'summary': 'Current date'})
    server.changed.remove(eid)  # the feed brings C alone; the exact read settles the date's address and content
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid] and writes_since(server, calls) == []
    (joined,) = copies(ctx, cid, eid)
    assert joined['id'] == loose['id'] and joined['etag'] == newest['etag'] and homes(ctx, cid, eid) == [last]
    assert ctx.store.get_event(old['id'])['deleted_at'] and listed(ctx, day) == [('Current date', '13:00', '14:00')]


@pytest.mark.parametrize('origin', ['local', 'projection'])
def test_non_import_does_not_get_retired_by_split_repair(origin):
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    (old,) = copies(ctx, cid, eid)
    ctx.store.update_event(old['id'], {'origin': origin})
    before = ctx.store.get_event(old['id'])
    # An ordinary read, as used to build resolution tokens, keeps its existing shape.
    current = ctx.providers.adapter_for('').read_current(ctx.store.get_calendar(cid), old)
    assert set(current) == {'event', 'etag', 'cancelled'}
    split(server, 'weekly', first + WEEK)
    for _ in range(2):
        pull(ctx, cid)
        assert ctx.store.get_event(old['id']) == before


def test_a_refused_join_restores_both_copies_and_the_next_read_heals(monkeypatch):
    ctx, cid, server = google_feed()
    day = _day(5, 0) + 2 * WEEK
    record, original = _moved_kept_date(ctx, cid, server, day)
    server.put(series('weekly', original - 2 * WEEK, 'FREQ=WEEKLY'))
    pull(ctx, cid)
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        pull(ctx, cid)
    stored = copies(ctx, cid, record['external_id'])
    assert len(stored) == 2 and listed(ctx, day) == [MOVED, MOVED]
    monkeypatch.setattr(worker.Store, 'attach_instance', lambda self, *args, **kwargs: 'slot_taken')
    report = pull(ctx, cid)
    assert any('could not join' in gap for gap in report['parse_errors'])
    assert copies(ctx, cid, record['external_id']) == stored and ctx.store.get_sync_state(cid)['cursor']
    monkeypatch.undo()
    pull(ctx, cid)
    (joined,) = copies(ctx, cid, record['external_id'])
    assert joined['id'] == record['id'] and joined['master_id'] == ctx.store.find_by_external(cid, external_id=new)['id']
    assert listed(ctx, day) == [MOVED]


def test_a_refused_import_keeps_the_older_copy_and_the_repeated_read_settles_it(monkeypatch):
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    day = original - timedelta(hours=11)
    (old,) = copies(ctx, cid, eid)
    monkeypatch.setattr(worker.Store, 'insert_provider_exception', lambda self, *args, **kwargs: None)
    new = split(server, 'weekly', first + WEEK)
    pull(ctx, cid)
    assert [c['id'] for c in copies(ctx, cid, eid)] == [old['id']] and MOVED in listed(ctx, day)
    assert ctx.store.get_sync_state(cid)['cursor'] == ''   # the read is repeated whole
    monkeypatch.undo()
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [new] and listed(ctx, day) == [MOVED]


@pytest.mark.parametrize('kind,status', [('not_found', 404), ('gone', 410), ('network', 0), ('server', 503)])
def test_a_failed_exact_read_keeps_every_copy_and_the_sync_token(kind, status):
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    stored, apply = copies(ctx, cid, eid), server._apply

    def refuse(method, path, params, body):
        if method == 'GET' and path.endswith('/' + eid):
            raise ops.ProviderError(kind, 'synthetic ' + kind, status)
        return apply(method, path, params, body)

    server._apply = refuse
    calls = len(server.calls)
    report = pull(ctx, cid)
    assert report['status'] == 'ok' and event_reads(server, calls) == [eid]
    assert copies(ctx, cid, eid) == stored and listed(ctx, day) == [MOVED, MOVED]
    assert ctx.store.get_sync_state(cid)['cursor']   # one instance's answer says nothing about the token
    server._apply = apply
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [last] and listed(ctx, day) == [MOVED]


def test_copies_holding_unsettled_owner_work_are_not_read_and_settle_after_it():
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    (current,) = [c for c in copies(ctx, cid, eid) if ctx.store.get_event(c['master_id'])['external_id'] == last]
    server.down = True
    assert update(ctx, id=current['id'], title='Owner title')['status'] == 'pending'
    server.down = False
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [] and len(copies(ctx, cid, eid)) == 2
    run_open_intents(ctx)
    pull(ctx, cid)
    (copy,) = copies(ctx, cid, eid)
    assert copy['id'] == current['id'] and copy['title'] == 'Owner title'
    assert listed(ctx, day) == [('Owner title', '13:00', '14:00')]


@pytest.mark.parametrize('form', ['structured', 'sparse'])
def test_a_cancelled_instance_leaves_no_live_copy_and_its_series_slot_stays_cancelled(form):
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    if form == 'sparse':
        server.put({'id': eid, 'status': 'cancelled'})
    else:
        server.put({**cancelled('weekly', original), 'recurringEventId': last})
    pull(ctx, cid)
    master = ctx.store.find_by_external(cid, external_id=last)
    assert [(e['external_id'], e['status']) for e in ctx.store.exceptions_for(master['id'])] == [(eid, 'cancelled')]
    assert [c for c in copies(ctx, cid, eid) if c['status'] != 'cancelled'] == []
    calls = len(server.calls)
    pull(ctx, cid)
    assert listed(ctx, day) == [] and event_reads(server, calls) == []


def test_a_copy_stays_while_its_former_series_still_generates_the_date_and_leaves_once_it_does_not():
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    day = original - timedelta(hours=11)
    unchanged = dict(server.events['weekly'])
    new = split(server, 'weekly', first + WEEK)
    ended = server.events['weekly']
    server.events['weekly'] = unchanged   # Google delivers the old series' new end in a later read
    server.changed.remove('weekly')
    report = pull(ctx, cid)
    assert any('still generates' in gap for gap in report['parse_errors'])
    assert homes(ctx, cid, eid) == ['weekly', new] and listed(ctx, day) == [MOVED, MOVED]   # no 11:00 phantom
    assert ctx.store.get_sync_state(cid)['cursor']
    server.put(ended)
    calls = len(server.calls)
    pull(ctx, cid)            # the end arrives; the exact read made in the same pass settles the date
    assert event_reads(server, calls) == [eid] and homes(ctx, cid, eid) == [new] and listed(ctx, day) == [MOVED]
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == []


@pytest.mark.parametrize('answer', ['structured', 'bare', 'other_id'])
def test_a_cancellation_google_gives_on_an_exact_read_leaves_no_live_copy_and_sends_nothing(answer):
    ctx, cid, server = google_feed()
    day = _day(5, 0) + 2 * WEEK
    record, original = _moved_kept_date(ctx, cid, server, day)
    server.put(series('weekly', original - 2 * WEEK, 'FREQ=WEEKLY'))
    pull(ctx, cid)
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        pull(ctx, cid)
    eid = record['external_id']
    assert listed(ctx, day) == [MOVED, MOVED]   # the received record with the old series, a plain copy with the new
    # Google cancelled the date and no later delta mentions it: only an exact read says so.
    server.events[eid] = {'structured': {**cancelled('weekly', original), 'recurringEventId': new, 'etag': '"c1"'},
                          'bare': {'id': eid, 'status': 'cancelled', 'etag': '"c1"'},
                          'other_id': {'id': eid + 'x', 'status': 'cancelled', 'etag': '"c1"'}}[answer]
    calls, intents = len(server.calls), ctx.store.open_intents()
    assert pull(ctx, cid)['status'] == 'ok' and event_reads(server, calls) == [eid]
    if answer == 'other_id':   # an answer naming another event proves nothing about this one
        assert listed(ctx, day) == [MOVED, MOVED]
        return
    pair = copies(ctx, cid, eid)
    assert len(pair) == 2 and record['id'] in {c['id'] for c in pair}
    assert all(c['status'] == 'cancelled' for c in pair)
    assert listed(ctx, day) == [] and free(ctx, day) == [('09:00', '19:00')]
    assert writes_since(server, calls) == [] and ctx.store.open_intents() == intents
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == []


def test_a_cancellation_is_read_while_the_old_series_still_generates_the_date():
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    day = original - timedelta(hours=11)
    unchanged = dict(server.events['weekly'])
    new = split(server, 'weekly', first + WEEK)
    server.events['weekly'] = unchanged   # the old series' new end has not arrived
    server.changed.remove('weekly')
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == ['weekly', new]
    server.events[eid] = {**cancelled('weekly', original), 'recurringEventId': new, 'etag': '"c1"'}   # no delta says so
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid] and [c['status'] for c in copies(ctx, cid, eid)] == ['cancelled', 'cancelled']
    assert listed(ctx, day) == [] and writes_since(server, calls) == []   # nor the old series' 11:00


@pytest.mark.parametrize('change', ['newer_version', 'old_series_edited', 'other_date_in_slot'])
def test_a_stale_copy_stays_while_the_read_does_not_match_what_is_stored(change):
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    stored, apply = copies(ctx, cid, eid), server._apply
    old = ctx.store.find_by_external(cid, external_id='weekly')
    if change == 'other_date_in_slot':   # another stored row takes the slot of the instance's current copy
        (current,) = [c for c in stored if c['master_id'] != old['id']]
        ctx.store.insert_event({'calendar_id': cid, 'uid': current['uid'], 'master_id': current['master_id'],
                                'recurrence_id': current['recurrence_id'], 'title': 'Stored', 'start_utc': current['recurrence_id'],
                                'end_utc': current['recurrence_id'], 'tz': 'UTC', 'origin': 'external'})

    def read(method, path, params, body):
        if method == 'GET' and path.endswith('/' + eid):
            if change == 'newer_version':   # Google changed the date; its delta has not said so yet
                server.events[eid] = {**server.events[eid], 'etag': '"newer"'}
            elif change == 'old_series_edited':   # the old series changes here while the read is under way
                ctx.store.update_event(old['id'], {'title': 'Edited meanwhile'})
        return apply(method, path, params, body)

    server._apply = read
    report = pull(ctx, cid)
    assert copies(ctx, cid, eid) == stored
    if change == 'other_date_in_slot':
        return
    assert listed(ctx, day) == [MOVED, MOVED]
    server._apply = apply
    if change == 'newer_version':
        assert any(eid in gap and 'current copy could not be confirmed' in gap for gap in report['parse_errors'])
        calls = len(server.calls)
        pull(ctx, cid)
        assert not event_reads(server, calls) and copies(ctx, cid, eid) == stored
        server.put({**server.events['weekly'], 'summary': 'Earlier series changed'})
        calls = len(server.calls)
        pull(ctx, cid)
        assert event_reads(server, calls) == [eid] and copies(ctx, cid, eid) == stored
        server.put(server.events[eid])   # the delta brings it
    else:   # the report names the instance and the copy that stays, whatever its wording
        (stale,) = [c for c in stored if c['master_id'] == old['id']]
        assert any(eid in gap and stale['id'] in gap for gap in report['parse_errors'])
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [last] and listed(ctx, day) == [MOVED]


@pytest.mark.parametrize('failure', ['unreadable_answer', 'failing_step'])
def test_a_bad_answer_or_a_failing_step_keeps_the_copies_and_the_ordinary_sync(failure, monkeypatch):
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    stored, apply = copies(ctx, cid, eid), server._apply
    if failure == 'unreadable_answer':
        def unreadable(method, path, params, body):
            return (200, {}, ['not', 'an', 'event']) if method == 'GET' and path.endswith('/' + eid) else apply(method, path, params, body)
        server._apply = unreadable
    else:
        monkeypatch.setattr(google_split, '_current_copy', lambda *args: 1 / 0)
    server.put(meeting('lunch', day + timedelta(hours=16), 'Lunch'))
    report = pull(ctx, cid)
    assert report['status'] == 'ok' and ctx.store.get_sync_state(cid)['cursor']
    assert copies(ctx, cid, eid) == stored and listed(ctx, day) == [MOVED, MOVED, ('Lunch', '16:00', '17:00')]
    if failure == 'failing_step':
        assert any('not settled (ZeroDivisionError)' in gap for gap in report['parse_errors'])


def test_the_owners_own_following_split_keeps_its_bound_date_without_reads():
    ctx, cid, server = google_feed()
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='busy')
    day = _day(5, 0)
    record, original = _moved_kept_date(ctx, cid, server, day)
    assert update(ctx, id=record['id'], calendars=[cid, mirror])['status'] == 'updated'      # it waits, bound
    server.put(series('weekly', original - WEEK, 'FREQ=WEEKLY;COUNT=3'))
    pull(ctx, cid)
    master = ctx.store.find_by_external(cid, external_id='weekly')
    split_at = master['id'] + '@' + ops.iso_utc(original - WEEK)
    assert update(ctx, id=split_at, scope='following', title='Renamed')['status'] in ('updated', 'pending')
    run_open_intents(ctx, 3)
    pull(ctx, cid)
    bound = ctx.store.get_event(record['id'])['kept_master']
    assert bound and bound != master['id']
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [] and ctx.store.get_event(record['id'])['kept_master'] == bound
    assert listed(ctx, day, calendars=[cid]) == [MOVED]


def test_exact_reads_are_bounded_per_pass_and_rotate_past_unanswered_instances():
    ctx, cid, server = google_feed()
    first = _day(5, 11)
    server.put(series('weekly', first, 'FREQ=WEEKLY'))
    ids = [server.put(instance('weekly', first + week * WEEK, first + week * WEEK + timedelta(hours=2)))['id']
           for week in range(2, 9)]
    pull(ctx, cid)
    with calendar_2_2_0():
        new = split(server, 'weekly', first + WEEK)
        pull(ctx, cid)
    assert ids == sorted(ids) and all(len(copies(ctx, cid, eid)) == 2 for eid in ids)
    for eid in ids[:-1]:
        del server.events[eid]   # Google answers 404 for these: no proof either way
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == ids[:google_split.TWIN_READS]
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == ids[5:] + ids[:3]
    assert homes(ctx, cid, ids[-1]) == [new] and all(len(copies(ctx, cid, eid)) == 2 for eid in ids[:-1])


def test_an_instance_whose_reads_keep_failing_does_not_hold_back_the_others():
    ctx, cid, server = google_feed()
    first = _day(5, 11)
    server.put(series('weekly', first, 'FREQ=WEEKLY'))
    ids = [server.put(instance('weekly', first + week * WEEK, first + week * WEEK + timedelta(hours=2)))['id'] for week in (2, 3)]
    pull(ctx, cid)
    with calendar_2_2_0():
        new = split(server, 'weekly', first + WEEK)
        pull(ctx, cid)
    apply = server._apply

    def busy(method, path, params, body):
        if method == 'GET' and path.endswith('/' + ids[0]):
            raise ops.ProviderError('server', 'synthetic 503', 503)
        return apply(method, path, params, body)

    server._apply = busy
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [ids[0]]   # an outage-like answer ends this pass's reads
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [ids[1], ids[0]]
    assert homes(ctx, cid, ids[1]) == [new] and len(copies(ctx, cid, ids[0])) == 2


# ── Review round: old series leaving, cancellations, two records, owner choices, copies, reads ─────────────────────

def received_under_series(ctx, cid, server, *, own_copy=False):
    """A date received on its own (moved 11:00 → 13:00), then its series 'weekly': the record joins it, or, with a copy
    of its own in a local calendar, waits bound to it. Returns (day, original slot, record, that calendar)."""
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='busy') if own_copy else None
    day = _day(5, 0) + 2 * WEEK
    record, original = _moved_kept_date(ctx, cid, server, day)
    if own_copy:
        assert update(ctx, id=record['id'], calendars=[cid, mirror])['status'] == 'updated'
    server.put(series('weekly', original - 2 * WEEK, 'FREQ=WEEKLY'))
    pull(ctx, cid)
    assert listed(ctx, day, calendars=[cid]) == [MOVED]
    return day, original, ctx.store.get_event(record['id']), mirror


def own_copies(ctx, record):
    """The live copies a received date has of its own in other calendars."""
    group = record.get('link_group_id') or ''
    if record.get('master_id') or not group:
        return []
    return sorted(m['id'] for m in ctx.store.group_masters(group) if m['id'] != record['id'])


def work(ctx, **arguments):
    return json.loads(work_source.cal_work(ctx.store.state_dir, **arguments))


def watch(ctx, event_id):
    """Bind cal_work to one date, as the host binds a schedule."""
    preview = work(ctx, action='preview', event_id=event_id, minutes_before=30)
    assert preview.get('status') == 'preview' and preview['state'] == 'ready', preview
    return preview['arguments']


@pytest.mark.parametrize('leave', ['cancelled', 'cancelled_new_later', 'missing'])
@pytest.mark.parametrize('own_copy', [False, True], ids=['attached', 'waiting'])
def test_a_received_date_keeps_its_id_and_own_copy_when_its_old_series_leaves(leave, own_copy):
    ctx, cid, server = google_feed()
    day, original, record, mirror = received_under_series(ctx, cid, server, own_copy=own_copy)
    eid, own = record['external_id'], own_copies(ctx, record)
    assert bool(own) is own_copy
    old = ctx.store.find_by_external(cid, external_id='weekly')['id']
    slot_watch = watch(ctx, old + '@' + record['recurrence_id'])
    calls = len(server.calls)
    new = split(server, 'weekly', original - WEEK)
    if leave == 'missing':   # the old series is gone; the next listing is a full one that does not show it
        del server.events['weekly']
        ctx.store.set_sync_state(cid, cursor='')
    else:
        server.put({'id': 'weekly', 'status': 'cancelled'})
    if leave == 'cancelled_new_later':
        parent = server.events.pop(new)
        server.changed.remove(new)
    pull(ctx, cid)
    kept = ctx.store.get_event(record['id'])
    assert not kept['deleted_at'] and kept['status'] != 'cancelled' and own_copies(ctx, kept) == own
    if leave == 'cancelled_new_later':
        server.put(parent)
    pull(ctx, cid)
    kept = ctx.store.get_event(record['id'])
    assert [c['id'] for c in copies(ctx, cid, eid)] == [record['id']] and own_copies(ctx, kept) == own
    assert kept['kept_master'] == ctx.store.find_by_external(cid, external_id=new)['id']
    assert listed(ctx, day, calendars=[cid]) == [MOVED]
    reply = work(ctx, **slot_watch)
    assert reply.get('rebind') is True, reply
    if own_copy:
        assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [('13:00', '14:00')]
    assert writes_since(server, calls) == []


@pytest.mark.parametrize('cancellation', ['same_read', 'later'])
@pytest.mark.parametrize('own_copy', [False, True], ids=['attached', 'waiting'])
def test_a_return_to_the_old_series_keeps_the_received_record_and_its_own_copy(cancellation, own_copy):
    ctx, cid, server = google_feed()
    day, original, record, mirror = received_under_series(ctx, cid, server, own_copy=own_copy)
    eid, own = record['external_id'], own_copies(ctx, record)
    new = split(server, 'weekly', original - WEEK)
    pull(ctx, cid)
    assert ctx.store.get_event(record['id'])['kept_master'] == ctx.store.find_by_external(cid, external_id=new)['id']
    calls = len(server.calls)
    # The organizer undoes the split: the old series runs on, the date names it again, the new series goes.
    server.put({**server.events['weekly'], 'recurrence': ['RRULE:FREQ=WEEKLY']})
    server.put({**server.events[eid], 'recurringEventId': 'weekly'})
    if cancellation == 'same_read':
        server.put({'id': new, 'status': 'cancelled'})
    for _ in range(3):
        pull(ctx, cid)
        kept = ctx.store.get_event(record['id'])
        assert not kept['deleted_at'] and own_copies(ctx, kept) == own
        if server.events[new].get('status') != 'cancelled':
            server.put({'id': new, 'status': 'cancelled'})   # Google's word on the new series comes a read later
    assert [c['id'] for c in copies(ctx, cid, eid)] == [record['id']]
    assert kept['kept_master'] == ctx.store.find_by_external(cid, external_id='weekly')['id']
    assert listed(ctx, day, calendars=[cid]) == [MOVED]
    if own_copy:
        assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [('13:00', '14:00')]
    assert writes_since(server, calls) == []


def test_a_split_google_delivers_in_pieces_heals_with_one_exact_read_and_no_full_listing():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    calls, listings = len(server.calls), len(server.listings)
    unchanged = dict(server.events['weekly'])
    new = split(server, 'weekly', original - WEEK)
    ended, parent = server.events['weekly'], server.events.pop(new)
    server.events['weekly'] = unchanged
    server.changed = [eid]   # the first read says only that the date now names a series it does not bring
    pull(ctx, cid)
    assert [c['id'] for c in copies(ctx, cid, eid)] == [record['id']] and listed(ctx, day) == [MOVED]
    server.put(ended)
    server.put(parent)       # the next read brings the two series alone
    before = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, before) == [eid]
    (joined,) = copies(ctx, cid, eid)
    assert joined['id'] == record['id'] and joined['kept_master'] == ctx.store.find_by_external(cid, external_id=new)['id']
    assert listed(ctx, day) == [MOVED]
    assert all(params.get('syncToken') for params in server.listings[listings:])
    assert writes_since(server, calls) == []
    before = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, before) == []


def test_a_cancellation_that_comes_with_the_end_of_its_series_leaves_no_live_copy():
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    calls = len(server.calls)
    server.put({**cancelled('weekly', original), 'recurringEventId': last})
    server.put({'id': last, 'status': 'cancelled'})
    pull(ctx, cid)
    assert [c for c in copies(ctx, cid, eid) if c['status'] != 'cancelled'] == []
    assert listed(ctx, day) == [] and writes_since(server, calls) == []


def test_a_sparse_cancellation_reaches_a_received_record_and_the_copy_beside_it():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    split(server, 'weekly', original - WEEK)
    del server.events['weekly']   # the old series vanished: the full listing keeps the record beside a new copy
    ctx.store.set_sync_state(cid, cursor='')
    pull(ctx, cid)
    assert sorted(c['id'] == record['id'] for c in copies(ctx, cid, eid)) == [False, True]
    calls = len(server.calls)
    server.put({'id': eid, 'status': 'cancelled'})
    pull(ctx, cid)
    assert [c for c in copies(ctx, cid, eid) if c['status'] != 'cancelled'] == []
    assert listed(ctx, day) == [] and writes_since(server, calls) == []


@pytest.mark.parametrize('linked', [False, True])
def test_a_cancellation_naming_a_newer_series_stays_there_before_the_older_copies_leave(linked, monkeypatch):
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    stored = copies(ctx, cid, eid)
    newest = split(server, last, original)   # Google splits again at the date itself and cancels it there ...
    server.changed.remove(eid)
    server.events[eid] = {**cancelled('weekly', original), 'recurringEventId': newest, 'etag': '"c1"'}   # ... silently
    if linked:   # the newest series has copies in other calendars: only a sent change would reach them
        monkeypatch.setattr(google_split, '_series_linked', lambda store, series: series['external_id'] == newest)
    calls, intents = len(server.calls), ctx.store.open_intents()
    report = pull(ctx, cid)
    assert event_reads(server, calls) == [eid]
    if linked:
        assert copies(ctx, cid, eid) == stored and any('still shows it' in gap for gap in report['parse_errors'])
    else:
        series_c = ctx.store.find_by_external(cid, external_id=newest)
        assert [(e['external_id'], e['status']) for e in ctx.store.exceptions_for(series_c['id'])] == [(eid, 'cancelled')]
        assert [c for c in copies(ctx, cid, eid) if c['status'] != 'cancelled'] == [] and listed(ctx, day) == []
    assert writes_since(server, calls) == [] and ctx.store.open_intents() == intents


def test_two_records_of_one_date_heal_into_the_older_one_its_watch_holds_and_the_others_asks_to_rebind():
    ctx, cid, server = google_feed()
    ctx.store.set_setting(rem.MODE_KEY, {cid: True})   # Ouroboros delivers notices; Google's alarms stay muted
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid = first['external_id']
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        parent = server.events.pop(new)
        server.changed.remove(new)
        pull(ctx, cid)   # 2.2.0 received the date a second time, as a record of its own ...
        server.put(parent)
        pull(ctx, cid)   # ... which joined the new series when it arrived
    target = ctx.store.find_by_external(cid, external_id=new)['id']
    (second,) = [c for c in copies(ctx, cid, eid) if c['id'] != first['id']]
    assert second['kept_master'] == target and ctx.store.get_event(first['id'])['kept_master'] != target
    assert listed(ctx, day) == [MOVED, MOVED]
    assert update(ctx, id=second['id'], reminders=[25])['status'] in ('updated', 'pending')   # the owner's later choice
    run_open_intents(ctx)
    watches = {row: watch(ctx, row) for row in (first['id'], second['id'])}
    calls = len(server.calls)
    pull(ctx, cid)
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == first['id'] and kept['kept_master'] == target and json.loads(kept['reminders_json']) == [25]
    assert listed(ctx, day) == [MOVED]
    assert work(ctx, **watches[first['id']])['state'] == 'ready'
    assert work(ctx, **watches[second['id']])['rebind'] is True
    assert writes_since(server, calls) == []


@pytest.mark.parametrize('outcome', ['healed', 'cancelled', 'absent'])
def test_a_watch_of_the_old_series_slot_asks_to_rebind_once_the_date_stands_elsewhere(outcome):
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    old = ctx.store.find_by_external(cid, external_id='weekly')
    (stale,) = [c for c in copies(ctx, cid, eid) if c['master_id'] == old['id']]
    arguments = watch(ctx, stale['id'])
    assert arguments['event_id'] == old['id'] + '@' + stale['recurrence_id']
    if outcome == 'healed':
        pull(ctx, cid)
        assert homes(ctx, cid, eid) == [last]
    elif outcome == 'cancelled':   # Google cancelled the date in the series it names: the watch has nothing left
        server.put({**cancelled('weekly', original), 'recurringEventId': last})
        pull(ctx, cid)
        assert [c for c in copies(ctx, cid, eid) if c['status'] != 'cancelled'] == []
    else:   # the date left the old series with no proof of where it went: absent for now, not superseded
        assert all(ctx.store.retire_synced_exception(c['id']) for c in copies(ctx, cid, eid))
    reply = work(ctx, **arguments)
    if outcome == 'cancelled':
        assert reply['state'] == 'ended' and reply['windows'] == [] and 'rebind' not in reply
    else:
        assert reply['state'] == 'unavailable' and reply.get('rebind') is (True if outcome == 'healed' else None)


@pytest.mark.parametrize('address', ['row', 'series_slot'])
def test_a_copy_with_the_owners_open_card_stays_until_the_card_is_closed(address):
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    old = ctx.store.find_by_external(cid, external_id='weekly')
    (stale,) = [c for c in copies(ctx, cid, eid) if c['master_id'] == old['id']]
    target = stale['id'] if address == 'row' else old['id'] + '@' + stale['recurrence_id']
    ctx.store.set_setting('widget_draft', {'event': {'id': target, 'title': 'Weekly sync'},
                                           'inputs': {'title': 'Weekly sync, agenda'}})
    report = pull(ctx, cid)
    assert any('open card' in gap for gap in report['parse_errors'])
    assert stale['id'] in {c['id'] for c in copies(ctx, cid, eid)}
    ctx.store.set_setting('widget_draft', {})
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [last] and listed(ctx, day) == [MOVED]


@pytest.mark.parametrize('later_choice', [False, True])
def test_a_delayed_cleanup_hands_the_owners_reminder_to_the_copy_that_stays_before_it_is_due(later_choice):
    ctx, cid, server = google_feed()
    ctx.store.set_setting(rem.MODE_KEY, {cid: True})
    first, original, eid = moved_date(ctx, cid, server, muted=True)
    (copy,) = copies(ctx, cid, eid)
    assert update(ctx, id=copy['id'], reminders=[10])['status'] in ('updated', 'pending')
    run_open_intents(ctx)
    pull(ctx, cid)
    unchanged = dict(server.events['weekly'])
    new = split(server, 'weekly', first + WEEK)
    ended = server.events['weekly']
    server.events['weekly'] = unchanged   # the old series' end comes a read later
    server.changed.remove('weekly')
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == ['weekly', new]
    (current,) = [c for c in copies(ctx, cid, eid) if c['id'] != copy['id']]
    lead = 10
    if later_choice:   # the owner chose again on the copy under the new series
        assert update(ctx, id=current['id'], reminders=[30])['status'] in ('updated', 'pending')
        run_open_intents(ctx)
        lead = 30
    server.put(ended)
    pull(ctx, cid)
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == current['id'] and json.loads(kept['reminders_json']) == [lead]
    channel, due = Channel(), original + timedelta(hours=2) - timedelta(minutes=lead)
    for at, sent in ((due - timedelta(minutes=1), 0), (due, 1), (due + timedelta(minutes=1), 0)):
        rem.plan(ctx.store, lambda start, end: ctx.occurrences(start, end), now=at)
        assert rem.deliver_due(ctx.store, channel, ctx.tz, now=at)['sent'] == sent
    assert len(channel.sent) == 1


@pytest.mark.parametrize('retime', [False, True])
def test_a_date_joining_a_copied_series_reaches_its_copies_at_its_own_hour(monkeypatch, retime):
    ctx, cid, server = google_feed()
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='full')
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    new = split(server, 'weekly', original - WEEK)
    server.changed.remove(eid)   # one read brings both series ...
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)
    assert update(ctx, id=target['id'], calendars=[cid, mirror], scope='all')['status'] == 'updated'
    assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [('11:00', '12:00')]
    calls = len(server.calls)
    projected = []
    stage = ops.stage_series_slot

    def capture(view, member, key, changes):
        projected.append(changes['start_utc'])
        return stage(view, member, key, changes)

    monkeypatch.setattr(ops, 'stage_series_slot', capture)
    expected = MOVED
    if retime:   # Google can change both the address and the hour in a single observation.
        server.put({**server.events[eid], 'start': {'dateTime': (original + timedelta(hours=4)).isoformat()},
                    'end': {'dateTime': (original + timedelta(hours=5)).isoformat()}})
        expected = ('Weekly sync', '15:00', '16:00')
    else:
        server.changed.append(eid)
    pull(ctx, cid)
    moved = ctx.store.get_event(record['id'])
    assert moved['kept_master'] == moved['master_id'] == target['id']
    assert [c['id'] for c in copies(ctx, cid, eid)] == [record['id']] and listed(ctx, day, calendars=[cid]) == [expected]
    assert projected == [moved['start_utc']]
    assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [expected[1:]]
    assert writes_since(server, calls) == []


def test_a_copy_whose_series_has_copies_elsewhere_stays_and_nothing_is_sent():
    ctx, cid, server = google_feed()
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='full')
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    old = ctx.store.find_by_external(cid, external_id='weekly')
    assert update(ctx, id=old['id'], calendars=[cid, mirror], scope='all')['status'] == 'updated'
    stored, mirrored = copies(ctx, cid, eid), listed(ctx, day, calendars=[mirror])
    calls = len(server.calls)
    report = pull(ctx, cid)
    assert event_reads(server, calls) == [eid] and any('local or linked' in gap for gap in report['parse_errors'])
    quiet = len(server.calls)
    for _ in range(3):
        pull(ctx, cid)
    assert event_reads(server, quiet) == []
    assert copies(ctx, cid, eid) == stored and listed(ctx, day, calendars=[mirror]) == mirrored
    assert writes_since(server, calls) == []
    server.changed = [eid]  # a new observation still reaches the normal reconciliation path
    assert any('local or linked' in gap for gap in pull(ctx, cid)['parse_errors'])


def test_exact_reads_choose_on_one_snapshot_and_stop_once_enough_are_found(monkeypatch):
    import sqlite3
    ctx, cid, server = google_feed()
    first = _day(5, 11)
    server.put(series('weekly', first, 'FREQ=WEEKLY'))
    for week in range(2, 9):
        server.put(instance('weekly', first + week * WEEK, first + week * WEEK + timedelta(hours=2)))
    pull(ctx, cid)
    with calendar_2_2_0():
        split(server, 'weekly', first + WEEK)
        pull(ctx, cid)
    basis, calendar = ctx.store.sync_basis(cid), ctx.store.get_calendar(cid)
    connects, checked, reads = [], [], []
    connect, needs_read = sqlite3.connect, google_split._needs_read

    class Adapter:
        def read_current(self, cal, event, include_native=False):
            reads.append(len(connects))
            raise ops.ProviderError('not_found', 'synthetic 404', 404)

    monkeypatch.setattr(sqlite3, 'connect', lambda *args, **kwargs: connects.append(1) or connect(*args, **kwargs))
    monkeypatch.setattr(google_split, '_needs_read', lambda *args: checked.append(1) or needs_read(*args))
    assert google_split.exact_reads(ctx.store, Adapter(), calendar, basis, set()) == {}
    assert len(checked) == len(reads) == google_split.TWIN_READS
    assert reads == [1] * google_split.TWIN_READS   # one snapshot chose them all, closed before the first request


# ── Review round 2: notices of a copy that stays, the owner's choices, cancellations that wait, open cards, links,
# and watches while two series hold the date ──────────────────────────────────────────────────────────────────

def deliver(ctx, channel, now):
    """One reminder pass at ``now``: plan the notices and send the due ones; how many were sent."""
    rem.plan(ctx.store, lambda start, end: ctx.occurrences(start, end), now=now)
    return rem.deliver_due(ctx.store, channel, ctx.tz, now=now)['sent']


@pytest.mark.parametrize('retime', [False, True])
def test_a_copy_that_must_stay_shares_the_sent_notice_and_a_new_hour_keeps_its_own(retime):
    ctx, cid, server = google_feed()
    ctx.store.set_setting(rem.MODE_KEY, {cid: True})
    rem.set_rules(ctx.store, calendar_id=cid, calendar_offsets=[10])
    first, original, eid = moved_date(ctx, cid, server)  # inherit the calendar's rule; explicit off would mask it
    day, at, channel = original - timedelta(hours=11), original + timedelta(hours=2) - timedelta(minutes=10), Channel()
    assert deliver(ctx, channel, at) == 1
    unchanged = dict(server.events['weekly'])
    new = split(server, 'weekly', first + WEEK)
    ended = server.events['weekly']
    server.events['weekly'] = unchanged   # the old series' new end comes a read later: its copy stays for now
    server.changed.remove('weekly')
    hour = MOVED
    if retime:   # the same read moves the date to another hour, which has a notice of its own
        server.put({**server.events[eid], 'start': {'dateTime': (original + timedelta(hours=4)).isoformat()},
                    'end': {'dateTime': (original + timedelta(hours=5)).isoformat()}})
        hour = ('Weekly sync', '15:00', '16:00')
    report = pull(ctx, cid)
    assert any(eid in gap and 'still generates' in gap for gap in report['parse_errors'])
    assert homes(ctx, cid, eid) == ['weekly', new] and listed(ctx, day) == [MOVED, hour]
    assert deliver(ctx, channel, at) == 0 and deliver(ctx, channel, at + timedelta(minutes=1)) == 0
    later = at + (timedelta(hours=2) if retime else timedelta())
    if retime:
        assert deliver(ctx, channel, later) == 1
    server.put(ended)
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [new] and listed(ctx, day) == [hour]
    assert deliver(ctx, channel, later + timedelta(minutes=1)) == 0 and len(channel.sent) == (2 if retime else 1)


@pytest.mark.parametrize('delay', [0, 11])
def test_notices_already_queued_under_two_series_can_only_send_once_even_in_a_batch(delay):
    ctx, cid, server = google_feed()
    rem.set_mode(ctx.store, cid, True)
    rem.set_rules(ctx.store, calendar_id=cid, calendar_offsets=[10])
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    assert len(copies(ctx, cid, eid)) == 2
    # The companion delivers the old queue before its first sync on upgrade.
    at, channel = original + timedelta(hours=2, minutes=delay - 10), Channel()
    assert deliver(ctx, channel, at) == 1
    assert deliver(ctx, channel, at) == 0
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [last] and listed(ctx, day) == [MOVED]
    assert deliver(ctx, channel, at) == 0 and len(channel.sent) == 1


def test_the_owners_latest_choice_of_a_setting_goes_with_the_date_across_two_splits():
    ctx, cid, server = google_feed()
    ctx.store.set_setting(rem.MODE_KEY, {cid: True})
    first, original, eid = moved_date(ctx, cid, server, week=3, muted=True)
    day = original - timedelta(hours=11)
    (oldest,) = copies(ctx, cid, eid)
    assert update(ctx, id=oldest['id'], reminders=[25])['status'] in ('updated', 'pending')
    run_open_intents(ctx)
    pull(ctx, cid)
    with calendar_2_2_0():
        middle = split(server, 'weekly', first + WEEK)
        pull(ctx, cid)
    (between,) = [c for c in copies(ctx, cid, eid) if c['id'] != oldest['id']]
    assert update(ctx, id=between['id'], reminders=[40])['status'] in ('updated', 'pending')   # the later choice
    run_open_intents(ctx)
    with calendar_2_2_0():
        last = split(server, middle, first + 2 * WEEK)
        pull(ctx, cid)
    (current,) = [c for c in copies(ctx, cid, eid) if ctx.store.get_event(c['master_id'])['external_id'] == last]
    assert update(ctx, id=current['id'], title='Owner title')['status'] in ('updated', 'pending')   # no reminder here
    run_open_intents(ctx)
    calls = len(server.calls)
    pull(ctx, cid)
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == current['id'] and json.loads(kept['reminders_json']) == [40]
    assert listed(ctx, day) == [('Owner title', '13:00', '14:00')] and writes_since(server, calls) == []


def test_two_records_become_the_one_the_owner_cancelled_and_a_new_version_does_not_revive_it():
    ctx, cid, server = google_feed()
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid = first['external_id']
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        parent = server.events.pop(new)
        server.changed.remove(new)
        pull(ctx, cid)   # 2.2.0 received the date a second time, as a record of its own ...
        server.put(parent)
        pull(ctx, cid)   # ... which joined the new series when it arrived
    (second,) = [c for c in copies(ctx, cid, eid) if c['id'] != first['id']]
    assert json.loads(tools.cal_delete(ctx, id=second['id'], scope='this', confirm=True))['status'] in ('deleted', 'pending')
    run_open_intents(ctx)
    assert ctx.store.owner_cancelled_received_date(second['id'])
    calls = len(server.calls)
    pull(ctx, cid)
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == second['id'] and kept['status'] == 'cancelled'
    assert listed(ctx, day) == [] and writes_since(server, calls) == []
    server.put({**server.events[eid], 'status': 'confirmed', 'summary': 'New invitation version'})
    pull(ctx, cid)
    assert listed(ctx, day) == [] and [c['id'] for c in copies(ctx, cid, eid)] == [second['id']]


def test_a_cancellation_an_open_card_held_back_settles_from_its_stored_word_once_the_card_closes():
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    old = ctx.store.find_by_external(cid, external_id='weekly')
    (stale,) = [c for c in copies(ctx, cid, eid) if c['master_id'] == old['id']]
    ctx.store.set_setting('widget_draft', {'event': {'id': stale['id'], 'title': 'Weekly sync'},
                                           'inputs': {'title': 'Weekly sync, agenda'}})
    server.put({**cancelled('weekly', original), 'recurringEventId': last})
    server.put({'id': last, 'status': 'cancelled'})   # the series Google names leaves in the same read
    report = pull(ctx, cid)
    assert any(eid in gap and stale['id'] in gap for gap in report['parse_errors'])
    assert [c['id'] for c in copies(ctx, cid, eid) if c['status'] != 'cancelled'] == [stale['id']]
    ctx.store.set_setting('widget_draft', {})
    calls = len(server.calls)
    pull(ctx, cid)   # Google says nothing new: the stored cancellation settles the date, with no read
    assert event_reads(server, calls) == [] and [c for c in copies(ctx, cid, eid) if c['status'] != 'cancelled'] == []
    assert listed(ctx, day) == [] and writes_since(server, calls) == []
    assert not ctx.store.get_setting(google_split._WAITING + cid)


@pytest.mark.parametrize('fresh_word', [False, True])
def test_a_drafted_copy_does_not_repeatedly_read_a_confirmed_cancellation(fresh_word):
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    old = ctx.store.find_by_external(cid, external_id='weekly')
    (stale,) = [c for c in copies(ctx, cid, eid) if c['master_id'] == old['id']]
    draft = {'event': {'id': old['id'] + '@' + stale['recurrence_id']}, 'inputs': {'title': 'Unsent edit'}}
    ctx.store.set_setting('widget_draft', draft)
    live = server.events[eid]
    server.put({**cancelled('weekly', original), 'recurringEventId': last})
    pull(ctx, cid)
    assert ctx.store.get_setting(google_split._WAITING + cid)[eid]['row']['status'] == 'cancelled'
    calls = len(server.calls)
    for _ in range(2):
        pull(ctx, cid)
    assert ctx.store.get_setting('widget_draft') == draft and event_reads(server, calls) == []
    if fresh_word:
        server.put({**live, 'summary': 'The meeting is back'})
        pull(ctx, cid)
        assert event_reads(server, calls) == []   # the new feed beats the stored cancellation even with the card open
        (current,) = [row for row in copies(ctx, cid, eid) if row['master_id'] != old['id']]
        assert current['status'] != 'cancelled' and current['title'] == 'The meeting is back'
    ctx.store.delete_setting('widget_draft')
    pull(ctx, cid)
    assert listed(ctx, day) == ([('The meeting is back', '13:00', '14:00')] if fresh_word else [])
    assert ctx.store.get_event(stale['id'])['deleted_at'] and writes_since(server, calls) == []
    assert eid not in (ctx.store.get_setting(google_split._WAITING + cid) or {})


def test_a_cancellation_read_in_a_series_not_stored_yet_waits_for_it_and_that_series_keeps_the_date_cancelled():
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    newest = split(server, last, original)   # Google splits again at the date and cancels it there ...
    parent = server.events.pop(newest)        # ... in a series no read has brought yet ...
    server.changed.remove(newest)
    server.changed.remove(eid)
    server.events[eid] = {**cancelled('weekly', original), 'recurringEventId': newest, 'etag': '"c1"'}   # ... silently
    calls, intents = len(server.calls), ctx.store.open_intents()
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid]
    (held,) = copies(ctx, cid, eid)
    assert not held['master_id'] and held['status'] == 'cancelled' and listed(ctx, day) == []
    server.put(parent)
    pull(ctx, cid)
    assert [c['id'] for c in copies(ctx, cid, eid)] == [held['id']] and listed(ctx, day) == []
    assert listed(ctx, day + WEEK) == [('Weekly sync', '11:00', '12:00')]   # that series is there and goes on
    assert writes_since(server, calls) == [] and ctx.store.open_intents() == intents


@pytest.mark.parametrize('arrival', ['fresh', 'healed', 'new_later'])
def test_a_received_record_with_the_owners_open_card_stays_with_its_series_until_the_card_closes(arrival):
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid, parent = record['external_id'], None
    if arrival == 'healed':   # 2.2.0 left the record with its old series and a plain copy under the new one
        with calendar_2_2_0():
            new = split(server, 'weekly', original - WEEK)
            pull(ctx, cid)
    ctx.store.set_setting('widget_draft', {'event': {'id': record['id'], 'title': 'Weekly sync'},
                                           'inputs': {'title': 'Weekly sync, agenda'}})
    if arrival != 'healed':
        new = split(server, 'weekly', original - WEEK)
    if arrival == 'new_later':   # the date names its new series before Google delivers that series
        parent = server.events.pop(new)
        server.changed.remove(new)
    calls = len(server.calls)
    report = pull(ctx, cid)
    assert any(eid in gap and record['id'] in gap for gap in report['parse_errors'])
    assert ctx.store.get_event(record['id'])['master_id'] == record['master_id']
    ctx.store.set_setting('widget_draft', {})
    if parent is not None:
        server.put(parent)
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)['id']
    (moved,) = copies(ctx, cid, eid)
    assert moved['id'] == record['id'] and moved['kept_master'] == moved['master_id'] == target
    assert listed(ctx, day) == [MOVED] and writes_since(server, calls) == []


def test_two_received_records_and_a_plain_copy_under_the_latest_series_heal_into_the_oldest_record():
    ctx, cid, server = google_feed()
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid = first['external_id']
    with calendar_2_2_0():
        middle = split(server, 'weekly', original - WEEK)
        parent = server.events.pop(middle)
        server.changed.remove(middle)
        pull(ctx, cid)   # 2.2.0 received the date a second time, as a record of its own ...
        server.put(parent)
        pull(ctx, cid)   # ... which joined the middle series when it arrived
        last = split(server, middle, original)
        pull(ctx, cid)   # and the next split left a plain copy under the latest series
    (second,) = [c for c in copies(ctx, cid, eid) if c['id'] != first['id'] and c['kept_master']]
    assert len(set(homes(ctx, cid, eid))) == 3
    # Separate reads can land in the same timestamp tick. Random event IDs have no age ordering.
    with ctx.store._conn() as db:
        db.execute('UPDATE events SET created_at=? WHERE id=?', (first['created_at'], second['id']))
    watches = {row: watch(ctx, row) for row in (first['id'], second['id'])}
    calls = len(server.calls)
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=last)['id']
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == first['id'] and kept['kept_master'] == kept['master_id'] == target
    assert listed(ctx, day) == [MOVED]
    assert work(ctx, **watches[first['id']])['state'] == 'ready'
    assert work(ctx, **watches[second['id']])['rebind'] is True
    assert writes_since(server, calls) == []


@pytest.mark.parametrize('own_copy', [False, True], ids=['attached', 'waiting'])
def test_a_received_date_joining_a_series_that_follows_another_calendar_diverges_there(own_copy):
    ctx, cid, server = google_feed()
    chosen = add_local_calendar(ctx.store, 'chosen', publish_mode='full')
    day, original, record, mirror = received_under_series(ctx, cid, server, own_copy=own_copy)
    eid, own = record['external_id'], own_copies(ctx, record)
    new = split(server, 'weekly', original - WEEK)
    server.changed.remove(eid)   # one read brings both series, a later one the date
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)
    assert update(ctx, id=target['id'], calendars=[cid, chosen], scope='all')['status'] == 'updated'
    copy = next(m for m in ctx.store.group_masters(ctx.store.get_event(target['id'])['link_group_id'])
                if m['calendar_id'] == chosen)
    assert update(ctx, id=copy['id'], link_action='source')['status'] == 'ok'   # Google's series now follows it
    calls = len(server.calls)
    server.changed.append(eid)
    pull(ctx, cid)
    moved = ctx.store.get_event(record['id'])
    assert moved['kept_master'] == target['id'] and moved['master_id'] == ('' if own_copy else target['id'])
    assert ctx.store.get_event(target['id'])['link_state'] == links.DIVERGED
    if own_copy:   # a waiting record keeps its own links and its copy
        assert moved['link_group_id'] == record['link_group_id'] and own_copies(ctx, moved) == own
        assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [('13:00', '14:00')]
    else:
        assert moved['link_state'] == links.DIVERGED
    assert listed(ctx, day, calendars=[cid]) == [MOVED]
    assert [t[1:] for t in listed(ctx, day, calendars=[chosen])] == [('11:00', '12:00')]   # the source keeps its date
    assert ctx.store.get_event(copy['id'])['is_primary'] and writes_since(server, calls) == []
    # The owner removes that date at the source: Google's own date there does not follow, so nothing deletes it.
    removed = json.loads(tools.cal_delete(ctx, id=copy['id'] + '@' + moved['recurrence_id'], scope='this', confirm=True))
    assert removed['status'] in ('deleted', 'pending'), removed
    run_open_intents(ctx)
    kept = ctx.store.get_event(record['id'])
    assert not kept['deleted_at'] and kept['status'] != 'cancelled'
    assert listed(ctx, day, calendars=[cid]) == [MOVED] and listed(ctx, day, calendars=[chosen]) == []
    assert writes_since(server, calls) == []


@pytest.mark.parametrize('truncate', [False, True])
def test_a_waiting_date_joining_a_series_copied_where_it_has_its_own_copy_shows_there_once(truncate):
    ctx, cid, server = google_feed()
    day, original, record, mirror = received_under_series(ctx, cid, server, own_copy=True)
    eid = record['external_id']
    new = split(server, 'weekly', original - WEEK)
    server.changed.remove(eid)
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)
    assert update(ctx, id=target['id'], calendars=[cid, mirror], scope='all')['status'] == 'updated'
    calls = len(server.calls)
    if truncate:   # the same read ends that series after the date: its copy takes both changes
        item = server.events[new]
        server.put({**item, 'recurrence': [item['recurrence'][0] + ';COUNT=2']})
    server.changed.append(eid)
    pull(ctx, cid)
    assert ctx.store.get_event(record['id'])['kept_master'] == target['id']
    assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [('13:00', '14:00')]
    assert listed(ctx, day, calendars=[cid]) == [MOVED] and writes_since(server, calls) == []
    later = [] if truncate else [('Weekly sync', '11:00', '12:00')]
    assert listed(ctx, day + WEEK, calendars=[cid]) == later
    assert [t[1:] for t in listed(ctx, day + WEEK, calendars=[mirror])] == [t[1:] for t in later]


def test_copies_no_read_could_move_are_not_read_every_pass():
    ctx, cid, server = google_feed()
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='full')
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    for external_id in ('weekly', last):   # both series have copies elsewhere: only a sent change would move them
        master = ctx.store.find_by_external(cid, external_id=external_id)
        assert update(ctx, id=master['id'], calendars=[cid, mirror], scope='all')['status'] == 'updated'
    stored, calls = copies(ctx, cid, eid), len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [] and copies(ctx, cid, eid) == stored and writes_since(server, calls) == []


def test_a_watch_of_a_record_waits_while_two_series_hold_the_date_and_holds_once_it_settles():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid, arguments = record['external_id'], watch(ctx, record['id'])
    unchanged = dict(server.events['weekly'])
    new = split(server, 'weekly', original - WEEK)
    ended, parent = server.events['weekly'], server.events.pop(new)
    server.events['weekly'] = unchanged
    server.changed = [eid]   # the date names a series no read has brought, while its old series runs on
    pull(ctx, cid)
    server.put(parent)
    server.changed.append(eid)
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)['id']
    (plain,) = [c for c in copies(ctx, cid, eid) if c['id'] != record['id']]
    assert plain['master_id'] == target and ctx.store.get_event(record['id'])['master_id'] != target
    reply = work(ctx, **arguments)
    assert reply['state'] == 'unavailable' and 'rebind' not in reply
    assert work(ctx, action='lookup', key='0' * 32, **arguments)['status'] == 'unavailable'
    assert work(ctx, **watch(ctx, plain['id']))['state'] == 'ready'   # the copy under the series Google names
    server.put(ended)
    pull(ctx, cid)
    (moved,) = copies(ctx, cid, eid)
    assert moved['id'] == record['id'] and moved['master_id'] == target
    assert work(ctx, **arguments)['state'] == 'ready' and listed(ctx, day) == [MOVED]


def test_a_watch_of_the_old_series_slot_waits_while_the_owners_cancellation_there_is_unconfirmed():
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    old = ctx.store.find_by_external(cid, external_id='weekly')
    (stale,) = [c for c in copies(ctx, cid, eid) if c['master_id'] == old['id']]
    arguments = watch(ctx, stale['id'])
    pull(ctx, cid)
    (current,) = copies(ctx, cid, eid)
    server.down = True
    assert json.loads(tools.cal_delete(ctx, id=current['id'], scope='this', confirm=True))['status'] == 'pending'
    server.down = False
    reply = work(ctx, **arguments)
    assert reply['state'] == 'unavailable' and 'rebind' not in reply   # neither ended nor elsewhere yet
    run_open_intents(ctx)
    reply = work(ctx, **arguments)
    assert reply['state'] == 'ended' and reply['windows'] == [] and 'rebind' not in reply


def test_a_watch_of_a_date_in_a_series_google_withdrew_asks_to_rebind_where_the_date_lives_on():
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    withdrawn = ctx.store.find_by_external(cid, external_id=last)
    (current,) = [c for c in copies(ctx, cid, eid) if c['master_id'] == withdrawn['id']]
    arguments = watch(ctx, current['id'])
    # The organizer undoes the split: the old series runs on, the new one is gone, the date names the old one again.
    server.put({**server.events['weekly'], 'recurrence': ['RRULE:FREQ=WEEKLY']})
    server.put({'id': last, 'status': 'cancelled'})
    server.put({**server.events[eid], 'recurringEventId': 'weekly'})
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == ['weekly'] and listed(ctx, day) == [MOVED]
    reply = work(ctx, **arguments)
    assert reply['state'] == 'unavailable' and reply.get('rebind') is True


# ── Review round 3: a receipt that goes on through the next split, an offline choice on a leaving copy, the owner's
# soft hour, an unconfirmed series deletion, two records back in the old series, an open card at a later join, the
# old slot's evidence, and both series selected while Google moves the date ─────────────────────────────────────

def test_a_notice_sent_for_another_copy_goes_on_with_the_date_through_the_next_split():
    ctx, cid, server = google_feed()
    rem.set_mode(ctx.store, cid, True)
    rem.set_rules(ctx.store, calendar_id=cid, calendar_offsets=[10])
    first, original, eid = moved_date(ctx, cid, server, week=3)
    day, at, channel = original - timedelta(hours=11), original + timedelta(hours=2) - timedelta(minutes=10), Channel()
    assert deliver(ctx, channel, at) == 1
    with calendar_2_2_0():
        middle = split(server, 'weekly', first + WEEK)
        pull(ctx, cid)
    assert len(copies(ctx, cid, eid)) == 2
    assert deliver(ctx, channel, at) == 0   # the copy under the new series takes the sent notice's receipt
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [middle]
    last = split(server, middle, first + 2 * WEEK)   # Google splits again before the date
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [last] and listed(ctx, day) == [MOVED]
    assert deliver(ctx, channel, at) == 0 and len(channel.sent) == 1


def test_an_offline_choice_on_a_copy_whose_series_leaves_does_not_go_on_with_the_date():
    ctx, cid, server = google_feed()
    day, original, eid, last = left_by_2_2_0(ctx, cid, server, 1)
    withdrawn = ctx.store.find_by_external(cid, external_id=last)
    (current,) = [c for c in copies(ctx, cid, eid) if c['master_id'] == withdrawn['id']]
    server.down = True   # the owner hides the date there offline: no confirmed choice yet
    assert update(ctx, id=current['id'], hidden=True)['status'] == 'pending'
    server.down = False
    # The organizer undoes the split before that change is sent: the old series runs on, the new one leaves.
    server.put({**server.events['weekly'], 'recurrence': ['RRULE:FREQ=WEEKLY']})
    server.put({'id': last, 'status': 'cancelled'})
    server.put({**server.events[eid], 'recurringEventId': 'weekly'})
    pull(ctx, cid)
    old = ctx.store.find_by_external(cid, external_id='weekly')
    (kept,) = [c for c in copies(ctx, cid, eid) if c['master_id'] == old['id']]
    assert kept['visibility'] != 'hidden'


@pytest.mark.parametrize('word', ['feed', 'exact_read'])
@pytest.mark.parametrize('choice', ['soft', 'unhide', 'hidden_default'])
def test_the_owners_latest_confirmed_choice_on_a_record_making_room_follows_the_date(word, choice):
    ctx, cid, server = google_feed()
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid = first['external_id']
    if choice == 'unhide':
        assert update(ctx, id=first['id'], hidden=True)['status'] in ('updated', 'pending')
        run_open_intents(ctx)
        pull(ctx, cid)
        assert ctx.store.get_event(first['id'])['visibility'] == 'hidden'
    elif choice == 'hidden_default':
        ctx.store.update_event(first['id'], {'visibility': 'hidden'})
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        parent = server.events.pop(new)
        server.changed.remove(new)
        pull(ctx, cid)   # 2.2.0 received the date a second time, as a record of its own ...
        server.put(parent)
        pull(ctx, cid)   # ... which joined the new series when it arrived
    (second,) = [c for c in copies(ctx, cid, eid) if c['id'] != first['id']]
    if choice == 'unhide':
        ctx.store.update_event(second['id'], {'visibility': 'hidden'})  # hide the surplus copy before explicitly showing it
        assert update(ctx, id=second['id'], hidden=False)['status'] in ('updated', 'pending')
    elif choice == 'soft':
        assert update(ctx, id=second['id'], availability='soft')['status'] in ('updated', 'pending')   # sent as busy
    run_open_intents(ctx)
    # Google's next word on the date comes in the feed, or the feed says nothing and an exact read settles it.
    server.changed = [i for i in server.changed if i != eid] + ([eid] if word == 'feed' else [])
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == ([eid] if word == 'exact_read' else [])
    (kept,) = copies(ctx, cid, eid)
    field, expected = ('availability', AVAIL_SOFT) if choice == 'soft' else (
        'visibility', 'shown' if choice == 'unhide' else 'hidden')
    assert kept['id'] == first['id'] and kept[field] == expected
    assert listed(ctx, day) == [MOVED] and writes_since(server, calls) == []


@pytest.mark.parametrize('scope', ['all', 'following'])
def test_a_watch_of_a_record_that_made_room_waits_while_the_owners_deletion_of_its_series_is_unconfirmed(scope):
    ctx, cid, server = google_feed()
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid = first['external_id']
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        parent = server.events.pop(new)
        server.changed.remove(new)
        pull(ctx, cid)
        server.put(parent)
        pull(ctx, cid)
    (second,) = [c for c in copies(ctx, cid, eid) if c['id'] != first['id']]
    arguments = watch(ctx, second['id'])
    pull(ctx, cid)
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == first['id'] and work(ctx, **arguments)['rebind'] is True
    server.down = True   # the owner deletes the series or truncates it at this date, offline
    address = kept['master_id'] if scope == 'all' else kept['id']
    assert json.loads(tools.cal_delete(ctx, id=address, scope=scope, expected_series_id=kept['master_id'], confirm=True))['status'] == 'pending'
    server.down = False
    reply = work(ctx, **arguments)
    assert reply['state'] == 'unavailable' and 'rebind' not in reply   # neither elsewhere nor ended yet
    run_open_intents(ctx)
    pull(ctx, cid)
    reply = work(ctx, **arguments)
    assert reply['state'] == 'ended' and reply['windows'] == [] and 'rebind' not in reply


@pytest.mark.parametrize('second_copy', ['clean', 'linked_then_read', 'linked_then_feed'])
def test_a_second_record_of_a_date_back_in_its_old_series_retires_as_its_date_and_no_lookup_finds_it(second_copy):
    ctx, cid, server = google_feed()
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid = first['external_id']
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        server.events.pop(new)   # the new series never reaches the calendar
        server.changed.remove(new)
        pull(ctx, cid)   # 2.2.0 received the date a second time, as a record of its own
    (second,) = [c for c in copies(ctx, cid, eid) if c['id'] != first['id']]
    assert not second['master_id'] and not second['kept_master'] and listed(ctx, day) == [MOVED, MOVED]
    watches = {}
    if second_copy != 'clean':   # the second record has a copy of its own in another calendar
        mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='busy')
        assert update(ctx, id=second['id'], calendars=[cid, mirror])['status'] == 'updated'
    else:
        watches = {row: watch(ctx, row) for row in (first['id'], second['id'])}
    # The organizer undoes the split: the old series runs on and the date names it again.
    server.put({**server.events['weekly'], 'recurrence': ['RRULE:FREQ=WEEKLY']})
    server.put({**server.events[eid], 'recurringEventId': 'weekly'})
    calls = len(server.calls)
    report = pull(ctx, cid)
    assert writes_since(server, calls) == []
    old = ctx.store.find_by_external(cid, external_id='weekly')['id']
    if second_copy != 'clean':
        assert [c['id'] for c in copies(ctx, cid, eid)] == [first['id'], second['id']]
        assert any('copies in other calendars' in gap for gap in report['parse_errors'])
        loose = ctx.store.get_event(second['id'])
        assert not loose['master_id'] and loose['kept_master'] == old
        calls = len(server.calls)
        pull(ctx, cid)
        assert event_reads(server, calls) == []
        server.changed = [eid]  # a new feed word still checks the join against the linked record
        assert any('copies in other calendars' in gap for gap in pull(ctx, cid)['parse_errors'])
        assert [c['id'] for c in copies(ctx, cid, eid)] == [first['id'], second['id']]
        assert update(ctx, id=second['id'], calendars=[cid])['status'] == 'updated'
        ctx.store.set_setting('widget_draft', {'event': {'id': second['id']}, 'inputs': {'title': 'Unsent edit'}})
        pull(ctx, cid)
        assert [c['id'] for c in copies(ctx, cid, eid)] == [first['id'], second['id']]
        ctx.store.delete_setting('widget_draft')
        server.changed = [eid] if second_copy == 'linked_then_feed' else []
        calls = len(server.calls)
        pull(ctx, cid)
        assert event_reads(server, calls) == ([eid] if second_copy == 'linked_then_read' else [])
        assert not writes_since(server, calls) and not listed(ctx, day, calendars=[mirror])
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == first['id'] and kept['kept_master'] == kept['master_id'] == old
    assert listed(ctx, day) == [MOVED] and ctx.store.get_event(second['id'])['deleted_at']
    assert ctx.store.find_by_external(cid, external_id=eid) is None   # no retired record stands for the instance
    if watches:
        assert work(ctx, **watches[first['id']])['state'] == 'ready'
        assert work(ctx, **watches[second['id']])['rebind'] is True
    server.put({**server.events[eid], 'summary': 'New version'})
    pull(ctx, cid)
    assert [c['id'] for c in copies(ctx, cid, eid)] == [first['id']]
    assert listed(ctx, day) == [('New version', '13:00', '14:00')]


def test_a_record_the_owners_open_card_holds_joins_a_series_that_arrives_later_only_once_the_card_closes():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    slot_watch = watch(ctx, record['master_id'] + '@' + record['recurrence_id'])
    ctx.store.set_setting('widget_draft', {'event': {'id': record['id'], 'title': 'Weekly sync'},
                                           'inputs': {'title': 'Weekly sync, agenda'}})
    new = split(server, 'weekly', original - WEEK)
    parent = server.events.pop(new)   # the new series comes a read later ...
    server.changed.remove(new)
    server.put({'id': 'weekly', 'status': 'cancelled'})   # ... and the old one leaves now
    calls = len(server.calls)
    pull(ctx, cid)
    held = ctx.store.get_event(record['id'])
    assert not held['deleted_at'] and held['status'] != 'cancelled' and not held['master_id']
    server.put(parent)
    report = pull(ctx, cid)
    assert not ctx.store.get_event(record['id'])['master_id']
    assert any('open card' in gap for gap in report['parse_errors'])
    ctx.store.set_setting('widget_draft', {})
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)['id']
    moved = ctx.store.get_event(record['id'])
    assert moved['kept_master'] == moved['master_id'] == target
    assert work(ctx, **slot_watch).get('rebind') is True
    assert listed(ctx, day) == [MOVED] and writes_since(server, calls) == []


def test_a_watch_of_the_old_series_slot_finds_a_received_record_that_moved_in_place():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid, direct = record['external_id'], watch(ctx, record['id'])
    old = ctx.store.find_by_external(cid, external_id='weekly')['id']
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        pull(ctx, cid)   # 2.2.0 left the record with its old series and a plain copy under the new one
    # Bound once the old series has its new end, so the watch's own series rule stays as it was bound.
    slot_watch = watch(ctx, old + '@' + record['recurrence_id'])
    assert slot_watch['event_id'] == old + '@' + record['recurrence_id']
    calls = len(server.calls)
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)['id']
    (moved,) = copies(ctx, cid, eid)
    assert moved['id'] == record['id'] and moved['master_id'] == target
    reply = work(ctx, **slot_watch)
    assert reply['state'] == 'unavailable' and reply.get('rebind') is True
    assert work(ctx, **direct)['state'] == 'ready'
    server.put({**cancelled('weekly', original), 'recurringEventId': new})   # Google cancels the date where it lives
    pull(ctx, cid)
    reply = work(ctx, **slot_watch)
    assert reply['state'] == 'ended' and reply['windows'] == [] and 'rebind' not in reply
    assert listed(ctx, day) == [] and writes_since(server, calls) == []


def test_a_selection_of_both_series_waits_while_the_date_stands_in_one_and_google_names_the_other():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid, direct = record['external_id'], watch(ctx, record['id'])
    old = ctx.store.find_by_external(cid, external_id='weekly')['id']
    calls = len(server.calls)
    unchanged = dict(server.events['weekly'])
    new = split(server, 'weekly', original - WEEK)
    ended, parent = server.events['weekly'], server.events.pop(new)
    server.events['weekly'] = unchanged
    server.changed = [eid]   # the date names a series no read has brought, while its old series runs on
    pull(ctx, cid)
    server.put(parent)       # that series arrives alone; the date there is only generated
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)['id']
    assert [(c['id'], c['master_id']) for c in copies(ctx, cid, eid)] == [(record['id'], old)]
    both = {'action': 'preview', 'series_ids': [old, target], 'minutes_before': 14 * 1440}
    reply = work(ctx, **both)
    assert reply['state'] == 'unavailable' and 'rebind' not in reply, reply   # one Google date, two keys
    assert work(ctx, **direct)['state'] == 'ready'
    server.put(ended)
    pull(ctx, cid)
    moved = ctx.store.get_event(record['id'])
    assert moved['master_id'] == moved['kept_master'] == target
    assert work(ctx, **both)['state'] == 'ready' and work(ctx, **direct)['state'] == 'ready'
    assert listed(ctx, day) == [MOVED] and writes_since(server, calls) == []


@pytest.mark.parametrize(('receipt', 'retime', 'transparency'), [
    ('sent', False, 'opaque'), ('unknown', False, 'transparent'), ('sent', True, 'opaque'),
])
def test_a_join_transfers_only_the_receipt_for_the_applied_hour(receipt, retime, transparency):
    ctx, cid, server = google_feed()
    rem.set_mode(ctx.store, cid, True)
    rem.set_rules(ctx.store, calendar_id=cid, calendar_offsets=[10])
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid = first['external_id']
    assert update(ctx, id=first['id'], availability='soft')['status'] in ('updated', 'pending')
    run_open_intents(ctx)
    assert ctx.store.get_event(first['id'])['availability'] == AVAIL_SOFT
    second_hour = original + timedelta(hours=4)
    with calendar_2_2_0():
        middle = split(server, 'weekly', original - WEEK)
        parent = server.events.pop(middle)
        server.changed.remove(middle)
        server.put({**server.events[eid], 'start': {'dateTime': second_hour.isoformat()},
                    'end': {'dateTime': (second_hour + timedelta(hours=1)).isoformat()},
                    'reminders': {'useDefault': True}})
        pull(ctx, cid)
        server.put(parent)
        pull(ctx, cid)
    (second,) = [c for c in copies(ctx, cid, eid) if c['id'] != first['id']]
    assert second['master_id'] and second['kept_master'] == second['master_id']
    at = second_hour - timedelta(minutes=10)
    channel = Channel()
    if receipt == 'sent':
        assert deliver(ctx, channel, at) == 1
    else:
        rem.plan(ctx.store, lambda start, end: ctx.occurrences(start, end), now=at)
        (due,) = [r for r in ctx.store.due_reminders(at) if r['event_id'] == second['master_id']]
        assert ctx.store.reserve_reminder_send([due['id']]) == [due['id']]
    assert any(r['state'] == receipt for r in ctx.store.settled_reminders_for_split(second['master_id'], second['recurrence_id']))

    calls = len(server.calls)
    latest = split(server, middle, original)
    new_hour = second_hour + timedelta(hours=int(retime))
    server.put({**server.events[eid], 'start': {'dateTime': new_hour.isoformat()},
                'end': {'dateTime': (new_hour + timedelta(hours=1)).isoformat()}, 'transparency': transparency})
    assert not pull(ctx, cid).get('parse_errors')
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == first['id'] and homes(ctx, cid, eid) == [latest]
    assert kept['availability'] == ('free' if transparency == 'transparent' else AVAIL_SOFT)
    assert listed(ctx, day) == [('Weekly sync', new_hour.strftime('%H:%M'), (new_hour + timedelta(hours=1)).strftime('%H:%M'))]
    carried = ctx.store.settled_reminders_for_split(kept['master_id'], kept['recurrence_id'])
    assert [r['state'] for r in carried] == ([] if retime else [receipt])
    assert deliver(ctx, channel, new_hour - timedelta(minutes=10)) == int(retime)
    assert event_reads(server, calls) == [] and writes_since(server, calls) == []


def test_a_received_record_in_a_linked_former_series_waits_for_a_new_word_or_unlink():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='full')
    old = ctx.store.get_event(record['master_id'])
    assert update(ctx, id=old['id'], calendars=[cid, mirror], scope='all')['status'] == 'updated'
    new = split(server, 'weekly', original - WEEK)
    report = pull(ctx, cid)
    assert any(record['id'] in gap and 'copies in other calendars' in gap for gap in report['parse_errors'])
    stored = copies(ctx, cid, eid)
    (current,) = [c for c in stored if c['id'] != record['id']]
    assert homes(ctx, cid, eid) == ['weekly', new]
    assert ctx.store.get_setting(google_split._WAITING + cid)[eid] == {'current': current['id']}
    calls = len(server.calls)
    pull(ctx, cid)
    pull(ctx, cid)
    assert event_reads(server, calls) == [] and copies(ctx, cid, eid) == stored
    server.changed = [eid]
    assert any('copies in other calendars' in gap for gap in pull(ctx, cid)['parse_errors'])
    assert update(ctx, id=old['id'], link_action='detach')['status'] == 'ok'
    calls = len(server.calls)
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid] and not writes_since(server, calls)
    assert [c['id'] for c in copies(ctx, cid, eid)] == [record['id']]
    assert homes(ctx, cid, eid) == [new] and listed(ctx, day, calendars=[cid]) == [MOVED]


def test_two_received_records_without_the_named_series_report_a_gap():
    ctx, cid, server = google_feed()
    _, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        server.changed.remove(new)
        server.events.pop(new)
        pull(ctx, cid)
    before, calls = copies(ctx, cid, eid), len(server.calls)
    assert len(before) == 2 and [bool(c['master_id']) for c in before] == [True, False]
    report = pull(ctx, cid)
    assert any(eid in gap and 'several separately received records' in gap for gap in report['parse_errors'])
    assert copies(ctx, cid, eid) == before and event_reads(server, calls) == [eid] and not writes_since(server, calls)


def test_an_exact_join_can_follow_an_earlier_join_that_diverged_the_same_series():
    ctx, cid, server = google_feed()
    mirror = add_local_calendar(ctx.store, 'source', publish_mode='full')
    original = _day(5, 11)
    ids = [server.put(instance('weekly', date, date + timedelta(hours=2)))['id'] for date in (original, original + WEEK)]
    pull(ctx, cid)
    records = {eid: ctx.store.find_by_external(cid, external_id=eid)['id'] for eid in ids}
    server.put(series('weekly', original, 'FREQ=WEEKLY'))
    pull(ctx, cid)
    master = ctx.store.find_by_external(cid, external_id='weekly')['id']
    assert update(ctx, id=master, calendars=[cid, mirror], scope='all')['status'] == 'updated'
    source = next(c for c in ctx.store.group_masters(ctx.store.get_event(master)['link_group_id']) if c['calendar_id'] == mirror)
    assert update(ctx, id=source['id'], link_action='source')['status'] == 'ok'
    for i, eid in enumerate(ids):
        assert ctx.store.detach_instance(records[eid])   # synthetic old state: a clean loose record and a plain slot
        assert ctx.store.insert_provider_exception(master, gevent_to_row(server.events[eid], cid, get_tz('UTC')))
        server.put({**server.events[eid], 'summary': f'Meeting {i}'})
    server.changed = []
    calls = len(server.calls)
    assert not pull(ctx, cid).get('parse_errors')
    assert event_reads(server, calls) == ids and writes_since(server, calls) == []
    assert ctx.store.get_event(master)['link_state'] == links.DIVERGED
    for i, eid in enumerate(ids):
        (joined,) = copies(ctx, cid, eid)
        assert joined['id'] == records[eid] and joined['master_id'] == master and joined['title'] == f'Meeting {i}'
        assert joined['link_state'] == links.DIVERGED


def test_a_join_does_not_republish_the_version_already_delivered_under_its_new_series(monkeypatch):
    ctx, cid, server = google_feed()
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='full')
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    unchanged = dict(server.events['weekly'])
    new = split(server, 'weekly', original - WEEK)
    ended = server.events['weekly']
    server.events['weekly'] = unchanged  # keep A active until B and its mirror have applied the date's latest version
    server.changed = [new]
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)['id']
    assert update(ctx, id=target, calendars=[cid, mirror], scope='all')['status'] == 'updated'
    server.put({**server.events[eid], 'start': {'dateTime': (original + timedelta(hours=4)).isoformat()},
                'end': {'dateTime': (original + timedelta(hours=5)).isoformat()}})
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == ['weekly', new]
    expected = [('Weekly sync', '15:00', '16:00')]
    assert listed(ctx, day, calendars=[mirror]) == expected

    updates, original_stage = [], ops.stage_series_slot

    def capture(*args):
        updates.append(args)
        return original_stage(*args)

    monkeypatch.setattr(ops, 'stage_series_slot', capture)
    server.put(ended)
    server.changed.append(eid)  # exact same ETag B already propagated
    calls = len(server.calls)
    assert not pull(ctx, cid).get('parse_errors')
    (joined,) = copies(ctx, cid, eid)
    assert joined['id'] == record['id'] and joined['master_id'] == target
    assert listed(ctx, day, calendars=[cid]) == listed(ctx, day, calendars=[mirror]) == expected
    assert updates == [] and not writes_since(server, calls)
