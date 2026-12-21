"""A tool confirmation through a received Google date names the series its preview showed.

A received Google date keeps its ID when a sync attaches it to a series, moves it into another or releases it, so
``id=<date>`` with scope=all/following or any link_action can come to mean another series between a preview and its
confirmation, also while another chat previews the same date again. The preview only reads and returns
``expected_series_id`` of the row it showed; the confirmation must pass it back. These tests use an in-memory Google
change feed with synthetic events; no account, token or network.
"""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from test_calendar_round2 import add_local_calendar
from test_google_split_twins import WEEK, split
from test_held_google_instances import _day, _moved_kept_date, google_feed, listed, pull, series, update, writes_since
import ops
import plugin
import tools


def call(tool, ctx, **arguments):
    return json.loads(tool(ctx, **arguments))


def registered(ctx, monkeypatch):
    """The handlers plugin.register gives the agent, on this ctx (as in test_attendee_destinations)."""
    handlers = {}
    api = SimpleNamespace(
        register_tool=lambda **kw: handlers.update({kw['name']: kw['handler']}),
        register_route=lambda *a, **kw: None, register_ui_tab=lambda *a, **kw: None,
        register_companion_process=lambda *a, **kw: None)
    monkeypatch.setattr(plugin.tools, 'Context', lambda api: ctx)
    plugin.register(api)
    return handlers


@pytest.fixture
def received():
    """A received Google date under its series A, addressed by its own ID; ``move()`` splits A and the date joins B."""
    ctx, cid, server = google_feed()
    day = _day(5, 0) + 2 * WEEK
    record, original = _moved_kept_date(ctx, cid, server, day)
    server.put(series('weekly', original - 2 * WEEK, 'FREQ=WEEKLY'))
    assert pull(ctx, cid)['status'] == 'ok'
    parent = ctx.store.find_by_external(cid, external_id='weekly')['id']
    row = ctx.store.get_event(record['id'])
    assert row['master_id'] == row['kept_master'] == parent

    def move():
        new = split(server, 'weekly', original - WEEK)
        assert pull(ctx, cid)['status'] == 'ok'
        new_parent = ctx.store.find_by_external(cid, external_id=new)['id']
        row = ctx.store.get_event(record['id'])
        assert row['master_id'] == row['kept_master'] == new_parent != parent
        return new_parent

    return ctx, cid, server, day, record['id'], parent, move


def command(action, date, scope, cid, mirror):
    tool = tools.cal_delete if action == 'delete' else tools.cal_update
    return tool, {'id': date, 'scope': scope, **({'title': 'Owner edit'} if 'edit' in action else {}),
                  **({'calendars': [cid, mirror]} if 'assign' in action else {})}


@pytest.mark.parametrize('scope', ['all', 'this'])
@pytest.mark.parametrize('action', ['edit', 'delete'])
def test_waiting_date_confirmation_does_not_follow_it_to_another_series(action, scope):
    ctx, cid, server = google_feed()
    day = _day(5, 0) + 2 * WEEK
    record, original = _moved_kept_date(ctx, cid, server, day)
    date = record['id']
    own = add_local_calendar(ctx.store, 'Own date copy')
    mirror = add_local_calendar(ctx.store, 'B series copy', publish_mode='full')
    assert update(ctx, id=date, calendars=[cid, own])['status'] == 'updated'
    server.put(series('weekly', original - 2 * WEEK, 'FREQ=WEEKLY'))
    assert pull(ctx, cid)['status'] == 'ok'
    old = ctx.store.find_by_external(cid, external_id='weekly')['id']
    row = ctx.store.get_event(date)
    assert not row['master_id'] and row['kept_master'] == old
    tool, args = command(action, date, scope, cid, mirror)
    preview = call(tool, ctx, **args)
    assert preview['status'] == 'needs_confirm'
    if action == 'delete':
        assert mirror not in {entry['calendar_id'] for entry in preview['affected']}

    new = split(server, 'weekly', original - WEEK)
    assert pull(ctx, cid)['status'] == 'ok'
    target = ctx.store.find_by_external(cid, external_id=new)
    row = ctx.store.get_event(date)
    assert not row['master_id'] and row['kept_master'] == target['id'] != old
    assert update(ctx, id=target['id'], calendars=[cid, mirror], scope='all')['status'] == 'updated'
    fresh = call(tool, ctx, **args)
    if action == 'delete':
        assert mirror in {entry['calendar_id'] for entry in fresh['affected']}
    before = listed(ctx, day, calendars=[mirror])
    assert before == [('Weekly sync', '13:00', '14:00')]
    current = ctx.store.get_event(date)
    counts, calls = ctx.store.counts(), len(server.calls)
    rejected = call(tool, ctx, **args, confirm=True, expected_series_id=preview['expected_series_id'])
    assert rejected['status'] == 'error' and 'Серия этой даты изменилась' in rejected['message']
    assert ctx.store.get_event(date) == current and ctx.store.counts() == counts and writes_since(server, calls) == []
    assert listed(ctx, day, calendars=[mirror]) == before

    applied = call(tool, ctx, **args, confirm=True, expected_series_id=fresh['expected_series_id'])
    assert applied['status'] in (('deleted', 'pending') if action == 'delete' else ('updated', 'pending'))
    assert listed(ctx, day, calendars=[mirror]) == ([] if action == 'delete' else [('Owner edit', '13:00', '14:00')])
    assert listed(ctx, day + WEEK, calendars=[mirror]) == [('Weekly sync', '11:00', '12:00')]


@pytest.mark.parametrize('name', ['omitted', 'stale'])
@pytest.mark.parametrize('scope', ['all', 'following'])
@pytest.mark.parametrize('action', ['edit', 'assign', 'edit_assign', 'delete'])
def test_a_confirmation_that_does_not_name_the_current_series_changes_nothing(received, action, scope, name):
    ctx, cid, server, _, date, parent, move = received
    tool, arguments = command(action, date, scope, cid, add_local_calendar(ctx.store, 'Mirror'))
    preview = call(tool, ctx, **arguments)
    assert preview['status'] == 'needs_confirm' and preview['expected_series_id'] == parent
    new_parent = move()
    ids = [date, parent, new_parent]
    rows, intents = {eid: ctx.store.get_event(eid) for eid in ids}, {eid: ctx.store.intents_for_event(eid) for eid in ids}
    counts, calls = ctx.store.counts(), len(server.calls)
    # The tool itself answers, as JSON: a missing name is asked for, the series the preview showed is refused.
    result = call(tool, ctx, **arguments, **({'expected_series_id': parent} if name == 'stale' else {}), confirm=True)
    if name == 'stale':
        assert result['status'] == 'error' and 'Серия этой даты изменилась' in result['message']
    else:
        assert (result['status'], result['argument']) == ('argument_required', 'expected_series_id')
    assert result['message'].startswith('Ничего не изменено.')
    assert {eid: ctx.store.get_event(eid) for eid in ids} == rows
    assert {eid: ctx.store.intents_for_event(eid) for eid in ids} == intents
    assert ctx.store.counts() == counts and writes_since(server, calls) == []


@pytest.mark.parametrize('action', ['edit', 'assign', 'delete'])
def test_of_two_overlapping_previews_only_the_one_naming_the_current_series_confirms(received, action):
    ctx, cid, server, day, date, parent, move = received
    mirror = add_local_calendar(ctx.store, 'Mirror')
    tool, arguments = command(action, date, 'all', cid, mirror)

    def preview():   # a preview remembers nothing: another chat's preview of the same date cannot bind this one
        settings, counts = ctx.store.all_settings(), ctx.store.counts()
        answer = call(tool, ctx, **arguments)
        assert answer['status'] == 'needs_confirm'
        assert ctx.store.all_settings() == settings and ctx.store.counts() == counts
        return answer['expected_series_id']

    first = preview()            # request A, under series A
    new_parent = move()
    second = preview()           # request B, after the date joined series B
    assert (first, second) == (parent, new_parent)
    rows, calls = {eid: ctx.store.get_event(eid) for eid in (date, parent, new_parent)}, len(server.calls)
    missing = call(tool, ctx, **arguments, confirm=True)
    assert (missing['status'], missing['argument']) == ('argument_required', 'expected_series_id')
    stale = call(tool, ctx, **arguments, expected_series_id=first, confirm=True)
    assert stale['status'] == 'error' and 'Серия этой даты изменилась' in stale['message']
    assert {eid: ctx.store.get_event(eid) for eid in rows} == rows and writes_since(server, calls) == []
    # Request B names the series the date is in now: its confirmation applies there, and series A keeps its content.
    applied = call(tool, ctx, **arguments, expected_series_id=second, confirm=True)
    assert applied['status'] == ('deleted' if action == 'delete' else 'updated')
    if action == 'edit':
        assert ctx.store.get_event(new_parent)['title'] == 'Owner edit'
        assert ctx.store.get_event(parent)['title'] == 'Weekly sync'
    elif action == 'assign':
        assert [t[1:] for t in listed(ctx, day + WEEK, calendars=[mirror])] == [('11:00', '12:00')]
        assert listed(ctx, day - 2 * WEEK, calendars=[mirror]) == []
    else:
        assert listed(ctx, day + WEEK, calendars=[cid]) == []
        assert [t[1:] for t in listed(ctx, day - 2 * WEEK, calendars=[cid])] == [('11:00', '12:00')]


def test_a_delete_preview_names_the_series_of_the_row_it_showed(received, monkeypatch):
    ctx, _, server, _, date, parent, move = received
    original, moved = ops.deletion_preview, []

    def then_sync(*args, **kwargs):   # a sync attaches the date to B right after the preview listed series A
        affected = original(*args, **kwargs)
        moved.append(move())
        return affected

    monkeypatch.setattr(ops, 'deletion_preview', then_sync)
    preview = call(tools.cal_delete, ctx, id=date, scope='all')
    monkeypatch.setattr(ops, 'deletion_preview', original)
    assert moved and preview['status'] == 'needs_confirm' and parent in {e['event_id'] for e in preview['affected']}
    assert preview['expected_series_id'] == parent   # the series the preview listed, not the one the date is in now
    rows, calls = {eid: ctx.store.get_event(eid) for eid in (date, parent, moved[0])}, len(server.calls)
    refused = call(tools.cal_delete, ctx, id=date, scope='all', expected_series_id=preview['expected_series_id'], confirm=True)
    assert refused['status'] == 'error' and 'Серия этой даты изменилась' in refused['message']
    assert {eid: ctx.store.get_event(eid) for eid in rows} == rows and writes_since(server, calls) == []


@pytest.mark.parametrize('action,scope', [('edit', 'all'), ('assign', 'all'), ('edit_assign', 'all'),
                                          ('delete', 'all'), ('delete', 'following')])
def test_an_unchanged_series_takes_the_confirmation_that_names_it(received, action, scope):
    ctx, cid, server, day, date, parent, _ = received
    mirror = add_local_calendar(ctx.store, 'Mirror')
    tool, arguments = command(action, date, scope, cid, mirror)
    preview = call(tool, ctx, **arguments)
    assert preview['status'] == 'needs_confirm' and preview['expected_series_id'] == parent
    rows, calls = {eid: ctx.store.get_event(eid) for eid in (date, parent)}, len(server.calls)
    # Nothing moved, but any sync could move this date: without the name its confirmation changes nothing.
    missing = call(tool, ctx, **arguments, confirm=True)
    assert (missing['status'], missing['argument']) == ('argument_required', 'expected_series_id')
    assert {eid: ctx.store.get_event(eid) for eid in rows} == rows and writes_since(server, calls) == []
    result = call(tool, ctx, **arguments, expected_series_id=preview['expected_series_id'], confirm=True)
    assert result['status'] == ('deleted' if action == 'delete' else 'updated')
    if action == 'delete':
        assert listed(ctx, day + WEEK, calendars=[cid]) == []
    if 'edit' in action:
        assert ctx.store.get_event(parent)['title'] == 'Owner edit'
    if 'assign' in action:
        assert [t[1:] for t in listed(ctx, day + WEEK, calendars=[mirror])] == [('11:00', '12:00')]


def test_a_whole_date_delete_previewed_before_the_series_arrived_does_not_delete_the_series():
    ctx, cid, server = google_feed()
    day = _day(5, 0) + 2 * WEEK
    record, original = _moved_kept_date(ctx, cid, server, day)
    preview = call(tools.cal_delete, ctx, id=record['id'], scope='all')
    assert preview['status'] == 'needs_confirm'
    assert record['id'] in {entry['event_id'] for entry in preview['affected']}
    server.put(series('weekly', original - 2 * WEEK, 'FREQ=WEEKLY'))
    assert pull(ctx, cid)['status'] == 'ok'
    parent = ctx.store.find_by_external(cid, external_id='weekly')['id']
    assert ctx.store.get_event(record['id'])['master_id'] == parent   # scope=all through it now means the series
    rows, calls = {eid: ctx.store.get_event(eid) for eid in (record['id'], parent)}, len(server.calls)
    stale = call(tools.cal_delete, ctx, id=record['id'], scope='all', expected_series_id=preview['expected_series_id'], confirm=True)
    assert stale['status'] == 'error' and 'Серия этой даты изменилась' in stale['message']
    missing = call(tools.cal_delete, ctx, id=record['id'], scope='all', confirm=True)
    assert (missing['status'], missing['argument']) == ('argument_required', 'expected_series_id')
    assert {eid: ctx.store.get_event(eid) for eid in rows} == rows and writes_since(server, calls) == []


def test_a_combined_confirmation_reports_its_edit_when_the_assignment_finds_another_series(received, monkeypatch):
    ctx, cid, server, day, date, parent, move = received
    mirror = add_local_calendar(ctx.store, 'Mirror')
    arguments = {'id': date, 'scope': 'all', 'title': 'Edited on A', 'calendars': [cid, mirror]}
    assert call(tools.cal_update, ctx, **arguments)['expected_series_id'] == parent
    missing = call(tools.cal_update, ctx, **arguments, confirm=True)   # without the name neither part applies
    assert missing['status'] == 'argument_required' and ctx.store.get_event(parent)['title'] == 'Weekly sync'
    original, calls = ops.reassign_event, []

    def after_update(*args, **kwargs):
        assert ctx.store.get_event(parent)['title'] == 'Edited on A'
        move()
        calls.append(len(server.calls))
        return original(*args, **kwargs)

    monkeypatch.setattr(ops, 'reassign_event', after_update)
    result = call(tools.cal_update, ctx, **arguments, expected_series_id=parent, confirm=True)
    assert result['status'] == 'error' and result['assignments']
    assert result['message'].startswith('Назначение календарей не изменилось. Первое изменение уже обработано.')
    assert 'Серия этой даты изменилась' in result['message']
    assert calls and writes_since(server, calls[0]) == []
    assert listed(ctx, day, calendars=[mirror]) == []


def test_every_link_action_through_a_received_date_needs_the_series_its_preview_showed(received, monkeypatch):
    ctx, cid, server, _, date, parent, move = received
    agent = registered(ctx, monkeypatch)['cal_update']   # the registered tool returns a raised error as JSON
    for action in ('follow', 'source', 'detach'):
        preview = call(tools.cal_update, ctx, id=date, link_action=action)
        assert preview['status'] == 'needs_confirm' and preview['expected_series_id'] == parent
    new = move()
    mirror = add_local_calendar(ctx.store, 'Mirror')
    assert update(ctx, id=new, calendars=[cid, mirror], scope='all')['status'] == 'updated'   # a series address: no name
    group = ctx.store.get_event(new)['link_group_id']
    source = next(m for m in ctx.store.group_masters(group) if m['calendar_id'] == mirror)
    assert call(tools.cal_update, ctx, id=source['id'], link_action='source', confirm=True)['status'] == 'ok'
    before, calls = {eid: ctx.store.get_event(eid) for eid in (date, new)}, len(server.calls)
    # A sync can attach the date to a series, move it or release it, so every link action through it, also a one-date
    # Follow (scope=this) and source/detach, names the series.
    for action, scope in (('follow', 'all'), ('follow', 'this'), ('source', 'all'), ('detach', 'all')):
        link = {'id': date, 'link_action': action, 'scope': scope}
        missing = json.loads(agent(**link, confirm=True))
        assert (missing['status'], missing['argument']) == ('argument_required', 'expected_series_id')
        stale = json.loads(agent(**link, expected_series_id=parent, confirm=True))
        assert stale['status'] == 'error' and stale['message'].startswith('StaleSeriesBinding: Серия этой даты изменилась')
        with pytest.raises(ops.StaleSeriesBinding):   # raised to the widget's event/link, which answers 409
            tools.cal_update(ctx, **link, expected_series_id=parent, confirm=True)
    assert {eid: ctx.store.get_event(eid) for eid in before} == before and writes_since(server, calls) == []
    follow = {'id': date, 'link_action': 'follow', 'scope': 'all'}
    assert call(tools.cal_update, ctx, **follow)['expected_series_id'] == new
    assert call(tools.cal_update, ctx, **follow, expected_series_id=new, confirm=True)['status'] in ('ok', 'partial')


def test_series_addresses_and_single_date_edits_need_no_series_name(received):
    ctx, cid, server, day, date, parent, move = received
    # A series' own address cannot move: its preview names it, and a confirmation without the name applies as before.
    assert call(tools.cal_update, ctx, id=parent, scope='all', title='Series')['expected_series_id'] == parent
    assert update(ctx, id=parent, scope='all', title='Series')['status'] == 'updated'
    # One date (scope=this) through the date's ID is not bound: after a split it still edits only that date.
    single = call(tools.cal_update, ctx, id=date, title='One date')
    assert single['status'] == 'needs_confirm' and 'expected_series_id' not in single
    new_parent = move()
    assert update(ctx, id=date, title='One date')['status'] == 'updated'
    assert ctx.store.get_event(date)['title'] == 'One date' and ctx.store.get_event(new_parent)['title'] != 'One date'
    # series@date with scope=following names a fixed series too.
    tail = new_parent + '@' + ops.iso_utc(day + WEEK + timedelta(hours=11))   # the series' date a week after the moved one
    assert update(ctx, id=tail, scope='following', title='Renamed tail')['status'] in ('updated', 'pending')
