"""A widget card authorizes the series it displayed, even when a received date keeps its ID."""
import asyncio
import json
import re
from datetime import timedelta

import pytest

from test_calendar_round2 import Request, RouteAPI, make_context
from test_google_split_twins import split
from test_held_google_instances import _day, _moved_kept_date, add_local_calendar, google_feed, pull, series, writes_since
from test_widget_browser import SkillCase, WIDGET, event_row, expect, linked
import ops
import routes


def request(ctx, name, body=None):
    api = RouteAPI()
    routes.register_routes(api, lambda: ctx)
    req = Request(body)
    req.method = 'GET' if body is None else 'POST'
    response = asyncio.run(api.routes[name](req))
    return response.status_code, json.loads(response.body)


@pytest.fixture
def received_card():
    ctx, cid, server = google_feed()
    day = _day(5, 0) + timedelta(days=14)
    record, original = _moved_kept_date(ctx, cid, server, day)
    server.put(series('weekly', original - timedelta(days=14), 'FREQ=WEEKLY'))
    assert pull(ctx, cid)['status'] == 'ok'
    parent = ctx.store.find_by_external(cid, external_id='weekly')['id']
    assert ctx.store.get_event(record['id'])['master_id'] == parent
    assert ctx.store.get_setting('widget_draft') is None
    rows = routes.agenda_payload(ctx, 'day', day.date().isoformat(), [cid], False)['events']
    card, = [row for row in rows if row['id'] == record['id']]
    assert card['series_id'] == parent

    def move():
        new = split(server, 'weekly', original - timedelta(days=7))
        assert pull(ctx, cid)['status'] == 'ok'
        new_parent = ctx.store.find_by_external(cid, external_id=new)['id']
        row = ctx.store.get_event(record['id'])
        assert row['master_id'] == row['kept_master'] == new_parent != parent
        return new_parent

    return ctx, cid, server, card, move


@pytest.mark.parametrize('scope', ['all', 'following'])
@pytest.mark.parametrize('action,operation', [('update', 'update_event'), ('delete', 'delete_event'), ('assign', 'reassign_event')])
def test_split_after_http_lookup_is_refused_at_each_write_boundary(received_card, monkeypatch, scope, action, operation):
    ctx, cid, server, card, move = received_card
    mirror = add_local_calendar(ctx.store, 'Mirror')
    command = {'id': card['id'], 'scope': scope, 'expected_series_id': card['series_id']}
    command.update({'title': 'Owner edit'} if action == 'update' else {'calendars': [cid, mirror]} if action == 'assign' else {})
    original = getattr(ops, operation)
    after_sync = {}

    def move_before_stage(*args, **kwargs):
        new_parent = move()
        ids = [card['id'], card['series_id'], new_parent]
        after_sync.update(rows={eid: ctx.store.get_event(eid) for eid in ids},
                          intents={eid: ctx.store.intents_for_event(eid) for eid in ids},
                          counts=ctx.store.counts(), calls=len(server.calls))
        return original(*args, **kwargs)

    monkeypatch.setattr(ops, operation, move_before_stage)
    status, result = request(ctx, 'event/delete' if action == 'delete' else 'event/update', command)
    assert after_sync and status == 409 and 'Серия этой даты изменилась' in result['message']
    assert {eid: ctx.store.get_event(eid) for eid in after_sync['rows']} == after_sync['rows']
    assert {eid: ctx.store.intents_for_event(eid) for eid in after_sync['intents']} == after_sync['intents']
    assert ctx.store.counts() == after_sync['counts'] and writes_since(server, after_sync['calls']) == []


@pytest.mark.parametrize('legacy', [False, True])
def test_restored_draft_does_not_adopt_current_series(received_card, legacy):
    ctx, _, server, card, move = received_card
    new_parent = move()  # the card was open but had no draft until after the sync
    event = {'id': card['id'], 'title': card['title'], 'series': True}
    if not legacy:
        event['series_id'] = card['series_id']
    draft = {'event': event, 'inputs': {'title': 'Unfinished edit', 'scope': 'all'}}
    assert request(ctx, 'draft', {'draft': draft}) == (200, {'status': 'ok', 'draft': draft})
    _, loaded = request(ctx, 'draft')
    expected = loaded['draft']['event'].get('series_id', '')
    before, calls = ctx.store.get_event(new_parent), len(server.calls)
    command = {'id': card['id'], 'scope': 'all', 'title': 'Unfinished edit', 'expected_series_id': expected}
    status, result = request(ctx, 'event/update', command)
    assert status == 409 and 'Открой событие заново' in result['message']
    assert ctx.store.get_event(new_parent) == before and writes_since(server, calls) == []
    assert request(ctx, 'draft')[1]['draft'] == draft


def test_matching_series_and_legacy_command_keep_working_and_single_date_does_not_follow_scope(received_card):
    ctx, cid, server, card, move = received_card
    command = {'id': card['id'], 'scope': 'all', 'title': 'Edited on A', 'expected_series_id': card['series_id']}
    assert request(ctx, 'event/update', command)[0] == 200
    assert ctx.store.get_event(card['series_id'])['title'] == 'Edited on A'
    new_parent = move()
    single = {**command, 'scope': 'this', 'title': 'One date only'}
    assert request(ctx, 'event/update', single)[0] == 200
    assert ctx.store.get_event(card['id'])['title'] == 'One date only'
    assert ctx.store.get_event(new_parent)['title'] == 'Edited on A'
    legacy = {'id': card['id'], 'scope': 'all', 'title': 'Legacy command'}
    assert request(ctx, 'event/update', legacy)[0] == 200
    assert ctx.store.get_event(new_parent)['title'] == 'Legacy command'
    mirror = add_local_calendar(ctx.store, 'Mirror')
    assert request(ctx, 'event/update', {**legacy, 'calendars': [cid, mirror], 'expected_series_id': new_parent})[0] == 200
    group = ctx.store.get_event(new_parent)['link_group_id']
    assert {m['calendar_id'] for m in ctx.store.group_masters(group)} == {cid, mirror}


def test_follow_on_an_open_card_cannot_overwrite_the_new_series(received_card):
    ctx, cid, server, card, move = received_card
    new = move()
    mirror = add_local_calendar(ctx.store, 'Mirror')
    assert request(ctx, 'event/update', {'id': new, 'calendars': [cid, mirror], 'scope': 'all'})[0] == 200
    group = ctx.store.get_event(new)['link_group_id']
    source = next(m for m in ctx.store.group_masters(group) if m['calendar_id'] == mirror)
    assert request(ctx, 'event/link', {'id': source['id'], 'action': 'source'})[0] == 200
    before, calls = ctx.store.get_event(new), len(server.calls)
    command = {'id': card['id'], 'action': 'follow', 'scope': 'all', 'expected_series_id': card['series_id']}
    assert request(ctx, 'event/link', command)[0] == 409
    assert ctx.store.get_event(new) == before and writes_since(server, calls) == []
    assert request(ctx, 'event/link', {**command, 'expected_series_id': new})[0] == 200


def test_link_actions_from_a_single_date_card_are_refused_once_the_date_joined_a_series():
    ctx, cid, server = google_feed()
    day = _day(5, 0) + timedelta(days=14)
    record, original = _moved_kept_date(ctx, cid, server, day)
    rows = routes.agenda_payload(ctx, 'day', day.date().isoformat(), [cid], False)['events']
    card, = [row for row in rows if row['id'] == record['id']]
    assert 'series_id' not in card and 'rrule' not in card   # listed before its series arrived: a single-date card
    command = {'id': card['id'], 'action': 'follow', 'scope': 'all', 'expected_series_id': card['expected_series_id']}
    server.put(series('weekly', original - timedelta(days=14), 'FREQ=WEEKLY'))
    assert pull(ctx, cid)['status'] == 'ok'
    parent = ctx.store.find_by_external(cid, external_id='weekly')['id']
    assert ctx.store.get_event(record['id'])['master_id'] == parent
    mirror = add_local_calendar(ctx.store, 'Mirror')
    assert request(ctx, 'event/update', {'id': parent, 'calendars': [cid, mirror], 'scope': 'all'})[0] == 200
    group = ctx.store.get_event(parent)['link_group_id']
    source = next(m for m in ctx.store.group_masters(group) if m['calendar_id'] == mirror)
    assert request(ctx, 'event/link', {'id': source['id'], 'action': 'source'})[0] == 200
    before, calls = ctx.store.get_event(parent), len(server.calls)
    status, result = request(ctx, 'event/link', command)   # scope=all through the date would now make the series follow
    assert status == 409 and 'Серия этой даты изменилась' in result['message']
    status, result = request(ctx, 'event/link', {**command, 'action': 'detach'})   # the card names the date for detach too
    assert status == 409 and 'Серия этой даты изменилась' in result['message']
    assert ctx.store.get_event(parent) == before and writes_since(server, calls) == []


def test_follow_from_a_single_date_card_of_an_event_outside_any_series_still_applies():
    ctx = make_context()
    cid = ctx.store.default_calendar()['id']
    mirror = add_local_calendar(ctx.store, 'Mirror')
    status, created = request(ctx, 'event', {'title': 'Planning', 'start': '2030-10-04T11:00:00+00:00', 'calendars': [cid, mirror]})
    assert status == 200
    eid = created['event']['id']
    copy = next(m for m in ctx.store.group_masters(ctx.store.get_event(eid)['link_group_id']) if m['calendar_id'] == mirror)
    assert request(ctx, 'event/link', {'id': copy['id'], 'action': 'source'})[0] == 200
    status, result = request(ctx, 'event/link', {'id': eid, 'action': 'follow', 'scope': 'all', 'expected_series_id': eid})
    assert status == 200 and result['status'] in ('ok', 'partial')


@pytest.mark.parametrize('scope', ['all', 'this'])
def test_waiting_card_cannot_edit_after_attachment_to_the_same_parent(scope):
    ctx, cid, server = google_feed()
    day = _day(5, 0) + timedelta(days=14)
    record, original = _moved_kept_date(ctx, cid, server, day)
    own = add_local_calendar(ctx.store, 'Own date copy')
    assert request(ctx, 'event/update', {'id': record['id'], 'calendars': [cid, own]})[0] == 200
    server.put(series('weekly', original - timedelta(days=14), 'FREQ=WEEKLY'))
    assert pull(ctx, cid)['status'] == 'ok'
    parent = ctx.store.find_by_external(cid, external_id='weekly')['id']
    row = ctx.store.get_event(record['id'])
    assert not row['master_id'] and row['kept_master'] == parent
    [card] = routes.agenda_payload(ctx, 'day', day.date().isoformat(), [cid], False)['events']
    assert card['id'] == record['id'] and 'series_id' not in card

    # Remove the separate copy, then attach in place as sync does; the local parent ID stays the same.
    assert request(ctx, 'event/update', {'id': card['id'], 'calendars': [cid]})[0] == 200
    assert ctx.store.attach_instance(card['id'], parent) == ''
    row = ctx.store.get_event(card['id'])
    assert row['master_id'] == row['kept_master'] == parent
    counts, calls = ctx.store.counts(), len(server.calls)
    status, result = request(ctx, 'event/update', {'id': card['id'], 'title': 'Edited', 'scope': scope,
                                                   'expected_series_id': card['expected_series_id']})
    assert status == 409 and 'Серия этой даты изменилась' in result['message']
    assert ctx.store.get_event(card['id']) == row and ctx.store.counts() == counts and writes_since(server, calls) == []


def test_combined_edit_reports_content_outcome_when_assignment_loses_binding(received_card, monkeypatch):
    ctx, cid, server, card, move = received_card
    mirror = add_local_calendar(ctx.store, 'Mirror')
    original = ops.reassign_event
    calls = []

    def after_update(*args, **kwargs):
        assert ctx.store.get_event(card['series_id'])['title'] == 'Edited on A'
        move()
        calls.append(len(server.calls))
        return original(*args, **kwargs)

    monkeypatch.setattr(ops, 'reassign_event', after_update)
    status, result = request(ctx, 'event/update', {'id': card['id'], 'scope': 'all', 'title': 'Edited on A',
                                                   'expected_series_id': card['series_id'], 'calendars': [cid, mirror]})
    assert status == 409 and result['assignments']
    assert calls and writes_since(server, calls[0]) == []
    assert not routes.agenda_payload(ctx, 'day', card['start'][:10], [mirror], False)['events']


def test_following_can_reassign_the_suffix_it_just_created_from_an_ordinary_override():
    ctx = make_context()
    cid = ctx.store.default_calendar()['id']
    status, created = request(ctx, 'event', {'title': 'The series', 'start': '2030-10-04T11:00:00+00:00',
                                              'rrule': 'FREQ=DAILY;COUNT=5', 'calendars': [cid]})
    assert status == 200
    mid = created['event']['id']
    master = ctx.store.get_event(mid)
    slot = ops.iso_utc(ops.parse_stored(master['start_utc']) + timedelta(days=2))
    assert request(ctx, 'event/update', {'id': f'{mid}@{slot}', 'scope': 'this', 'title': 'Date edit'})[0] == 200
    override, = ctx.store.exceptions_for(mid)
    assert not override['kept_master']
    # A pre-upgrade draft of a regular override still works, even with no captured series.
    assert request(ctx, 'event/update', {'id': override['id'], 'scope': 'all', 'expected_series_id': '',
                                         'title': 'Legacy draft'})[0] == 200
    mirror = add_local_calendar(ctx.store, 'Mirror')
    status, answer = request(ctx, 'event/update', {'id': override['id'], 'scope': 'following',
                                                   'expected_series_id': mid, 'title': 'Suffix', 'calendars': [cid, mirror]})
    assert status == 200 and answer['status'] == 'ok' and answer['reassign']['added']
    new_parent = ctx.store.get_event(override['id'])['master_id']
    assert new_parent and new_parent != mid
    suffix = ctx.store.get_event(new_parent)
    assert suffix['title'] == 'Suffix' and not ctx.store.get_event(mid)['link_group_id']
    assert {m['calendar_id'] for m in ctx.store.group_masters(suffix['link_group_id'])} == {cid, mirror}


class TestWidgetSplitCardBinding(SkillCase):
    def test_follow_sends_the_series_seen_when_the_card_opened(self):
        _, details = linked('diverged')
        date = {**details['cp'], 'id': 'received-date', 'series_id': 'series-a'}
        self.mount_skill(events=[date], eventGet={date['id']: {**date, 'series_id': 'cp'}})
        self.route('event/link', {'status': 'error', 'message': 'Series changed'}, status=409)
        self.page.locator('.ev').click()
        box = self.page.locator('.linkbox')
        box.get_by_role('button', name='Следовать источнику', exact=True).click()
        box.get_by_role('button', name='Применить').click()
        expect(box.locator('.status.err')).to_have_text('Series changed')
        self.assertEqual(self.sent('event/link')[-1]['body']['expected_series_id'], 'series-a')

    def test_follow_from_a_single_date_card_names_the_date_itself(self):
        _, details = linked('diverged')
        date = {**details['cp'], 'id': 'received-date'}   # listed before it joined a series: no series_id, no rrule
        self.mount_skill(events=[date], eventGet={date['id']: {**date, 'series_id': 'series-b'}})
        self.route('event/link', {'status': 'error', 'message': 'Series changed'}, status=409)
        self.page.locator('.ev').click()
        box = self.page.locator('.linkbox')
        box.get_by_role('button', name='Следовать источнику', exact=True).click()
        box.get_by_role('button', name='Применить').click()
        expect(box.locator('.status.err')).to_have_text('Series changed')
        self.assertEqual(self.sent('event/link')[-1]['body'],
                         {'id': 'received-date', 'action': 'follow', 'scope': 'all', 'expected_series_id': 'received-date'})
        # Detach names the date too: a sync can attach it to a series or release it from one.
        box.get_by_role('button', name='Отмена').click()
        box.get_by_role('button', name='Отвязать', exact=True).click()
        box.get_by_role('button', name='Применить').click()
        expect(box.locator('.status.err')).to_have_text('Series changed')
        self.assertEqual(len(self.sent('event/link')), 2)
        self.assertEqual(self.sent('event/link')[-1]['body'],
                         {'id': 'received-date', 'action': 'detach', 'scope': 'all', 'expected_series_id': 'received-date'})

    def test_waiting_card_keeps_its_binding_and_one_date_scope_after_refresh(self):
        row = {**event_row('received-date', 'work', 'Work'), 'expected_series_id': 'waiting:series-a'}
        self.mount_skill(events=[row], eventGet={row['id']: {**row, 'expected_series_id': 'waiting:series-b'}})
        self.route('event/update', {'status': 'error', 'message': 'Series changed'}, status=409)
        self.route('event/delete', {'status': 'error', 'message': 'Series changed'}, status=409)
        self.page.locator('.ev').click()
        expect(self.page.locator('.card .status')).to_have_text('')
        expect(self.page.locator('.card select').filter(has=self.page.locator('option[value=following]'))).to_have_count(0)
        self.page.get_by_placeholder('Название', exact=True).fill('Edit')
        self.page.get_by_role('button', name='Сохранить', exact=True).click()
        expect(self.page.locator('.card .status')).to_have_text('Series changed')
        self.page.get_by_role('button', name='Удалить', exact=True).click()
        self.page.get_by_role('button', name=re.compile('Точно удалить')).click()
        expect(self.page.locator('.card .status')).to_have_text('Series changed')
        for endpoint in ('event/update', 'event/delete'):
            body = self.sent(endpoint)[-1]['body']
            self.assertEqual((body['scope'], body['expected_series_id']), ('this', 'waiting:series-a'))

    def test_initial_agenda_series_survives_details_refresh_and_draft_restore(self):
        row = event_row('received-date', 'work', 'Work', series_id='series-a')
        details = {**row, 'series_id': 'series-b'}
        self.mount_skill(events=[row], eventGet={row['id']: details})
        self.page.locator('.ev').click()
        expect(self.page.locator('.card .status')).to_have_text('')
        self.assertIsNone(self.page.evaluate('backend.draft'))
        self.route('event/update', {'status': 'error', 'message': 'Series changed'}, status=409)
        self.page.get_by_placeholder('Название', exact=True).fill('Unfinished edit')
        scope = self.page.locator('.card select').filter(has=self.page.locator('option[value=following]'))
        scope.select_option('all')
        self.page.get_by_role('button', name='Сохранить', exact=True).click()
        expect(self.page.locator('.card .status')).to_have_text('Series changed')
        self.assertEqual(self.sent('event/update')[-1]['body']['expected_series_id'], 'series-a')

        self.page.evaluate('async () => { for (const dispose of disposers) await dispose(); }')
        self.assertEqual(self.page.evaluate('backend.draft.event.series_id'), 'series-a')
        self.page.evaluate("document.querySelector('#root').innerHTML = ''; window.disposers.length = 0; backend.events[0].series_id = 'series-b'")
        self.page.add_script_tag(content=WIDGET.read_text(encoding='utf-8'))
        self.page.get_by_role('button', name='Восстановить', exact=True).click()
        self.calls_reach('event/get', 2)
        expect(self.page.get_by_placeholder('Название', exact=True)).to_have_value('Unfinished edit')
        self.route('event/delete', {'status': 'error', 'message': 'Series changed'}, status=409)
        scope.select_option('following')
        self.page.get_by_role('button', name='Удалить', exact=True).click()
        self.page.get_by_role('button', name=re.compile('Точно удалить')).click()
        expect(self.page.locator('.card .status')).to_have_text('Series changed')
        self.assertEqual(self.sent('event/delete')[-1]['body']['expected_series_id'], 'series-a')
