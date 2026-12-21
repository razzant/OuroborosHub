"""Google's "this and following" split, when a series leaves: what its retirement keeps of a date that lives on.

A leaving series takes its dates with it, except one Google still gives live: that one stays one meeting. It is never
revived from the empty address a moved date leaves behind, nor beside the record that already took it to the series
Google names; its copies take no date away from that series' copies; and the series waits while the owner's open
card or an incomplete read still needs its copy. In-memory Google change feed with synthetic events; no account,
token or network.
"""
import json
from datetime import timedelta

import pytest

from test_calendar_provider_divergence import _day, run_open_intents
from test_calendar_round2 import add_local_calendar
from test_held_google_instances import _moved_kept_date, cancelled, google_feed, listed, pull, series, update, writes_since
from test_google_split_twins import (MOVED, WEEK, calendar_2_2_0, copies, event_reads, homes, moved_date, own_copies,
                                     received_under_series, split)
from model import AVAIL_FREE, AVAIL_SOFT, PROVIDER_GOOGLE, PROVIDER_LOCAL, get_tz
from providers_google import gevent_to_row
from scripts import worker
import google_split
import links
import tools


def gaps(report):
    return report.get('parse_errors') or []


def test_a_record_that_joined_the_new_series_leaves_no_second_record_when_the_old_series_leaves_in_that_read():
    ctx, cid, server = google_feed()
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid = first['external_id']
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        parent = server.events.pop(new)   # 2.2.0 received the date again before its new series arrived
        server.changed.remove(new)
        pull(ctx, cid)
    (second,) = [c for c in copies(ctx, cid, eid) if c['id'] != first['id']]
    assert not second['master_id'] and listed(ctx, day) == [MOVED, MOVED]
    with ctx.store._conn() as c:   # the second record is the older one, so the date joins the new series with it
        c.execute('UPDATE events SET created_at=? WHERE id=?', ('2000-01-01T00:00:00Z', second['id']))
    server.put(parent)                                    # One read brings the new series,
    server.put({'id': 'weekly', 'status': 'cancelled'})   # the old one's end
    server.put(dict(server.events[eid]))                  # and the date under the new one.
    calls = len(server.calls)
    report = pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)
    assert [c['id'] for c in copies(ctx, cid, eid)] == [second['id']]
    assert ctx.store.get_event(second['id'])['kept_master'] == target['id']
    assert ctx.store.get_event(first['id'])['deleted_at'] and listed(ctx, day) == [MOVED]
    assert not any('same slot' in gap for gap in gaps(report))
    assert ctx.store.get_sync_state(cid)['cursor'] and writes_since(server, calls) == []
    # The new series leaves later, with the date: the record that made room does not come back either.
    server.put({**cancelled('weekly', original), 'recurringEventId': new})
    server.put({'id': new, 'status': 'cancelled'})
    pull(ctx, cid)
    assert [c for c in copies(ctx, cid, eid) if c['status'] != 'cancelled'] == []
    assert listed(ctx, day) == [] and ctx.store.get_event(first['id'])['deleted_at']
    assert writes_since(server, calls) == []


def test_a_slot_address_left_by_a_moved_date_never_stands_for_the_date():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    master = ctx.store.find_by_external(cid, external_id='weekly')
    basis = ctx.store.sync_basis(cid)   # the read begins
    # During it, an address of the date is left under the series (google_split.remember_slot), newer than the rest.
    google_split.remember_slot(ctx.store, record, master['id'])
    with ctx.store._conn() as c:
        c.execute("UPDATE events SET deleted_at='2999-01-01T00:00:00Z' WHERE master_id=? AND external_id=?"
                  " AND deleted_at IS NOT NULL", (master['id'], eid))
    assert ctx.store.retire_provider_absent(master['id'], basis[master['id']])   # the series leaves
    row = gevent_to_row(server.events[eid], cid, get_tz('UTC'))                   # Google still gives the date
    with ctx.store.transaction() as view:
        kept, stale = worker._keep_orphaned_instances(view, view.get_calendar(cid), master, [row], basis, {})
    assert [saved['id'] for saved, _ in kept] == [record['id']] and not stale
    saved = ctx.store.get_event(record['id'])
    assert not saved['deleted_at'] and saved['title'] == 'Weekly sync' and saved['etag'] and saved['raw_payload']
    assert [c['id'] for c in copies(ctx, cid, eid)] == [record['id']] and listed(ctx, day) == [MOVED]


@pytest.mark.parametrize('leave', ['cancelled', 'cancelled_new_later', 'missing'])
@pytest.mark.parametrize('own_copy', [False, True], ids=['attached', 'waiting'])
def test_the_first_read_after_the_old_series_leaves_keeps_the_record_and_no_empty_or_second_record(leave, own_copy):
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server, own_copy=own_copy)
    eid, own = record['external_id'], own_copies(ctx, record)
    calls = len(server.calls)
    new = split(server, 'weekly', original - WEEK)
    if leave == 'missing':   # the old series is gone; the next listing is a full one that does not show it
        del server.events['weekly']
        ctx.store.set_sync_state(cid, cursor='')
    else:
        server.put({'id': 'weekly', 'status': 'cancelled'})
    if leave == 'cancelled_new_later':
        server.events.pop(new)
        server.changed.remove(new)
    pull(ctx, cid)
    kept = ctx.store.get_event(record['id'])
    assert not kept['deleted_at'] and kept['status'] != 'cancelled' and own_copies(ctx, kept) == own
    live = copies(ctx, cid, eid)
    assert all(c['title'] and c['etag'] and c['raw_payload'] for c in live)   # no empty copy
    assert all(c['master_id'] for c in live if c['id'] != record['id'])     # no second record of its own
    assert set(listed(ctx, day, calendars=[cid])) == {MOVED}
    if leave == 'cancelled':
        assert [c['id'] for c in live] == [record['id']] and ctx.store.get_sync_state(cid)['cursor']
    assert writes_since(server, calls) == []


def test_a_received_date_of_a_series_copied_to_a_local_calendar_keeps_its_place_there_when_the_series_leaves():
    ctx, cid, server = google_feed()
    mirror = add_local_calendar(ctx.store, 'mirror', publish_mode='full')
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    old = ctx.store.find_by_external(cid, external_id='weekly')
    assert update(ctx, id=old['id'], calendars=[cid, mirror], scope='all')['status'] == 'updated'
    calls = len(server.calls)
    split(server, 'weekly', original - WEEK)
    server.put({'id': 'weekly', 'status': 'cancelled'})   # the copied series leaves in the read of the split
    pull(ctx, cid)
    kept = ctx.store.get_event(record['id'])
    assert not kept['deleted_at'] and kept['status'] != 'cancelled'
    assert all(c['title'] and c['etag'] for c in copies(ctx, cid, eid))
    assert set(listed(ctx, day, calendars=[cid])) == {MOVED}
    assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [('13:00', '14:00')]
    pull(ctx, cid)
    assert [c['id'] for c in copies(ctx, cid, eid)] == [record['id']] and listed(ctx, day, calendars=[cid]) == [MOVED]
    assert [t[1:] for t in listed(ctx, day, calendars=[mirror])] == [('13:00', '14:00')]
    assert writes_since(server, calls) == []


def test_a_date_of_a_leaving_copied_series_takes_no_date_from_the_source_copy_of_the_series_google_names():
    ctx, cid, server = google_feed()
    chosen = add_local_calendar(ctx.store, 'chosen', publish_mode='full')
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    old = ctx.store.find_by_external(cid, external_id='weekly')
    assert update(ctx, id=old['id'], calendars=[cid, chosen], scope='all')['status'] == 'updated'
    new = split(server, 'weekly', original - WEEK)
    server.changed.remove(eid)   # one read brings both series, a later one the date
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=new)
    assert update(ctx, id=target['id'], calendars=[cid, chosen], scope='all')['status'] == 'updated'
    source = next(m for m in ctx.store.group_masters(ctx.store.get_event(target['id'])['link_group_id'])
                  if m['calendar_id'] == chosen)
    assert update(ctx, id=source['id'], link_action='source')['status'] == 'ok'   # the new series follows that copy
    calls = len(server.calls)
    server.put({'id': 'weekly', 'status': 'cancelled'})   # the old series leaves in the read that brings the date
    server.changed.append(eid)
    report = pull(ctx, cid)
    kept = ctx.store.get_event(record['id'])
    assert not kept['deleted_at'] and kept['status'] != 'cancelled'
    assert [e for e in ctx.store.exceptions_for(source['id']) if e['status'] == 'cancelled'] == []
    assert [t[1:] for t in listed(ctx, day, calendars=[chosen])] == [('11:00', '12:00')]   # the source keeps its date
    assert any(eid in gap and chosen in gap and 'Nothing is sent' in gap for gap in gaps(report))
    assert MOVED in listed(ctx, day, calendars=[cid]) and writes_since(server, calls) == []


class _Destinations:
    """What _local_destinations reads: each calendar's provider and the link group of the series."""

    def __init__(self, providers, members):
        self.providers, self.members = providers, members

    def get_calendar(self, calendar_id):
        return {'id': calendar_id, 'provider': self.providers[calendar_id]}

    def group_members(self, group, include_deleted=False):
        return list(self.members)


def test_a_date_of_another_series_gets_its_own_copy_only_in_a_local_calendar_without_that_series_source():
    view = _Destinations({'here': PROVIDER_LOCAL, 'chosen': PROVIDER_LOCAL, 'work': PROVIDER_GOOGLE},
                         [{'id': 'new', 'master_id': '', 'is_primary': False, 'calendar_id': 'primary'},
                          {'id': 'copy', 'master_id': '', 'is_primary': True, 'calendar_id': 'chosen'}])
    date, leaving = {'id': 'record', 'external_id': 'instance_1'}, {'id': 'old'}
    series = {'id': 'new', 'calendar_id': 'primary', 'link_group_id': 'group'}
    found = []
    assert worker._local_destinations(view, date, series, leaving, ['chosen', 'here', 'work'], found) == ['here']
    # Another account's calendar and the calendar of that series' source copy keep what they have; nothing is sent.
    assert sorted(c for c in ('chosen', 'here', 'work') if any(f'calendar {c} ' in gap for gap in found)) == ['chosen', 'work']
    assert all(gap.startswith('Google instance instance_1:') and 'Nothing is sent' in gap for gap in found)
    alone = {**series, 'link_group_id': ''}   # a series without copies: its source is itself
    assert worker._local_destinations(view, date, alone, leaving, ['chosen', 'work'], []) == ['chosen']


@pytest.mark.parametrize('address', ['row', 'series_slot'])
def test_the_owners_open_card_on_a_copy_of_a_series_that_leaves_while_its_date_returns_keeps_that_copy(address):
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    day = original - timedelta(hours=11)
    new = split(server, 'weekly', first + WEEK)
    pull(ctx, cid)
    (copy,) = copies(ctx, cid, eid)
    assert ctx.store.get_event(copy['master_id'])['external_id'] == new
    target = copy['id'] if address == 'row' else copy['master_id'] + '@' + copy['recurrence_id']
    ctx.store.set_setting('widget_draft', {'event': {'id': target, 'title': 'Weekly sync'},
                                           'inputs': {'title': 'Weekly sync, agenda'}})
    calls = len(server.calls)
    # The organizer undoes the split while the owner's card is open on the new series' copy of the date.
    server.put({**server.events['weekly'], 'recurrence': ['RRULE:FREQ=WEEKLY']})
    server.put({'id': new, 'status': 'cancelled'})
    server.put({**server.events[eid], 'recurringEventId': 'weekly'})
    report = pull(ctx, cid)
    assert any(eid in gap and copy['id'] in gap and 'leaves once the card is closed' in gap for gap in gaps(report))
    assert not ctx.store.get_event(copy['id'])['deleted_at'] and not ctx.store.get_sync_state(cid)['cursor']
    assert MOVED in listed(ctx, day)
    ctx.store.set_setting('widget_draft', {})
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == ['weekly'] and listed(ctx, day) == [MOVED]
    assert ctx.store.find_by_external(cid, external_id=new)['deleted_at']
    assert writes_since(server, calls) == []


def test_a_series_that_leaves_while_its_moved_date_arrives_without_a_version_waits_for_a_complete_read():
    ctx, cid, server = google_feed()
    first, original, eid = moved_date(ctx, cid, server)
    day = original - timedelta(hours=11)
    (old,) = copies(ctx, cid, eid)
    new = split(server, 'weekly', first + WEEK)
    server.put({'id': 'weekly', 'status': 'cancelled'})   # The old series leaves in the read
    version = server.events[eid].pop('etag')               # that names the new one for the date without a version.
    calls = len(server.calls)
    report = pull(ctx, cid)
    assert any(eid in gap and old['id'] in gap and 'until a complete read' in gap for gap in gaps(report))
    assert homes(ctx, cid, eid) == ['weekly'] and MOVED in listed(ctx, day)
    assert not ctx.store.find_by_external(cid, external_id='weekly')['deleted_at']
    assert not ctx.store.get_sync_state(cid)['cursor']
    server.events[eid]['etag'] = version   # the next read, a full listing, gives the date complete
    pull(ctx, cid)
    assert homes(ctx, cid, eid) == [new] and listed(ctx, day) == [MOVED]
    assert ctx.store.find_by_external(cid, external_id='weekly')['deleted_at']
    assert writes_since(server, calls) == []


@pytest.mark.parametrize('address', ['row', 'series_slot'])
def test_a_leaving_series_keeps_a_drafted_received_record_beside_its_competitor(address):
    ctx, cid, server = google_feed()
    day, original, first, _ = received_under_series(ctx, cid, server)
    eid, old = first['external_id'], first['master_id']
    with calendar_2_2_0():
        new = split(server, 'weekly', original - WEEK)
        parent = server.events.pop(new)
        server.changed.remove(new)
        pull(ctx, cid)
        server.put(parent)
        pull(ctx, cid)
    (second,) = [row for row in copies(ctx, cid, eid) if row['id'] != first['id']]
    assert second['kept_master'] == second['master_id'] == ctx.store.find_by_external(cid, external_id=new)['id']
    draft = {'event': {'id': first['id'] if address == 'row' else old + '@' + first['recurrence_id']},
             'inputs': {'title': 'Unsaved agenda'}}
    ctx.store.set_setting('widget_draft', draft)
    calls = len(server.calls)
    server.put({'id': 'weekly', 'status': 'cancelled'})  # Only the series leaves in the delta; the instance GET names B.
    report = pull(ctx, cid)
    assert any(first['id'] in gap and 'leaves once the card is closed' in gap for gap in gaps(report))
    assert set(homes(ctx, cid, eid)) == {'weekly', new} and not ctx.store.get_event(old)['deleted_at']
    assert ctx.store.get_setting('widget_draft') == draft
    ctx.store.set_setting('widget_draft', {})
    pull(ctx, cid)
    assert [row['id'] for row in copies(ctx, cid, eid)] == [first['id']] and homes(ctx, cid, eid) == [new]
    assert ctx.store.get_event(old)['deleted_at'] and listed(ctx, day) == [MOVED]
    assert writes_since(server, calls) == []


def test_an_unopposed_received_record_keeps_its_drafted_id_without_holding_the_leaving_series():
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid, old = record['external_id'], record['master_id']
    draft = {'event': {'id': record['id']}, 'inputs': {'title': 'Unsaved agenda'}}
    ctx.store.set_setting('widget_draft', draft)
    new = split(server, 'weekly', original - WEEK)
    server.events.pop(new)
    server.changed = []
    server.put({'id': 'weekly', 'status': 'cancelled'})
    calls = len(server.calls)
    pull(ctx, cid)
    (survivor,) = copies(ctx, cid, eid)
    assert survivor['id'] == record['id'] and not survivor['master_id'] and not survivor['kept_master']
    assert ctx.store.get_event(old)['deleted_at'] and ctx.store.get_setting('widget_draft') == draft
    assert listed(ctx, day) == [MOVED] and writes_since(server, calls) == []


def _choose_local_source(ctx, cid, target):
    chosen = add_local_calendar(ctx.store, 'chosen', publish_mode='full')
    assert update(ctx, id=target['id'], calendars=[cid, chosen], scope='all')['status'] == 'updated'
    group = ctx.store.get_event(target['id'])['link_group_id']
    source = next(m for m in ctx.store.group_masters(group) if m['calendar_id'] == chosen)
    assert update(ctx, id=source['id'], link_action='source')['status'] == 'ok'
    return chosen, source


@pytest.mark.parametrize('adoption', ['attached', 'waiting', 'delayed', 'later_address', 'waiting_later_address',
                                     'later_address_before_attach'])
def test_the_exact_read_of_a_leaving_series_date_stops_following_the_new_series_source(adoption, monkeypatch):
    ctx, cid, server = google_feed()
    later = 'later_address' in adoption
    before_join = adoption == 'later_address_before_attach'
    deletions = []

    def delete_at_source():
        slot = ctx.store.get_event(record['id'])['recurrence_id']
        deletions.append(json.loads(tools.cal_delete(ctx, id=source['id'] + '@' + slot, scope='this', confirm=True)))
        run_open_intents(ctx)

    day, original, record, _ = received_under_series(ctx, cid, server, own_copy=adoption.startswith('waiting'))
    eid, own = record['external_id'], own_copies(ctx, record)
    before_split = server.events[eid]
    new = split(server, 'weekly', original - WEEK)
    if adoption == 'delayed' or later:
        parent = server.events.pop(new)
        server.changed = []
        if later:
            moved_event, server.events[eid] = server.events[eid], before_split
    else:
        server.changed.remove(eid)
        pull(ctx, cid)  # Make the destination series a follower before any read of the moved date.
        target = ctx.store.find_by_external(cid, external_id=new)
        chosen, source = _choose_local_source(ctx, cid, target)
        original_attach, before_attach = worker._attach_held_instances, []

        def observe_attach(store, calendar_id, connection):
            before_attach.append(store.get_event(target['id'])['link_state'])
            return original_attach(store, calendar_id, connection)

        monkeypatch.setattr(worker, '_attach_held_instances', observe_attach)
    calls = len(server.calls)
    server.put({'id': 'weekly', 'status': 'cancelled'})
    pull(ctx, cid)
    assert event_reads(server, calls) == [eid] and writes_since(server, calls) == []
    if adoption == 'delayed' or later:
        held = ctx.store.get_event(record['id'])
        assert not held['deleted_at'] and not held['master_id'] and own_copies(ctx, held) == own
        assert held['kept_master'] == (record['kept_master'] if later and own else '')
        server.put(parent)
        target = ctx.store.insert_provider_master(gevent_to_row(server.events[new], cid, get_tz('UTC')))
        chosen, source = _choose_local_source(ctx, cid, target)  # B has a source before the later attachment pass.
        if later:
            server.put(moved_event)
        if before_join:
            # The changed native address is visible as soon as the feed commits. A source command can run now.
            attach = worker._attach_held_instances

            def delete_between_transactions(store, calendar_id, connection):
                delete_at_source()
                return attach(store, calendar_id, connection)

            monkeypatch.setattr(worker, '_attach_held_instances', delete_between_transactions)
        calls = len(server.calls)
        pull(ctx, cid)
    else:
        assert before_attach == [links.DIVERGED]  # a source command between retirement and attachment is already safe
    assert writes_since(server, calls) == []
    moved = ctx.store.get_event(record['id'])
    assert moved['kept_master'] == target['id'] and moved['master_id'] == ('' if own else target['id'])
    assert ctx.store.get_event(target['id'])['link_state'] == links.DIVERGED
    assert own_copies(ctx, moved) == own
    if not own:
        assert moved['link_state'] == links.DIVERGED
    if not before_join:
        assert listed(ctx, day, calendars=[cid]) == [MOVED] and listed(ctx, day, calendars=[chosen])
        delete_at_source()
    (reply,) = deletions
    assert reply['status'] in ('deleted', 'pending'), reply
    kept = ctx.store.get_event(record['id'])
    assert not kept['deleted_at'] and kept['status'] != 'cancelled'
    assert listed(ctx, day, calendars=[cid]) == [MOVED] and listed(ctx, day, calendars=[chosen]) == []
    assert writes_since(server, calls) == []


@pytest.mark.parametrize('restore', [False, True])
def test_a_date_joining_its_original_series_leaves_the_source_relationship_unchanged(restore):
    ctx, cid, server = google_feed()
    if restore:
        _, _, record, _ = received_under_series(ctx, cid, server)
        native = server.events['weekly']
        server.put({'id': 'weekly', 'status': 'cancelled'})
        pull(ctx, cid)   # the GET still names A: its old address remains when the date goes loose
        assert not ctx.store.get_event(record['id'])['master_id']
        ctx.store.set_setting('widget_draft', {'event': {'id': record['id']}, 'inputs': {'title': 'Unsent edit'}})
        server.put(native)  # restore A itself, rather than introduce a different Google series
        pull(ctx, cid)
        target = ctx.store.find_by_external(cid, external_id='weekly')
        ctx.store.delete_setting('widget_draft')
    else:
        record, original = _moved_kept_date(ctx, cid, server, _day(5, 0) + 2 * WEEK)
        native = server.put(series('weekly', original - WEEK, 'FREQ=WEEKLY'))
        target = ctx.store.insert_provider_master(gevent_to_row(native, cid, get_tz('UTC')))
    _choose_local_source(ctx, cid, target)
    pull(ctx, cid)
    joined = ctx.store.get_event(record['id'])
    assert joined['master_id'] == joined['kept_master'] == target['id']
    assert joined['link_state'] == ctx.store.get_event(target['id'])['link_state'] == links.FOLLOWING


@pytest.mark.parametrize(('transparency', 'expected'), [('opaque', AVAIL_SOFT), ('transparent', AVAIL_FREE)])
def test_parent_departure_restoration_keeps_acknowledged_soft_unless_google_says_free(transparency, expected):
    ctx, cid, server = google_feed()
    day, original, record, _ = received_under_series(ctx, cid, server)
    eid = record['external_id']
    assert update(ctx, id=record['id'], availability=AVAIL_SOFT)['status'] in ('updated', 'pending')
    run_open_intents(ctx)
    pull(ctx, cid)
    assert ctx.store.get_event(record['id'])['availability'] == AVAIL_SOFT and server.events[eid]['transparency'] == 'opaque'
    new = split(server, 'weekly', original - WEEK)
    server.events[eid].update(transparency=transparency, etag=server._etag())
    server.changed.remove(eid)
    server.put({'id': 'weekly', 'status': 'cancelled'})
    calls = len(server.calls)
    pull(ctx, cid)
    (kept,) = copies(ctx, cid, eid)
    assert kept['id'] == record['id'] and kept['availability'] == expected
    assert homes(ctx, cid, eid) == [new] and listed(ctx, day) == [MOVED]
    assert event_reads(server, calls) == [eid] and writes_since(server, calls) == []
