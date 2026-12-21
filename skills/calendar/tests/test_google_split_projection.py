"""Split sync's shared occurrence projection and work/notice consumers (synthetic Google only)."""
import json
from datetime import timedelta

import pytest

from test_calendar_provider_divergence import run_open_intents
from test_calendar_round2 import Channel
import ops
import reminders as rem
import tools
from model import get_tz, iso_utc
from providers_google import gevent_to_row
from test_google_split_twins import MOVED, WEEK, calendar_2_2_0, copies, received_under_series, split, watch, work
from test_held_google_instances import add_second_google_calendar, cancelled, free, google_feed, instance, listed, pull, series


def _new_series_arrives_alone(ctx, cid, server, *, own_copy=False, drafted=False):
    day, original, record, _ = received_under_series(ctx, cid, server, own_copy=own_copy)
    if drafted:
        ctx.store.set_setting('widget_draft', {'event': {'id': record['id']}, 'inputs': {'title': 'Unsent edit'}})
    unchanged = dict(server.events['weekly'])
    parent_id = split(server, 'weekly', original - WEEK)
    ended, parent = server.events['weekly'], server.events.pop(parent_id)
    server.events['weekly'] = unchanged
    server.changed = [record['external_id']]
    pull(ctx, cid)
    server.put(parent)
    pull(ctx, cid)
    target = ctx.store.find_by_external(cid, external_id=parent_id)
    (still_held,) = copies(ctx, cid, record['external_id'])
    assert still_held['id'] == record['id'] and still_held['master_id'] == record['master_id']
    assert still_held['kept_master'] == record['kept_master']
    assert json.loads(still_held['raw_payload'])['recurringEventId'] == parent_id
    return day, original, still_held, target, parent, ended


def test_virtual_destination_is_suppressed_for_lists_free_and_both_reminder_reads():
    ctx, cid, server = google_feed()
    rem.set_mode(ctx.store, cid, True)
    rem.set_rules(ctx.store, calendar_id=cid, calendar_offsets=[10])
    day, original, record, target, _, ended = _new_series_arrives_alone(ctx, cid, server)
    assert not ctx.store.exceptions_for(target['id'])  # the sync left a virtual slot, not a stored duplicate
    assert listed(ctx, day) == [MOVED]
    assert free(ctx, day) == [('09:00', '13:00'), ('14:00', '19:00')]

    at = original - timedelta(minutes=10)
    slot = iso_utc(original)
    rem.plan(ctx.store, ctx.occurrences, now=at)
    assert not ctx.store.due_reminders(at)
    # A planner from before the calendar view changed may already have queued the phantom.
    assert ctx.store.schedule_reminder(target['id'], slot, 10, iso_utc(at), rem.notice_id_for(target['id'], slot, 10, slot), slot)
    channel = Channel()
    assert rem.deliver_due(ctx.store, channel, ctx.tz, now=at)['sent'] == 0
    assert not channel.sent
    assert rem.deliver_due(ctx.store, channel, ctx.tz, now=at + timedelta(hours=2))['sent'] == 1

    # The temporary read projection does not mutate the old or new row, or settle the work selection.
    both = work(ctx, action='preview', series_ids=[record['master_id'], target['id']], minutes_before=14 * 1440)
    assert both['state'] == 'unavailable'
    server.put(ended)
    pull(ctx, cid)
    assert ctx.store.get_event(record['id'])['master_id'] == target['id'] and listed(ctx, day) == [MOVED]


def test_waiting_record_suppresses_virtual_destination_without_reporting_cancellation():
    ctx, cid, server = google_feed()
    day, original, record, target, _, _ = _new_series_arrives_alone(ctx, cid, server, own_copy=True)
    assert record['master_id'] == '' and record['kept_master']
    assert listed(ctx, day, calendars=[cid]) == [MOVED]
    assert free(ctx, day) == [('09:00', '13:00'), ('14:00', '19:00')]
    reply = json.loads(tools.cal_events(ctx, id=target['id'] + '@' + iso_utc(original)))
    assert reply['status'] == 'not_found' and 'event' not in reply and 'списка событий' in reply['message']
    live = json.loads(tools.cal_events(ctx, id=record['id']))['event']
    assert live['id'] == record['id'] and live['status'] == 'confirmed' and live['start'][11:16] == '13:00'


def test_exdate_in_former_series_keeps_drafted_crossing_at_its_real_time():
    ctx, cid, server = google_feed()
    rem.set_mode(ctx.store, cid, True)
    rem.set_rules(ctx.store, calendar_id=cid, calendar_offsets=[10])
    day, original, record, target, _, _ = _new_series_arrives_alone(ctx, cid, server, drafted=True)
    eid, home, slot = record['external_id'], record['master_id'], iso_utc(original)
    former = server.events['weekly']
    server.put({**former, 'recurrence': [*former['recurrence'], 'EXDATE:' + original.strftime('%Y%m%dT%H%M%SZ')]})
    pull(ctx, cid)
    assert slot in ops.excluded_slots(ctx.store.get_event(home))
    assert ctx.store.get_event(record['id'])['master_id'] == home
    assert not ctx.store.exceptions_for(target['id'])
    assert listed(ctx, day, calendars=[cid]) == [MOVED]
    assert free(ctx, day) == [('09:00', '13:00'), ('14:00', '19:00')]
    result = json.loads(tools.cal_events(ctx, id=record['id']))['event']
    assert result['id'] == record['id'] and result['series_id'] == home and result['start'][11:16] == '13:00'
    assert json.loads(tools.cal_events(ctx, id=target['id'] + '@' + slot))['status'] == 'not_found'
    with pytest.raises(ValueError, match='cancelled'):
        ops.resolve_occurrence(ctx.store, ctx.store.get_event(record['id']), '')

    at = original - timedelta(minutes=10)
    rem.plan(ctx.store, ctx.occurrences, now=at)
    assert not ctx.store.due_reminders(at)
    channel = Channel()
    assert rem.deliver_due(ctx.store, channel, ctx.tz, now=at + timedelta(hours=2))['sent'] == 1
    assert [r['id'] for r in copies(ctx, cid, eid)] == [record['id']]


@pytest.mark.parametrize('control', ['explicit', 'other_calendar', 'wrong_id', 'wrong_slot', 'unproven_slot'])
def test_projection_does_not_hide_dates_without_the_exact_unclaimed_google_address(control):
    ctx, cid, server = google_feed()
    day, original, record, target, parent, _ = _new_series_arrives_alone(ctx, cid, server)
    if control == 'explicit':
        other = gevent_to_row(instance(parent['id'], original, original + timedelta(hours=4), title='A different date'),
                              cid, get_tz('UTC'))
        ctx.store.insert_provider_exception(target['id'], other)
        assert listed(ctx, day) == [MOVED, ('A different date', '15:00', '16:00')]
    elif control == 'other_calendar':
        mirror = add_second_google_calendar(ctx.store)
        ctx.store.insert_provider_master(gevent_to_row(parent, mirror, get_tz('UTC')))
        assert listed(ctx, day, calendars=[cid]) == [MOVED]
        assert listed(ctx, day, calendars=[mirror]) == [('Weekly sync', '11:00', '12:00')]
    else:
        native = json.loads(record['raw_payload'])
        if control == 'wrong_id':
            native['id'] += '_different'
        else:
            stamp = original + timedelta(hours=int(control == 'wrong_slot'))
            if control == 'unproven_slot':
                stamp = stamp.replace(tzinfo=None)
            native['originalStartTime'] = {'dateTime': stamp.isoformat()}
        ctx.store.update_event(record['id'], {'raw_payload': json.dumps(native)})
        assert listed(ctx, day) == [('Weekly sync', '11:00', '12:00'), MOVED]


def _slot_watch_after_cut(ctx, cid, server):
    day, original, record, _ = received_under_series(ctx, cid, server)
    with calendar_2_2_0():
        parent_id = split(server, 'weekly', original - WEEK)
        pull(ctx, cid)
    arguments = watch(ctx, record['master_id'] + '@' + record['recurrence_id'])
    return day, original, record, parent_id, arguments


def test_old_slot_waits_for_unsettled_twins_and_ends_when_google_cancels_them():
    ctx, cid, server = google_feed()
    day, original, record, parent_id, arguments = _slot_watch_after_cut(ctx, cid, server)
    eid = record['external_id']
    assert len(copies(ctx, cid, eid)) == 2
    server.events[eid] = {**cancelled('weekly', original), 'recurringEventId': parent_id, 'etag': '"cancelled"'}
    pull(ctx, cid)  # exact read, no delta for this event; both stored addresses are cancelled
    old, current = sorted(copies(ctx, cid, eid), key=lambda copy: copy['id'] != record['id'])
    assert old['id'] == record['id'] and old['status'] == current['status'] == 'cancelled'
    assert listed(ctx, day) == []

    # The provider write might still be outstanding after the row looks synced (e.g. an older ACK).
    pending = ctx.store.add_intent('update', ctx.store.get_calendar(cid)['account_id'], cid, current['id'],
                                   {'changes': {'status': 'cancelled'}}, scope='this')
    reply = work(ctx, **arguments)
    assert reply['state'] == 'unavailable' and 'rebind' not in reply
    ctx.store.settle_intent(pending['id'], 'done', {'ok': True})
    reply = work(ctx, **arguments)
    assert reply['state'] == 'ended' and reply['windows'] == [] and 'rebind' not in reply


@pytest.mark.parametrize('third', ['live', 'pending', 'other_calendar'])
def test_old_slot_checks_third_google_copy_before_ending(third):
    ctx, cid, server = google_feed()
    _, original, record, parent_id, arguments = _slot_watch_after_cut(ctx, cid, server)
    eid = record['external_id']
    server.events[eid] = {**cancelled('weekly', original), 'recurringEventId': parent_id, 'etag': '"cancelled"'}
    pull(ctx, cid)
    pair = copies(ctx, cid, eid)
    assert len(pair) == 2 and all(row['status'] == 'cancelled' for row in pair)

    third_cid = add_second_google_calendar(ctx.store) if third == 'other_calendar' else cid
    parent = ctx.store.insert_provider_master(gevent_to_row(series('third', original - WEEK, 'FREQ=WEEKLY'),
                                                           third_cid, ctx.tz))
    native = {**instance('third', original, original + timedelta(hours=2)), 'id': eid}
    if third == 'pending':
        native['status'] = 'cancelled'
    extra = ctx.store.insert_provider_exception(parent['id'], gevent_to_row(native, third_cid, ctx.tz))
    assert extra is not None
    if third == 'pending':  # the only open intent belongs to the third copy's series, outside A and B
        pending = ctx.store.add_intent('update', ctx.store.get_calendar(cid)['account_id'], cid, parent['id'],
                                       {'changes': {'title': 'Pending owner change'}}, scope='all')
    result = work(ctx, **arguments)
    assert result['state'] == ('ended' if third == 'other_calendar' else 'unavailable') and 'rebind' not in result
    if third == 'pending':
        ctx.store.settle_intent(pending['id'], 'done', {'ok': True})
    elif third == 'live':
        ctx.store.update_event(extra['id'], {'status': 'cancelled'})
    assert work(ctx, **arguments)['state'] == 'ended'


@pytest.mark.parametrize('confirmed', [False, True], ids=['tombstone_only', 'owner_delete_ack'])
def test_healed_slot_requires_intent_evidence_to_end_after_a_whole_series_delete(confirmed):
    ctx, cid, server = google_feed()
    _, _, record, parent_id, arguments = _slot_watch_after_cut(ctx, cid, server)
    pull(ctx, cid)
    (kept,) = copies(ctx, cid, record['external_id'])
    target = ctx.store.find_by_external(cid, external_id=parent_id)
    assert kept['master_id'] == target['id'] and work(ctx, **arguments)['rebind'] is True
    if confirmed:
        server.down = True
        assert json.loads(tools.cal_delete(ctx, id=target['id'], scope='all', confirm=True))['status'] == 'pending'
        server.down = False
        reply = work(ctx, **arguments)
        assert reply['state'] == 'unavailable' and 'rebind' not in reply
        run_open_intents(ctx)
        # Observe the exact ACK, not a later sync that might produce a cancellation marker.
        assert ctx.store.confirmed_delete(target['id']) and ctx.store.get_event(target['id']) is None
    else:
        assert ctx.store.retire_provider_absent(target['id'], observed=target)
    reply = work(ctx, **arguments)
    assert 'rebind' not in reply and reply['state'] == ('ended' if confirmed else 'unavailable')
    if confirmed:
        assert reply['windows'] == []


def test_date_notice_transfer_uses_only_its_slot_and_legacy_receipts_at_that_hour():
    ctx, _, _ = google_feed()
    start = '2027-01-16T13:00:00+00:00'
    slot = '2027-01-16T11:00:00+00:00'
    neighbor = '2027-01-23T11:00:00+00:00'
    receipts = [
        ('exact', slot, start, 10, 'sent'),
        ('legacy', '', start.replace('+00:00', 'Z'), 15, 'unknown'),
        ('neighbor', neighbor, start, 20, 'sent'),   # different original, even at the same effective hour
        ('moved', slot, '2027-01-16T14:00:00+00:00', 25, 'unknown'),
        ('pending', slot, start, 30, 'scheduled'),
    ]
    fire = '2027-01-16T10:00:00+00:00'
    for notice, original, effective, offset, _state in receipts:
        ctx.store.schedule_reminder('old', effective, offset, fire, notice, original)
    states = {notice: state for notice, _, _, _, state in receipts}
    for reminder in ctx.store.due_reminders(ops._parse_occurrence_key(fire)):
        ctx.store.mark_reminder(reminder['id'], states[reminder['notice_id']])

    assert {r['notice_id'] for r in ctx.store.settled_reminders_for_date('old', slot)} == {'exact', 'legacy', 'moved'}
    ops.carry_date_notices(ctx.store, 'old', slot, 'new', '', {'start_utc': start, 'tz': 'UTC'})
    assert {(r['offset_min'], r['state']) for r in ctx.store.settled_reminders_for_date('new', '')} == {
        (10, 'sent'), (15, 'unknown'),
    }
