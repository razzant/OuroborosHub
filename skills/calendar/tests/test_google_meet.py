"""Google Meet on request: what the preview showed is the one operation that is written, recovered, repeated and read back."""
import contextlib
import io
import json
import re
import threading
import urllib.error
import urllib.parse
from datetime import timedelta

import pytest

from test_attendee_destinations import registered
from test_calendar_provider_divergence import FakeGoogle, google_context, run_open_intents, sync
from test_calendar_round2 import add_external_calendar, add_local_calendar
import management
import ops
import plugin
import providers_google
import tools
from model import get_tz, now_utc
from providers_google import GoogleAdapter, google_meet_outcome
from store import Store

LINK = 'https://meet.google.com/abc-defg-hij'
START = '2027-03-10T09:00Z'
OWNER = 'google:owner@example.test'
SECOND = 'google:second@example.test'


class Google(FakeGoogle):
    """Google around the shared fake: an event ID belongs to one calendar, and an accepted insert gets a page address,
    a conference in the state ``code`` and, with ``guests``, Google's own guest details in its own order."""

    def __init__(self, code='success', guests=False):
        super().__init__()
        self.code, self.guests, self.calendars, self.refusals = code, guests, {}, {}

    def request(self, method, path, params=None, body=None, headers=None, _retry=True, compose=None):
        self.events = self.calendars.setdefault(urllib.parse.unquote(path.split('/')[2]), {})
        if compose is not None:   # like the transport: the token first, then what the request says
            self.adapter._prepare_write()
            params, body = compose()
        return super().request(method, path, params, body, headers, _retry)

    def _apply(self, method, path, params, body):
        if method == 'POST' and path.split('/')[2] in self.refusals:
            raise self.refusals[path.split('/')[2]]
        status, headers, item = super()._apply(method, path, params, body)
        if method == 'POST':
            stored = self.events[body['id']]
            stored['htmlLink'] = 'https://www.google.com/calendar/event?eid=' + body['id']
            if params.get('conferenceDataVersion') == 1 and 'conferenceData' in stored:
                conclude(stored, self.code)
            if self.guests:
                stored['attendees'] = [{'responseStatus': 'needsAction', 'displayName': 'Filled by Google', **guest}
                                       for guest in reversed(stored['attendees'])]
            item = dict(stored)
        return status, headers, item


def conclude(item, code):
    created = {**item['conferenceData']['createRequest'], 'status': {'statusCode': code}}
    item['conferenceData'] = {'createRequest': created}
    if code == 'success':
        item['conferenceData']['entryPoints'] = [{'entryPointType': 'phone', 'uri': 'tel:+1'}, {'entryPointType': 'video', 'uri': LINK}]


def refusal():
    return ops.ProviderError('forbidden', '403 no right to write here', 403)


def meet_context(code='success', guests=False):
    ctx, calendar, _ = google_context()
    server = Google(code, guests)
    server.attach(ctx.providers.adapter)
    return ctx, calendar, server


def add_calendar(ctx, external_id, account=OWNER, **fields):
    calendar = f'{account}:{external_id}'
    ctx.store.upsert_calendar({'id': calendar, 'account_id': account, 'provider': 'google', 'external_id': external_id, 'href': '',
                               'name': calendar, 'writable': True, 'publish_mode': 'full', **fields})
    return calendar


def make_default(ctx, calendar):
    for other in ctx.store.list_calendars():
        ctx.store.update_calendar(other['id'], {'is_default': int(other['id'] == calendar)})


def meeting(calendar, **changes):
    return {'title': 'Sync', 'start': START, 'calendars': calendar, 'google_meet': True, **changes}


def preview(ctx, args):
    return json.loads(tools.cal_create(ctx, **args))


def confirm(ctx, args, request_id):
    return json.loads(tools.cal_create(ctx, **args, request_id=request_id, confirm=True))


def book(ctx, args):
    shown = preview(ctx, args)
    assert shown['status'] == 'needs_confirm', shown
    return confirm(ctx, args, shown['request_id'])


def read(ctx, event_id):
    return json.loads(tools.cal_events(ctx, id=event_id))['event']


def edit(ctx, event_id, **changes):
    return json.loads(tools.cal_update(ctx, id=event_id, confirm=True, **changes))


def outcome(answer):
    return {key: answer[key] for key in ('status', 'request_id', 'event_id', 'event_url', 'google_meet', 'assignments')}


def posts(server):
    return [call for call in server.calls if call[0] == 'POST']


def sent(server, since=0):
    """Every write from call ``since`` on, as Google would act on it: (method, who is mailed, guests named, title, start)."""
    return [(method, params['sendUpdates'], [guest['email'].split('@')[0] for guest in body['attendees']] if 'attendees' in body else None,
             body.get('summary'), body.get('start', {}).get('dateTime', '')[:16])
            for method, _, params, body in server.calls[since:] if method in ('POST', 'PATCH', 'PUT')]


def guests(*names):
    return [f'{name}@example.test' for name in names]


def two_accounts(ctx):
    """A second signed-in Google account, with its own server."""
    first, other = ctx.providers.adapter, Google()
    second = other.attach(GoogleAdapter('second@example.test', 'token', 'refresh', now_utc() + timedelta(days=1), 'client', '', None))
    ctx.providers.adapter_for = lambda account: second if account == SECOND else first
    ctx.store.upsert_account({'id': SECOND, 'provider': 'google', 'alias': 's', 'login': 'second@example.test', 'status': 'ok'})
    return other


def rows(ctx, table):
    with ctx.store._conn() as connection:
        return connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


# ── the confirmed operation is the previewed one ────────────────────

def test_preview_then_confirm_returns_page_and_link_from_one_flagged_insert():
    ctx, calendar, server = meet_context()
    shown = preview(ctx, meeting(calendar))
    assert shown['status'] == 'needs_confirm' and shown['google_meet'] == {'calendar_id': calendar}
    assert shown['destinations'] == [{'calendar_id': calendar, 'calendar_name': 'Google', 'account_id': OWNER, 'external_id': 'primary', 'mode': 'full'}]
    assert not server.calls and rows(ctx, 'events') == 0
    result = confirm(ctx, meeting(calendar), shown['request_id'])
    assert result['status'] == 'created' and result['request_id'] == shown['request_id']
    assert result['google_meet'] == {'status': 'ready', 'url': LINK}
    (_, _, params, body), = posts(server)
    assert result['event_url'].endswith(body['id'])
    assert params['conferenceDataVersion'] == 1
    assert body['conferenceData'] == {'createRequest': {'requestId': body['id'], 'conferenceSolutionKey': {'type': 'hangoutsMeet'}}}


def test_only_the_key_of_a_preview_confirms_and_every_answer_carries_it_whole():
    ctx, calendar, server = meet_context()
    ctx.store.add_intent('calendar', 'local', '', '', {'request': {}}, intent_id='calendar_op_1')
    declared = plugin.SCHEMAS['cal_create']['properties']['request_id']['pattern']
    for key in ('', 'meet_key', 'calendar_op_1', 'meet_' + 'a' * 507):
        answer = confirm(ctx, meeting(calendar), key)
        assert answer['status'] == 'argument_required' and answer['destinations'][0]['calendar_id'] == calendar, key
        assert re.fullmatch(declared, answer['request_id']) and answer['request_id'] != key
    elsewhere = preview(ctx, meeting(add_calendar(ctx, 'second')))['request_id']
    answer = confirm(ctx, meeting(calendar), elsewhere)
    assert answer['status'] == 'needs_confirm' and answer['request_id'] != elsewhere
    assert confirm(ctx, meeting(calendar, google_meet=False), elsewhere)['status'] == 'error'
    assert not server.calls and rows(ctx, 'events') == 0


@pytest.mark.parametrize('change, during_confirm', [('default', False), ('copy_mode', False), ('copy_mode', True), ('address', False)])
def test_calendars_changed_after_the_preview_get_nothing_until_they_are_shown(change, during_confirm, monkeypatch):
    ctx, calendar, server = meet_context()
    second = add_calendar(ctx, 'second', publish_mode='busy')
    make_default(ctx, calendar)
    args = meeting('' if change == 'default' else [calendar, second])
    shown = preview(ctx, args)
    def happen():
        if change == 'default':
            make_default(ctx, second)
        elif change == 'copy_mode':   # the preview promised a copy that says only «Занят»
            ctx.store.update_calendar(second, {'publish_mode': 'full'})
        else:
            ctx.store.upsert_calendar({**ctx.store.get_calendar(calendar), 'external_id': 'other@group.calendar.google.com'})
    if during_confirm:   # after the tool resolved the calendars, before the write transaction
        create_event = ops.create_event
        def late(*args):
            happen()
            return create_event(*args)
        monkeypatch.setattr(ops, 'create_event', late)
    else:
        happen()
    stale = confirm(ctx, args, shown['request_id'])
    assert stale['status'] == 'needs_confirm'
    assert stale['destinations'] != shown['destinations'] and stale['request_id'] != shown['request_id']
    assert not server.calls and rows(ctx, 'events') == rows(ctx, 'intents') == 0
    made = confirm(ctx, args, stale['request_id'])
    assert made['status'] == 'created' and [a['calendar_id'] for a in made['assignments']] == [d['calendar_id'] for d in stale['destinations']]


@pytest.mark.parametrize('change', ['timezone', 'timezone_during_confirm', 'title', 'attendees', 'send_invites', 'description'])
def test_key_confirms_only_the_event_that_was_shown(change, monkeypatch):
    ctx, calendar, server = meet_context()
    args = meeting(calendar, start='2027-03-10T09:00', attendees=guests('guest'))
    shown = preview(ctx, args)
    assert shown['preview']['timezone'] == 'UTC' and shown['preview']['attendees'] == [{'email': 'guest@example.test'}]
    def move():
        ctx.tz = get_tz('Europe/Moscow')   # what cal_settings(timezone=…) leaves for the next call
    if change == 'timezone':
        move()
    elif change == 'timezone_during_confirm':
        resolve = ctx.resolve_calendars
        monkeypatch.setattr(ctx, 'resolve_calendars', lambda *a: (move(), resolve(*a))[1])
    else:
        args[change] = {'title': 'Other', 'attendees': guests('someone'), 'send_invites': True, 'description': 'Added later'}[change]
    answer = confirm(ctx, args, shown['request_id'])
    if change == 'timezone_during_confirm':   # the times were already resolved as shown
        assert answer['status'] == 'created' and sent(server)[0][4] == '2027-03-10T09:00'
        return
    assert answer['status'] == 'needs_confirm' and answer['request_id'] != shown['request_id']
    assert not server.calls and rows(ctx, 'events') == rows(ctx, 'intents') == 0
    made = confirm(ctx, args, answer['request_id'])
    assert made['status'] == 'created'
    if change == 'timezone':
        assert answer['preview']['start'].startswith('2027-03-10T09:00') and answer['preview']['timezone'] == 'Europe/Moscow'
    ctx.tz = get_tz('Asia/Tokyo')   # the stored operation answers a repeat before anything is resolved again
    assert confirm(ctx, args, answer['request_id'])['replayed'] and len(posts(server)) == 1


def test_key_taken_by_another_operation_is_refused_without_creating():
    ctx, calendar, server = meet_context()
    key = preview(ctx, meeting(calendar))['request_id']
    local = add_local_calendar(ctx.store, 'mine')
    taken = json.loads(management.cal_manage(ctx, action='update', calendar_id=local, changes={'name': 'Mine'}, confirm=True, request_id=key))
    assert taken['status'] == 'done'
    for wants_meet in (True, False):
        assert confirm(ctx, meeting(calendar, google_meet=wants_meet), key)['status'] == 'request_id_conflict'
    assert not server.calls and rows(ctx, 'events') == 0


@pytest.mark.parametrize('confirmed', [False, True])
def test_delimiter_only_calendar_selection_creates_nothing(confirmed):
    ctx, _, server = meet_context()
    result = json.loads(tools.cal_create(ctx, **meeting(' ; , '), confirm=confirmed, request_id='meet_key'))
    assert result['status'] == 'error'
    assert not server.calls and rows(ctx, 'events') == 0


def test_unsuitable_first_calendar_is_refused_without_falling_through():
    ctx, google, server = meet_context()
    missing = add_calendar(ctx, 'missing')
    ctx.store.update_calendar(missing, {'deleted_at': '2026-01-01T00:00:00+00:00'})
    for first in (add_local_calendar(ctx.store, 'mine'), add_external_calendar(ctx.store), add_calendar(ctx, 'read', writable=False), missing):
        for confirmed in (False, True):
            result = json.loads(tools.cal_create(ctx, **meeting([first, google]), confirm=confirmed))
            assert result['status'] == 'error', result
    assert not server.calls and rows(ctx, 'events') == rows(ctx, 'intents') == 0


def test_calendar_that_turns_read_only_before_staging_is_refused_under_the_write_lock(monkeypatch):
    ctx, calendar, server = meet_context()
    create_event = ops.create_event
    def changed(store, *args):
        store.upsert_calendar({**store.get_calendar(calendar), 'writable': False})
        return create_event(store, *args)
    monkeypatch.setattr(ops, 'create_event', changed)
    assert book(ctx, meeting(calendar))['status'] == 'error'
    assert not server.calls and rows(ctx, 'events') == 0


def test_ordinary_create_and_later_edits_carry_no_conference_fields():
    ctx, calendar, server = meet_context()
    meet_only = {'google_meet', 'request_id', 'destinations'}
    plain = json.loads(tools.cal_create(ctx, title='Plain', start=START, calendars=calendar))
    assert plain['status'] == 'needs_confirm' and not meet_only & set(plain)
    plain = json.loads(tools.cal_create(ctx, title='Plain', start=START, calendars=calendar, confirm=True))
    assert plain['status'] == 'created'
    assert not meet_only & set(plain)
    assert plain['event_url'].endswith(plain['event']['external_id']) and [call[0] for call in server.calls] == ['POST']   # from that answer
    made = book(ctx, meeting(calendar))
    assert edit(ctx, made['event_id'], title='Renamed')['status'] == 'updated'
    for method, _, params, body in [posts(server)[0], next(c for c in server.calls if c[0] == 'PATCH')]:
        assert 'conferenceDataVersion' not in params and 'conferenceData' not in body, method
    assert confirm(ctx, meeting(calendar), made['request_id'])['google_meet'] == {'status': 'ready', 'url': LINK}


# ── a repeat finds the same operation ───────────────────────────────

def test_replay_precedes_dates_and_calendars_and_changed_arguments_name_the_event():
    ctx, calendar, server = meet_context()
    made = book(ctx, meeting('Google'))
    make_default(ctx, add_calendar(ctx, 'second'))
    ctx.store.update_calendar(calendar, {'name': 'Renamed since'})   # the caller's calendar words no longer resolve
    count = len(server.calls)
    again = confirm(ctx, meeting('Google'), made['request_id'])
    assert again['replayed'] and outcome(again) == outcome(made)
    for name, value in (('title', 'Other'), ('start', 'not a date'), ('google_meet', False)):
        other = confirm(ctx, meeting('Google', **{name: value}), made['request_id'])
        assert other['status'] == 'request_id_conflict' and other['changed_arguments'] == [name]
        assert outcome(other['existing']) == outcome(made)
    assert len(server.calls) == count and rows(ctx, 'events') == 1


def test_concurrent_repeats_stage_one_event(monkeypatch):
    ctx, calendar, server = meet_context()
    key = preview(ctx, meeting(calendar))['request_id']
    barrier, answers = threading.Barrier(2), []
    create_event = ops.create_event
    def together(*args):   # both callers have passed the early lookup and found nothing
        barrier.wait(60)
        return create_event(*args)
    monkeypatch.setattr(ops, 'create_event', together)
    threads = [threading.Thread(target=lambda: answers.append(confirm(ctx, meeting(calendar), key))) for _ in range(2)]
    for thread in threads: thread.start()
    for thread in threads: thread.join(120)
    assert len(answers) == 2 and len({a['event_id'] for a in answers}) == 1
    assert sum(bool(a.get('replayed')) for a in answers) == 1
    assert len(posts(server)) == 1 and rows(ctx, 'events') == 1


def test_first_and_repeated_answers_report_every_calendar_alike():
    ctx, calendar, server = meet_context()
    refused, waiting, readonly = add_calendar(ctx, 'refused'), add_calendar(ctx, 'waiting'), add_calendar(ctx, 'readonly', writable=False)
    server.refusals = {'refused': refusal(), 'waiting': ops.ProviderError('network', 'fake google unreachable', unsent=True)}
    args = meeting([calendar, refused, readonly, waiting])
    made = book(ctx, args)
    assert [(a['calendar_id'], a['status']) for a in made['assignments']] == [
        (calendar, 'done'), (refused, 'failed'), (readonly, 'failed'), (waiting, 'pending')]
    assert made['status'] == 'pending' and made['google_meet'] == {'status': 'ready', 'url': LINK}
    assert outcome(confirm(ctx, args, made['request_id'])) == outcome(made)
    server.refusals.pop('waiting')
    run_open_intents(ctx)
    later = confirm(ctx, args, made['request_id'])
    assert later['status'] == 'created_partially' and [a['status'] for a in later['assignments']] == ['done', 'failed', 'failed', 'done']
    assert json.loads(tools.cal_delete(ctx, id=later['assignments'][3]['event_id'], confirm=True))['status'] == 'deleted'
    last = confirm(ctx, args, made['request_id'])   # the event itself stays, and so does its link
    assert last['status'] == 'created_partially' and last['assignments'][3]['status'] == 'deleted' and last['google_meet']['url'] == LINK


def test_copies_never_ask_for_or_carry_the_conference():
    ctx, calendar, server = meet_context()
    result = book(ctx, meeting([calendar, add_calendar(ctx, 'second')]))
    assert [a['status'] for a in result['assignments']] == ['done', 'done']
    source, copy = posts(server)
    assert 'conferenceData' in source[3]
    assert 'conferenceData' not in copy[3] and 'conferenceDataVersion' not in copy[2] and LINK not in json.dumps(copy[3])
    flagged = [i for e in ctx.store.group_masters(result['event']['link_group_id'])
               for i in ctx.store.intents_for_event(e['id']) if json.loads(i['payload_json']).get('google_meet')]
    assert [i['id'] for i in flagged] == [result['request_id']]


def test_one_calendar_behind_two_accounts_is_one_place_and_each_primary_its_own():
    ctx, calendar, server = meet_context()
    other = two_accounts(ctx)
    team = 'team@group.calendar.google.com'
    ours, theirs, own = add_calendar(ctx, team), add_calendar(ctx, team, SECOND), add_calendar(ctx, 'primary', SECOND)
    owner_as_guest = add_calendar(ctx, 'Owner@example.test', SECOND)   # the first account's primary, shared with the second
    made = book(ctx, meeting([calendar, ours, theirs, own, owner_as_guest]))
    assert [(a['calendar_id'], a.get('same_calendar')) for a in made['assignments']] == [(calendar, [owner_as_guest]), (ours, [theirs]), (own, None)]
    assert {a['status'] for a in made['assignments']} == {'done'}
    assert {name: len(events) for name, events in server.calendars.items()} == {'primary': 1, team: 1}
    assert {name: len(events) for name, events in other.calendars.items()} == {'primary': 1}


# ── the conference is the requested one and still there ─────────────

OWN = {'id': 'o1', 'status': 'confirmed', 'hangoutLink': LINK, 'conferenceData': {
    'createRequest': {'requestId': 'o1', 'conferenceSolutionKey': {'type': 'hangoutsMeet'}, 'status': {'statusCode': 'success'}},
    'conferenceSolution': {'key': {'type': 'hangoutsMeet'}}, 'entryPoints': [{'entryPointType': 'video', 'uri': LINK}]}}


def conference(**changes):
    return {**OWN, 'conferenceData': {**OWN['conferenceData'], **changes}}


def request(**changes):
    return {**OWN['conferenceData']['createRequest'], **changes}


def video(uri):
    return [{'entryPointType': 'video', 'uri': uri}]


@pytest.mark.parametrize('item, status', [
    (OWN, 'ready'),
    (conference(conferenceSolution=None), 'ready'),                                 # what Google may leave out
    (conference(createRequest=None), 'ready'),
    ({**OWN, 'conferenceData': None}, 'ready'),
    ({**OWN, 'id': 'o1_20270317T090000Z', 'recurringEventId': 'o1'}, 'ready'),      # one date of the created series
    (conference(createRequest=request(requestId='someone-else')), 'unknown'),       # replaced since
    (conference(createRequest=request(conferenceSolutionKey={'type': 'eventHangout'})), 'unknown'),
    (conference(conferenceSolution={'key': {'type': 'addOn'}}, entryPoints=video('https://zoom.example/j/1')), 'unknown'),
    (conference(entryPoints=video('https://zoom.example/j/1')), 'unknown'),
    (conference(entryPoints=video('https://meet.google.com.example.test/abc-defg-hij')), 'unknown'),
    ({**OWN, 'conferenceData': None, 'hangoutLink': 'https://hangouts.google.com/hangouts/_/x'}, 'unknown'),
    ({**OWN, 'conferenceData': None, 'hangoutLink': None}, 'unknown'),
    (conference(createRequest=request(status={'statusCode': 'pending'}), entryPoints=None), 'pending'),
    (conference(createRequest=request(status={'statusCode': 'failure'}), entryPoints=None), 'failed'),
    ({**OWN, 'status': 'cancelled'}, 'cancelled'),
])
def test_only_the_requested_google_meet_of_a_live_event_is_ready(item, status):
    result = google_meet_outcome(item)
    assert result['status'] == status and ('url' in result) == (status == 'ready')


def test_recovery_by_id_does_not_adopt_another_conference():
    ctx, calendar, server = meet_context()
    for title, change in (('type', {'conferenceSolution': {'key': {'type': 'addOn'}}}), ('request', {'createRequest': {'requestId': 'other'}})):
        args = meeting(calendar, title=title)
        server.lose_response.add('POST')
        made = book(ctx, args)
        next(item for item in server.live() if item['summary'] == title)['conferenceData'].update(change)
        run_open_intents(ctx)   # 409, then the event with this ID: ours, but not its conference
        found = confirm(ctx, args, made['request_id'])
        assert found['status'] == 'created' and found['event_url'] and found['google_meet']['status'] == 'unknown'
        assert LINK not in json.dumps(found)


def test_pending_conference_becomes_ready_through_ordinary_sync_without_polling():
    ctx, calendar, server = meet_context('pending')
    made = book(ctx, meeting(calendar))
    assert made['status'] == 'created' and made['google_meet']['status'] == 'pending'
    assert [call[0] for call in server.calls] == ['POST']
    item = server.live()[0]
    conclude(item, 'success'); item['etag'] = server._etag()
    sync(ctx, calendar)
    assert confirm(ctx, meeting(calendar), made['request_id'])['google_meet'] == {'status': 'ready', 'url': LINK}


def test_failed_conference_unsent_event_refused_event_and_silent_answer_are_distinct():
    ctx, calendar, server = meet_context('failure')
    failed = book(ctx, meeting(calendar))
    assert failed['status'] == 'created' and failed['google_meet']['status'] == 'failed'

    server.live()[0].pop('conferenceData'); server.live()[0]['etag'] = server._etag()
    sync(ctx, calendar)
    assert confirm(ctx, meeting(calendar), failed['request_id'])['google_meet']['status'] == 'unknown'

    server.down = True
    unsent = book(ctx, meeting(calendar))
    assert unsent['status'] == 'pending' and unsent['google_meet']['status'] == 'pending'
    server.down = False

    server.refusals['primary'] = ops.ProviderError('http', '400 invalid conference type', 400)
    refused = book(ctx, meeting(calendar))
    assert refused['status'] == 'failed' and refused['google_meet']['status'] == 'failed'


@pytest.mark.parametrize('how, status', [('deleted', 'deleted'), ('deleting', 'pending_delete'), ('cancelled_in_google', 'deleted')])
def test_an_event_that_is_gone_or_going_keeps_no_link_and_is_not_made_again(how, status):
    ctx, calendar, server = meet_context()
    made = book(ctx, meeting(calendar))
    if how == 'cancelled_in_google':
        server.live()[0].update(status='cancelled', etag=server._etag())
        sync(ctx, calendar)
    else:
        server.down = how == 'deleting'
        tools.cal_delete(ctx, id=made['event_id'], confirm=True)
    count = len(server.calls)
    again = confirm(ctx, meeting(calendar), made['request_id'])
    assert again['status'] == again['assignments'][0]['status'] == status
    assert again['google_meet']['status'] == 'cancelled' and again['event_url'] == '' and LINK not in json.dumps(again)
    assert len(server.calls) == count and len(posts(server)) == 1


@pytest.mark.parametrize('lost_first', [True, False])
def test_cancelled_event_is_neither_revived_nor_created_again(lost_first):
    ctx, calendar, server = meet_context()
    if lost_first:
        server.lose_response.add('POST')
        made = book(ctx, meeting(calendar))
        server.live()[0]['status'] = 'cancelled'
        run_open_intents(ctx)
        made = confirm(ctx, meeting(calendar), made['request_id'])
    else:
        apply = server._apply
        def tombstone(method, path, params, body):   # the very first insert meets an already cancelled ID
            if method == 'POST' and body['id'] not in server.events:
                server.events[body['id']] = {**body, 'status': 'cancelled', 'etag': server._etag()}
            return apply(method, path, params, body)
        server._apply = tombstone
        made = book(ctx, meeting(calendar))
        assert outcome(confirm(ctx, meeting(calendar), made['request_id'])) == outcome(made)
    assert made['status'] == 'conflict' and made['google_meet']['status'] == 'cancelled' and made['event_url'] == ''
    assert not server.live() and len(server.events) == 1 and not any(call[0] == 'PUT' for call in server.calls)


# ── an interrupted or refused creation ──────────────────────────────

def test_lost_reply_recovers_the_same_event_after_restart_with_google_enriched_guests():
    ctx, calendar, server = meet_context(guests=True)
    args = meeting(calendar, attendees=['One@example.test', {'email': 'two@example.test', 'role': 'optional'}], send_invites=True)
    server.lose_response.add('POST')
    lost = book(ctx, args)
    assert lost['status'] == 'pending' and lost['google_meet']['status'] == 'unknown'
    ctx.store = Store(ctx.store.state_dir)
    assert outcome(confirm(ctx, args, lost['request_id'])) == outcome(lost) and len(posts(server)) == 1
    run_open_intents(ctx)
    (_, _, _, body), = posts(server)   # its own ID was read; nothing was sent again
    assert body['id'] == body['conferenceData']['createRequest']['requestId'] and [call[0] for call in server.calls] == ['POST', 'GET']
    found = confirm(ctx, args, lost['request_id'])
    assert found['status'] == 'created' and found['event_id'] == lost['event_id']
    assert found['google_meet'] == {'status': 'ready', 'url': LINK}
    assert len(server.events) == 1 and not any(call[0] in ('PUT', 'PATCH') for call in server.calls)


def test_lost_reply_still_respects_every_supplied_guest_value():
    ctx, calendar, server = meet_context()
    for number, foreign in enumerate([
            lambda guests: guests[0].update(displayName='Someone else'), lambda guests: guests[0].pop('optional'),
            lambda guests: guests.append({'email': 'extra@example.test'}), lambda guests: guests.clear()]):
        server.lose_response.add('POST')
        made = book(ctx, meeting(calendar, title=str(number), attendees=[{'email': 'guest@example.test', 'name': 'Guest', 'role': 'optional'}]))
        foreign(next(item for item in server.live() if item['summary'] == str(number))['attendees'])
        run_open_intents(ctx)
        assert ctx.store.get_intent(made['request_id'])['state'] == 'conflict', number


def test_lost_reply_tolerates_google_listing_the_owner_among_the_guests_and_nobody_else():
    own, stranger = {'email': 'owner@example.test', 'organizer': True, 'self': True, 'responseStatus': 'accepted'}, {'email': 'x@example.test', 'organizer': True}
    mine, foreign = {'email': 'Owner@example.test', 'self': True}, {'email': 'x@example.test'}
    for number, (echoed, organizer, state) in enumerate([
            ([own], mine, 'done'), ([own, stranger], mine, 'conflict'), ([stranger], foreign, 'conflict'), ([own], foreign, 'conflict'), ([own], None, 'conflict')]):
        ctx, calendar, server = meet_context()
        server.lose_response.add('POST')
        made = book(ctx, meeting(calendar, attendees=guests('guest')))
        (item,) = server.live()
        item['attendees'] = item['attendees'] + echoed
        item.update({'organizer': organizer} if organizer else {})
        run_open_intents(ctx)
        assert ctx.store.get_intent(made['request_id'])['state'] == state, number


@pytest.mark.parametrize('later, choice', [('network', ''), ('forbidden', 'local'), ('forbidden', 'provider')])
def test_process_stopped_after_sending_is_never_reported_as_unsent(later, choice, monkeypatch):
    ctx, calendar, server = meet_context()
    args = meeting(calendar)
    key = preview(ctx, args)['request_id']
    def stopped(*_args, **_kwargs):
        raise SystemExit   # Google has the event, this store has no receipt
    with monkeypatch.context() as patch:
        patch.setattr(Store, 'acknowledge_write', stopped)
        with pytest.raises(SystemExit):
            confirm(ctx, args, key)
    assert confirm(ctx, args, key)['google_meet']['status'] == 'unknown'
    with ctx.store._conn() as connection:
        connection.execute("UPDATE intents SET lease_until='2020-01-01T00:00:00+00:00' WHERE id=?", (key,))
    adapter, request = ctx.providers.adapter, ctx.providers.adapter._request
    def refused(*_args, **_kwargs):
        raise refusal()
    server.down, adapter._request = later == 'network', refused if later == 'forbidden' else request
    run_open_intents(ctx)
    unclear = confirm(ctx, args, key)
    assert unclear['status'] == {'network': 'pending', 'forbidden': 'uncertain'}[later] and unclear['google_meet']['status'] == 'unknown'
    server.down, adapter._request = False, request
    if choice:   # a refusal does not settle it; the comparison by its own ID does
        edit(ctx, unclear['event_id'], resolution=choice, resolution_token=read(ctx, unclear['event_id'])['conflict']['resolution_token'])
    run_open_intents(ctx)
    found = confirm(ctx, args, key)
    assert found['status'] == 'created' and found['google_meet'] == {'status': 'ready', 'url': LINK}
    assert len(server.events) == 1 and not any(call[0] in ('PUT', 'PATCH') for call in server.calls)


@pytest.mark.parametrize('invited', [True, False])
def test_event_deleted_before_it_left_is_never_sent(invited):
    ctx, calendar, server = meet_context()
    args = meeting(calendar, attendees=guests('guest'), send_invites=invited)
    server.down = True
    made = book(ctx, args)
    edit(ctx, made['event_id'], title='Draft', send_updates=True)
    server.down, before = False, len(server.calls)
    tools.cal_delete(ctx, id=made['event_id'], confirm=True, send_updates=True)
    run_open_intents(ctx, rounds=3)
    assert {call[0] for call in server.calls[before:]} == {'GET'} and not server.events and not ctx.store.open_intents()
    assert confirm(ctx, args, made['request_id'])['status'] == 'deleted'


@pytest.mark.parametrize('landed', [True, False])
def test_event_deleted_while_its_creation_is_unanswered_is_looked_up_first(landed):
    ctx, calendar, server = meet_context()
    args = meeting(calendar, attendees=guests('guest'), send_invites=True)
    server.lose_response.add('POST')
    made = book(ctx, args)
    if not landed:
        server.events.clear()
    before = len(server.calls)
    tools.cal_delete(ctx, id=made['event_id'], confirm=True)
    run_open_intents(ctx, rounds=3)
    assert [call[0] for call in server.calls[before:] if call[0] != 'GET'] == (['DELETE'] if landed else [])
    if not landed:   # a 404 does not say whether it never arrived or the calendar is hidden: the owner closes it
        assert confirm(ctx, args, made['request_id'])['google_meet']['status'] == 'unknown'
        edit(ctx, made['event_id'], resolution='provider', resolution_token=read(ctx, made['event_id'])['conflict']['resolution_token'])
    assert not server.live() and confirm(ctx, args, made['request_id'])['status'] == 'deleted' and not ctx.store.open_intents()
    assert len(posts(server)) == 1


def test_draft_held_or_withdrawn_with_its_sign_in_says_so_and_keeps_asking_for_its_meet():
    ctx, calendar, server = meet_context()
    server.down = True
    held = book(ctx, meeting(calendar, title='Held'))
    ctx.store.hold_intents_for_account(OWNER)
    held = confirm(ctx, meeting(calendar, title='Held'), held['request_id'])
    assert held['status'] == 'conflict' and held['google_meet']['status'] == 'pending'
    draft = book(ctx, meeting(calendar, title='Draft'))
    ctx.store.cancel_intents_for_account(OWNER)
    gone = confirm(ctx, meeting(calendar, title='Draft'), draft['request_id'])
    assert gone['status'] == gone['google_meet']['status'] == 'failed'
    server.down = False
    edit(ctx, draft['event_id'], title='Sent after all')
    (_, _, _, body), = [call for call in posts(server) if call[3]['summary'] == 'Sent after all']
    assert body['conferenceData']['createRequest']['requestId'] == body['id']
    assert confirm(ctx, meeting(calendar, title='Draft'), draft['request_id'])['google_meet'] == {'status': 'ready', 'url': LINK}


# ── what leaves is what its owner wants at that moment ──────────────

@pytest.mark.parametrize('moment', ['adapter', 'token'])
def test_guest_removed_while_the_creation_is_being_prepared_is_not_in_the_request(moment):
    ctx, calendar, server = meet_context()
    adapter, waiting = ctx.providers.adapter, [True]
    def meanwhile():   # another caller's edit, committed after this creation was leased and read
        if waiting:
            leased = [i for i in ctx.store.open_intents() if i['kind'] == 'create' and i['lease_owner']]
            if leased:
                waiting.clear()
                assert edit(ctx, leased[0]['event_id'], attendees=guests('stays'), title='Renamed')['status'] == 'pending'
        return adapter
    if moment == 'adapter':
        ctx.providers.adapter_for = lambda _account: meanwhile()
    else:
        adapter._prepare_write = lambda: bool(meanwhile())
    made = book(ctx, meeting(calendar, attendees=guests('stays', 'removed'), send_invites=True))
    assert not waiting and made['google_meet']['status'] == 'ready'
    run_open_intents(ctx, rounds=2)
    assert sent(server) == [('POST', 'all', ['stays'], 'Renamed', '2027-03-10T09:00')] and 'removed@example.test' not in json.dumps(server.calls)
    assert not ctx.store.open_intents() and ctx.store.get_event(made['event_id'])['sync_state'] == 'synced'


def test_guest_removed_during_the_exchange_after_a_401_is_not_in_the_repeated_request(monkeypatch):
    ctx, calendar, _ = meet_context()
    adapter = ctx.providers.adapter
    del adapter._request   # the real transport, with only the socket replaced
    wire, made = [], {}
    def urlopen(request, timeout):
        wire.append((request.get_method(), request.full_url, json.loads(request.data)))
        if len(wire) == 1:
            raise urllib.error.HTTPError(request.full_url, 401, 'expired', None, io.BytesIO(b'{}'))
        reply = io.BytesIO(json.dumps({**wire[-1][2], 'etag': f'"v{len(wire)}"', 'status': 'confirmed'}).encode())
        reply.status, reply.headers = 200, {}
        return reply
    def refresh():
        event = ctx.store.open_intents()[0]['event_id']
        made['edit'] = edit(ctx, event, attendees=guests('stays'))
        adapter.access_token = 'second'
    monkeypatch.setattr(providers_google.urllib.request, 'urlopen', urlopen)
    monkeypatch.setattr(adapter, '_refresh', refresh)
    book(ctx, meeting(calendar, attendees=guests('stays', 'removed'), send_invites=True))
    assert made['edit']['status'] == 'pending'
    refused, repeated = wire[:2]
    assert [guest['email'] for guest in refused[2]['attendees']] == guests('stays', 'removed')   # Google applied nothing of it
    assert [guest['email'] for guest in repeated[2]['attendees']] == guests('stays') and refused[2]['id'] == repeated[2]['id']


def draft(ctx, server, args, *edits):
    """A Meet event whose creation could not leave and the edits made meanwhile; then everything sent once Google is back."""
    server.down = True
    made = book(ctx, args)
    for changes in edits:
        edit(ctx, made['event_id'], **changes)
    server.down, before = False, len(server.calls)
    run_open_intents(ctx, rounds=len(edits) + 2)
    return made, [call[:3] for call in sent(server, before)]


@pytest.mark.parametrize('invited, edits, writes', [
    # the owner's latest draft goes out once, with one notice when any command asked for it
    (True, [dict(title='Private'), dict(title='Final')], [('POST', 'all', ['a'])]),
    (False, [dict(title='Quiet'), dict(start='2027-03-10T12:00Z', send_updates=True), dict(title='Final')], [('POST', 'all', ['a'])]),
    (False, [dict(title='Final')], [('POST', 'none', ['a'])]),
    # a guest is mailed only when the last notice that was asked for includes them and nobody took them out since
    (True, [dict(attendees=guests('b'))], [('POST', 'none', ['b'])]),
    (True, [dict(attendees=guests('a', 'b'))], [('POST', 'all', ['a']), ('PATCH', 'none', ['a', 'b'])]),
    (True, [dict(attendees=[]), dict(attendees=guests('a'), title='Other')], [('POST', 'none', ['a'])]),
    (False, [dict(attendees=guests('a', 'b'), send_updates=True), dict(attendees=guests('b'))], [('POST', 'all', ['b'])]),
    (False, [dict(attendees=guests('a', 'b'), send_updates=True), dict(attendees=guests('b', 'c')), dict(title='Final')],
     [('POST', 'all', ['b']), ('PATCH', 'none', ['b', 'c'])]),
    (True, [dict(attendees=[], send_updates=True)], [('POST', 'none', [])])])
def test_event_that_never_left_is_created_once_from_the_latest_draft(invited, edits, writes):
    ctx, calendar, server = meet_context()
    args = meeting(calendar, title='Old', description='Removed remark', attendees=guests('a'), send_invites=invited)
    made, seen = draft(ctx, server, args, dict(description=''), *edits)
    assert seen == writes
    known, (item,) = json.dumps(server.calls), server.live()
    row = ctx.store.get_event(made['event_id'])
    assert 'Removed remark' not in json.dumps([call for call in server.calls if call[0] != 'GET'][-len(writes):]) and 'conferenceData' in known
    assert item['summary'] == row['title'] and [g['email'] for g in item['attendees']] == [g['email'] for g in json.loads(row['attendees_json'])]
    assert not ctx.store.open_intents() and row['sync_state'] == 'synced'
    assert {i['state'] for i in ctx.store.intents_for_event(made['event_id'])} == {'done'}
    assert confirm(ctx, args, made['request_id'])['google_meet'] == {'status': 'ready', 'url': LINK}   # Google's one answer settled them all
    assert edit(ctx, made['event_id'], location='Room')['status'] == 'updated' and server.live()[0]['location'] == 'Room'


@pytest.mark.parametrize('lost', [False, True])
@pytest.mark.parametrize('start, invited, offline, refused, last, writes', [
    # an edit refused together with the creation keeps its text here, but the notice it asked for is over
    ('a', False, [], [dict(title='Told', send_updates=True)], dict(location='Room'), [('POST', 'none', ['a'])]),
    ('a', False, [dict(attendees=guests('a', 'b'), send_updates=True)], [], dict(location='Room'), [('POST', 'none', ['a', 'b'])]),
    ('a', False, [], [dict(title='Told', send_updates=True)], dict(location='Room', send_updates=True), [('POST', 'all', ['a'])]),
    # the creation's own notice stays, for its own guests less whoever was taken out since
    ('a', True, [], [dict(title='Quiet')], dict(location='Room'), [('POST', 'all', ['a'])]),
    ('a gone', True, [dict(attendees=guests('a'))], [dict(title='Quiet')], dict(location='Room'), [('POST', 'all', ['a'])]),
    ('a', True, [dict(attendees=guests('a', 'b'))], [dict(title='Quiet')], dict(location='Room'), [('POST', 'all', ['a']), ('PATCH', 'none', ['a', 'b'])])])
def test_edits_refused_with_a_creation_lend_it_no_notice(start, invited, offline, refused, last, writes, lost):
    ctx, calendar, server = meet_context()
    server.refusals, server.down = {'primary': refusal()}, bool(offline)
    event_id = book(ctx, meeting(calendar, attendees=guests(*start.split()), send_invites=invited))['event_id']
    for changes in offline:
        edit(ctx, event_id, **changes)
    server.down = False
    run_open_intents(ctx)
    for changes in refused:
        assert edit(ctx, event_id, **changes)['status'] == 'failed'
    assert not server.events and {i['state'] for i in ctx.store.intents_for_event(event_id)} == {'failed'}
    server.refusals, before = {}, len(server.calls)
    if lost:   # what was sent last is what the stored event is compared with
        server.lose_response.add('POST')
    edit(ctx, event_id, **last)
    run_open_intents(ctx, rounds=3)
    assert [call[:3] for call in sent(server, before)] == writes and not ctx.store.open_intents()
    item, row = server.live()[0], ctx.store.get_event(event_id)
    assert (item['summary'], item['location']) == (row['title'], 'Room') and row['sync_state'] == 'synced'
    server.calls.clear()
    assert edit(ctx, event_id, title='After', send_updates=True)['status'] == 'updated' and len(sent(server)) == 1   # nothing is held


@pytest.mark.parametrize('start, invited, edits, refused, writes', [
    ('a gone', True, [dict(attendees=guests('a'))], [1], [('POST', 'all', ['a'])]),
    ('gone', True, [dict(attendees=[])], [1], [('POST', 'none', [])]),
    ('a gone', False, [dict(attendees=guests('a'))], [1], [('POST', 'none', ['a'])]),
    # neither an edit queued before the removal nor one made after it brings the guest back
    ('gone', True, [dict(title='New'), dict(attendees=[])], [2], [('POST', 'none', [])]),
    ('a gone', True, [dict(attendees=guests('a', 'gone', 'b')), dict(attendees=guests('a', 'b'))], [2], [('POST', 'all', ['a']), ('PATCH', 'none', ['a', 'b'])]),
    ('a gone', False, [dict(attendees=guests('a')), dict(attendees=guests('a', 'gone')), dict(title='New', send_updates=True)], [1, 2], [('POST', 'all', ['a'])]),
    # the owner's own later list does
    ('a gone', False, [dict(attendees=guests('a')), dict(attendees=guests('a', 'gone'), send_updates=True)], [1], [('POST', 'all', ['a', 'gone'])])])
def test_guest_dropped_by_an_edit_that_failed_is_not_named_by_the_creation(start, invited, edits, refused, writes):
    ctx, calendar, server = meet_context()
    server.down = True
    made = book(ctx, meeting(calendar, attendees=guests(*start.split()), send_invites=invited))
    for changes in edits:
        edit(ctx, made['event_id'], **changes)
    for number in refused:
        ctx.store.settle_intent(ctx.store.intents_for_event(made['event_id'])[number]['id'], 'failed', {'error': 'refused', 'unsent': True})
    for unsent in (True, False):   # the claim is repeated when the first request could not leave
        server.down, before = unsent, len(server.calls)
        run_open_intents(ctx, rounds=2)
    assert [call[:3] for call in sent(server, before)] == writes and not ctx.store.open_intents()
    server.calls.clear()
    assert edit(ctx, made['event_id'], location='Room', send_updates=True)['status'] == 'updated' and len(sent(server)) == 1   # nothing is held


def test_absence_read_by_an_overtaken_attempt_does_not_settle_the_newer_one():
    ctx, calendar, server = meet_context()
    server.down = True
    key = book(ctx, meeting(calendar))['request_id']
    server.down, before, lost = False, len(server.calls), {'kind': 'network', 'delivery': 'unknown', 'delivery_error': 'lost'}
    def overtaken(method, *_args, **_kwargs):
        assert method == 'GET'
        with ctx.store._conn() as connection:
            connection.execute("UPDATE intents SET lease_until='2020-01-01T00:00:00+00:00' WHERE id=?", (key,))
        assert ctx.store.lease_intent(key, 'newer')
        ctx.store.settle_intent(key, 'pending', lost)
        raise ops.ProviderError('not_found', '404', 404)
    ctx.providers.adapter._request = overtaken
    ops.execute_intent(ctx.store, ctx.providers, ctx.store.get_intent(key), 'older')
    assert json.loads(ctx.store.get_intent(key)['result_json']) == lost and len(server.calls) == before
    assert confirm(ctx, meeting(calendar), key)['google_meet']['status'] == 'unknown'


@pytest.mark.parametrize('landed', [True, False])
def test_not_found_does_not_settle_an_unanswered_creation(landed):
    """Google says 404 about an event that is not there and about a calendar it no longer shows."""
    ctx, calendar, server = meet_context()
    args = meeting(calendar, attendees=guests('guest'))
    server.lose_response.add('POST')
    made = book(ctx, args)
    if not landed:
        server.events.clear()
    def shut(method, *_args, **_kwargs):
        raise ops.ProviderError('not_found', '404', 404) if method == 'GET' else refusal()
    ctx.providers.adapter._request = shut
    run_open_intents(ctx)
    for _ in range(3):   # choosing local while the calendar is still shut asks again and learns nothing new
        unclear = confirm(ctx, args, made['request_id'])
        assert unclear['status'] == 'uncertain' and unclear['google_meet']['status'] == 'unknown'
        assert read(ctx, made['event_id'])['conflict']['delivery_outcome_unknown']
        choose_local(ctx, made['event_id'])
        assert confirm(ctx, args, made['request_id'])['google_meet']['status'] == 'unknown'
        run_open_intents(ctx)
    ctx.providers.adapter._request, before = server.request, len(server.calls)
    edit(ctx, made['event_id'], resolution='local', resolution_token=read(ctx, made['event_id'])['conflict']['resolution_token'])
    run_open_intents(ctx, rounds=2)
    assert [call[0] for call in sent(server, before)] == ([] if landed else ['POST']) and len(server.events) == 1
    assert confirm(ctx, args, made['request_id'])['google_meet'] == {'status': 'ready', 'url': LINK} and not ctx.store.open_intents()


def test_retry_of_a_refused_request_folds_what_was_edited_since():
    ctx, calendar, server = meet_context()
    server.down = True
    made = book(ctx, meeting(calendar, attendees=guests('a'), send_invites=True))
    edit(ctx, made['event_id'], attendees=guests('a', 'b'))
    server.down, server.refusals = False, {'primary': ops.ProviderError('server', 'try later', 429, unsent=True)}
    run_open_intents(ctx)
    edit(ctx, made['event_id'], attendees=guests('a', 'b', 'c'), title='Later')
    server.refusals, before = {}, len(server.calls)
    run_open_intents(ctx, rounds=4)
    assert [call[:4] for call in sent(server, before)] == [('POST', 'all', ['a'], 'Later'), ('PATCH', 'none', ['a', 'b', 'c'], 'Later')]
    assert not ctx.store.open_intents()


@pytest.mark.parametrize('landed', [True, False])
def test_unanswered_creation_is_looked_up_before_anything_is_sent_again(landed):
    ctx, calendar, server = meet_context(guests=True)
    args = meeting(calendar, attendees=guests('guest'), send_invites=True)
    server.lose_response.add('POST')
    made = book(ctx, args)
    if not landed:
        server.events.clear()
    server.down = True
    edit(ctx, made['event_id'], title='Announced', send_updates=True)
    edit(ctx, made['event_id'], title='Corrected')
    server.down, before = False, len(server.calls)
    run_open_intents(ctx, rounds=4)
    assert server.calls[before][0] == 'GET'
    if landed:   # Google has it: the edits are ordinary ones
        assert [call[:4] for call in sent(server, before)] == [('PATCH', 'all', None, 'Announced'), ('PATCH', 'none', None, 'Corrected')]
    else:
        assert [call[:4] for call in sent(server, before)] == [('POST', 'all', ['guest'], 'Corrected')]
    assert server.live()[0]['summary'] == 'Corrected' and len(server.events) == 1 and not ctx.store.open_intents()
    assert confirm(ctx, args, made['request_id'])['google_meet']['status'] == 'ready'


def test_creation_found_changed_is_a_conflict_that_sends_nothing_until_it_is_resolved():
    ctx, calendar, server = meet_context()
    args = meeting(calendar, attendees=guests('guest'))
    server.lose_response.add('POST')
    made = book(ctx, args)
    server.live()[0].update(summary='Changed in Google', etag=server._etag())
    server.down = True
    edit(ctx, made['event_id'], title='Mine', send_updates=True)
    server.down, before = False, len(server.calls)
    run_open_intents(ctx, rounds=2)
    assert not sent(server, before) and confirm(ctx, args, made['request_id'])['status'] == 'conflict'
    edit(ctx, made['event_id'], resolution='provider', resolution_token=read(ctx, made['event_id'])['conflict']['resolution_token'])
    run_open_intents(ctx, rounds=2)
    assert not sent(server, before) and not ctx.store.open_intents() and ctx.store.get_event(made['event_id'])['title'] == 'Changed in Google'


def hide(ctx, server):
    """The calendar is no longer shown to us: Google answers 404 about everything in it."""
    def request(method, *_args, compose=None, **_kwargs):
        if compose is not None:
            compose()
        server.calls.append((method, 'hidden', {}, None))
        raise ops.ProviderError('not_found', '404', 404)
    ctx.providers.adapter._request = request


@pytest.mark.parametrize('way', ['the event changed first', 'the deletion itself met 404', 'the creation was unanswered'])
def test_deletion_that_google_answers_with_404_is_not_called_a_cancellation(way):
    ctx, calendar, server = meet_context()
    args = meeting(calendar)
    if way == 'the creation was unanswered':
        server.lose_response.add('POST')
    made = book(ctx, args)
    if way == 'the event changed first':
        server.live()[0].update(summary='Changed in Google', etag=server._etag())
        tools.cal_delete(ctx, id=made['event_id'], confirm=True)
        hide(ctx, server)
    else:
        hide(ctx, server)
        tools.cal_delete(ctx, id=made['event_id'], confirm=True)
        run_open_intents(ctx, rounds=3)
    shown, again = read(ctx, made['event_id']), confirm(ctx, args, made['request_id'])
    assert shown['google_meet']['status'] == again['google_meet']['status'] == 'unknown'
    assert again['status'] in ('conflict', 'uncertain') and '404' in shown['conflict']['message'] and 'provider_gone' not in shown['conflict']
    ctx.providers.adapter._request = server.request   # the calendar is back, and so is the choice
    assert len(server.live()) == 1
    choose_local(ctx, made['event_id'])
    run_open_intents(ctx, rounds=3)
    assert not server.live() and len(posts(server)) == 1 and not ctx.store.open_intents()
    assert confirm(ctx, args, made['request_id'])['status'] == 'deleted'


def test_event_let_go_while_google_did_not_show_it_is_not_called_cancelled():
    ctx, calendar, server = meet_context()
    args = meeting(calendar)
    made = book(ctx, args)
    hide(ctx, server)
    tools.cal_delete(ctx, id=made['event_id'], confirm=True)
    edit(ctx, made['event_id'], resolution='provider', resolution_token=read(ctx, made['event_id'])['conflict']['resolution_token'])
    again = confirm(ctx, args, made['request_id'])
    assert again['google_meet']['status'] == 'unknown' and 'Google' in again['message'] and not ctx.store.open_intents()
    ctx.providers.adapter._request = server.request
    sync(ctx, calendar)   # the calendar is back with the event still in it
    assert len(server.live()) == len(posts(server)) == 1
    back = json.loads(tools.cal_events(ctx, start='2027-03-10T00:00Z', end='2027-03-11T00:00Z'))['events']
    assert len(back) == 1 and confirm(ctx, args, made['request_id'])['event_id'] == made['event_id'] and len(posts(server)) == 1


@pytest.mark.parametrize('answer', ['410', 'cancelled'])
def test_deletion_that_google_confirms_itself_is_a_cancellation(answer):
    ctx, calendar, server = meet_context()
    server.lose_response.add('POST')
    made = book(ctx, meeting(calendar))
    server.live()[0]['status'] = 'cancelled'
    if answer == '410':
        def gone(*_args, **_kwargs):
            raise ops.ProviderError('gone', '410', 410)
        ctx.providers.adapter._request = gone
    tools.cal_delete(ctx, id=made['event_id'], confirm=True)
    run_open_intents(ctx, rounds=3)
    again = confirm(ctx, meeting(calendar), made['request_id'])
    # the unanswered creation meets the cancelled copy first and shows it for comparison
    assert (again['status'], again['google_meet']['status']) == ('deleted' if answer == '410' else 'conflict', 'cancelled')


def test_ordinary_event_keeps_reading_404_as_absence():
    ctx, calendar, server = meet_context()
    event_id = made_event(ctx, calendar, False)
    hide(ctx, server)
    tools.cal_delete(ctx, id=event_id, confirm=True)
    assert not ctx.store.open_intents() and (ctx.store.get_event(event_id) or {'deleted_at': 1})['deleted_at']


@pytest.mark.parametrize('worker', [True, False])
def test_notice_folded_into_a_refused_quiet_creation_is_never_mailed_later(worker):
    ctx, calendar, server = meet_context()
    server.refusals['primary'], server.down = refusal(), worker
    made = book(ctx, meeting(calendar, attendees=guests('guest')))
    if worker:
        edit(ctx, made['event_id'], title='Announced', send_updates=True)   # waits, and is not due when the creation is refused
        server.down = False
        ops.execute_intent(ctx.store, ctx.providers, ctx.store.open_intents()[0], 'companion')
        assert not ctx.store.open_intents()
    else:   # the owner's command itself carries the creation to its refusal
        refused = edit(ctx, made['event_id'], title='Announced', send_updates=True)
        assert refused['status'] == 'failed' and '403' in refused['assignments'][0]['message'] and not ctx.store.open_intents()
    server.refusals.clear()
    before = len(server.calls)
    edit(ctx, made['event_id'], title='Quiet')
    run_open_intents(ctx, rounds=3)
    assert [call[:2] for call in sent(server, before)] == [('POST', 'none')] and server.live()[0]['summary'] == 'Quiet'
    assert not ctx.store.open_intents() and confirm(ctx, meeting(calendar, attendees=guests('guest')), made['request_id'])['google_meet']['status'] == 'ready'


@pytest.mark.parametrize('landed', [True, False])
def test_owner_version_chosen_for_an_uncertain_creation_mails_its_queued_notice_once(landed):
    ctx, calendar, server = meet_context()
    args = meeting(calendar, attendees=guests('guest'))
    server.lose_response.add('POST')
    made = book(ctx, args)
    if not landed:
        server.events.clear()
    server.down = True
    edit(ctx, made['event_id'], title='Announced', send_updates=True)
    edit(ctx, made['event_id'], title='Corrected')
    adapter, request, server.down = ctx.providers.adapter, ctx.providers.adapter._request, False
    def refused(*_args, **_kwargs):
        raise refusal()
    adapter._request = refused
    run_open_intents(ctx)
    adapter._request, before = request, len(server.calls)
    assert confirm(ctx, args, made['request_id'])['google_meet']['status'] == 'unknown'
    edit(ctx, made['event_id'], resolution='local', resolution_token=read(ctx, made['event_id'])['conflict']['resolution_token'])   # new IDs, same commands
    run_open_intents(ctx, rounds=4)
    assert [call[:2] for call in sent(server, before)].count(('PATCH' if landed else 'POST', 'all')) == 1
    assert len([call for call in sent(server, before) if call[1] == 'all']) == 1 and len(server.events) == 1
    assert server.live()[0]['summary'] == 'Corrected' and not ctx.store.open_intents()
    assert confirm(ctx, args, made['request_id'])['google_meet']['status'] == 'ready'


# ── an unsent series ────────────────────────────────────────────────

DATE = '2027-03-17T09:00:00+00:00'


def test_unsent_series_with_an_edited_date_goes_out_from_its_latest_draft():
    ctx, calendar, server = meet_context()
    server.down = True
    made = book(ctx, meeting(calendar, description='Removed remark', attendees=guests('stays', 'leaves'), send_invites=True, rrule='FREQ=WEEKLY;COUNT=3'))
    date = edit(ctx, made['event_id'] + '@' + DATE, location='Elsewhere')['event']['id']
    edit(ctx, made['event_id'], scope='all', attendees=guests('stays'), title='Renamed', description='')
    server.down, before, instance = False, len(server.calls), ctx.providers.adapter._instance_id
    ctx.providers.adapter._instance_id = lambda *_args, **_kwargs: 'one-date'   # the shared fake holds no instances
    server.calendars['primary']['one-date'] = {'id': 'one-date', 'summary': 'Renamed', 'etag': '"date"', 'status': 'confirmed',
                                               'start': {'dateTime': DATE}, 'end': {'dateTime': '2027-03-17T10:00:00+00:00'}}
    run_open_intents(ctx, rounds=4)
    ctx.providers.adapter._instance_id = instance
    creation, single = [call for call in server.calls[before:] if call[0] in ('POST', 'PATCH')]
    assert sent(server, before)[0][:4] == ('POST', 'all', ['stays'], 'Renamed')
    assert single[3] == {'location': 'Elsewhere'} and ctx.store.get_event(ops._series_id(date)[0])   # the date keeps only its own change
    assert 'Removed remark' not in json.dumps(server.calls[before:]) and 'leaves@example.test' not in json.dumps(server.calls[before:])


@pytest.mark.parametrize('date_first', [True, False])
def test_unsent_series_rescheduled_after_one_date_was_edited_is_not_sent_and_says_what_to_do(date_first):
    ctx, calendar, server = meet_context()
    args = meeting(calendar, rrule='FREQ=WEEKLY;COUNT=3')
    server.down = True
    made = book(ctx, args)
    steps = [lambda: edit(ctx, made['event_id'] + '@' + (DATE if date_first else DATE.replace('09:', '12:')), location='Elsewhere'),
             lambda: edit(ctx, made['event_id'], scope='all', start='2027-03-10T12:00Z')]
    for step in steps if date_first else reversed(steps):
        assert step()['status'] == 'pending'
    server.down, before = False, len(server.calls)
    run_open_intents(ctx, rounds=1)
    answer = confirm(ctx, args, made['request_id'])
    if not date_first:   # the date was edited in the schedule that is sent
        assert sent(server, before)[0][4] == '2027-03-10T12:00' and answer['google_meet']['status'] == 'ready'
        return
    assert not server.events and answer['status'] == 'conflict' and answer['google_meet']['status'] == 'failed'
    assert answer['google_meet']['message'] and answer['event_url'] == ''   # and the step it names works
    edit(ctx, made['event_id'], resolution='provider', resolution_token=read(ctx, made['event_id'])['conflict']['resolution_token'])
    assert not server.events and not ctx.store.open_intents() and confirm(ctx, args, made['request_id'])['status'] == 'deleted'


# ── once Google has it, a Meet event is an ordinary one ─────────────

@pytest.mark.parametrize('edits', [
    [dict(title='Public', send_updates=True), dict(attendees=guests('stays'), send_updates=True), dict(title='Private')],
    [dict(start='2027-03-10T12:00Z', send_updates=True), dict(attendees=guests('stays'))],
    [dict(title='Quiet'), dict(start='2027-03-10T12:00Z', description='Agenda', send_updates=True)]])
def test_queued_edits_of_a_confirmed_meet_go_out_exactly_like_those_of_any_google_event(edits):
    seen = []
    for meet in (True, False):
        ctx, calendar, server = meet_context()
        args = dict(attendees=guests('stays', 'leaves'), reminders=[10])
        event_id = (book(ctx, meeting(calendar, **args))['event_id'] if meet else
                    json.loads(tools.cal_create(ctx, title='Sync', start=START, calendars=calendar, confirm=True, **args))['event']['id'])
        server.down = True
        for changes in edits:
            edit(ctx, event_id, **changes)
        server.down, before = False, len(server.calls)
        run_open_intents(ctx, rounds=5)
        assert not ctx.store.open_intents()
        seen.append([(method, params, body) for method, _, params, body in server.calls[before:]])
    assert seen[0] == seen[1] and len(seen[0]) == len(edits)


def made_event(ctx, calendar, meet, **args):
    if meet:
        return book(ctx, meeting(calendar, **args))['event_id']
    return json.loads(tools.cal_create(ctx, title='Sync', start=START, calendars=calendar, confirm=True, **args))['event']['id']


def refuse_patches(ctx, server):
    def request(method, *args, **kwargs):
        if method == 'PATCH':
            raise refusal()
        return server.request(method, *args, **kwargs)
    ctx.providers.adapter._request = request


@pytest.mark.parametrize('meet', [True, False])
@pytest.mark.parametrize('queued, choice', [(True, 'local'), (True, 'provider'), (False, 'local')])
def test_after_a_refused_guest_removal_no_later_edit_reaches_that_guest(meet, queued, choice):
    ctx, calendar, server = meet_context()
    event_id = made_event(ctx, calendar, meet, attendees=guests('stays', 'leaves'))
    later = [dict(title='Quiet'), dict(title='Told', send_updates=True)]
    server.down = queued
    if not queued:
        refuse_patches(ctx, server)
    removal = edit(ctx, event_id, attendees=guests('stays'))
    ctx.providers.adapter._request = server.request
    answers, before = [edit(ctx, event_id, **changes) for changes in later], len(server.calls)
    server.down = False
    if queued:
        refuse_patches(ctx, server)
        run_open_intents(ctx)
        ctx.providers.adapter._request = server.request
        run_open_intents(ctx, rounds=3)
        assert [i['state'] for i in ctx.store.intents_for_event(event_id)] == ['done', 'conflict', 'conflict', 'conflict']
    else:
        assert removal['status'] == 'conflict' and event_id in removal['message'] and {a['status'] for a in answers} == {'conflict'}
    assert not sent(server, before) and server.live()[0]['summary'] == 'Sync'
    shown = read(ctx, event_id)['conflict']
    assert [g['email'] for g in shown['provider']['attendees']] == guests('stays', 'leaves')
    edit(ctx, event_id, resolution=choice, resolution_token=shown['resolution_token'])
    run_open_intents(ctx, rounds=4)
    here = [g['email'] for g in json.loads(ctx.store.get_event(event_id)['attendees_json'])]
    assert here == [g['email'] for g in server.live()[0]['attendees']] == guests('stays', *(['leaves'] if choice == 'provider' else []))
    retried = [('PATCH', 'none', ['stays'], 'Sync'), *([('PATCH', 'none', None, 'Quiet'), ('PATCH', 'all', None, 'Told')] if queued else [])]
    assert [call[:4] for call in sent(server, before)] == (retried if choice == 'local' else [])
    assert not ctx.store.open_intents() and edit(ctx, event_id, title='After', send_updates=True)['status'] == 'updated'


def weekly(removed_from):
    """An ordinary series with an instance Google knows, and how to address (first, second): the removal and the other."""
    ctx, calendar, server = meet_context()
    series = made_event(ctx, calendar, False, attendees=guests('stays', 'leaves'), rrule='FREQ=WEEKLY;COUNT=3')
    ctx.providers.adapter._instance_id = lambda *_args, **_kwargs: 'one-date'
    server.calendars['primary']['one-date'] = {**server.live()[0], 'id': 'one-date', 'start': {'dateTime': DATE}, 'end': {'dateTime': '2027-03-17T10:00:00+00:00'}}
    targets = [(series, {'scope': 'all'}), (series + '@' + DATE, {})]
    return ctx, server, targets if removed_from == 'series' else targets[::-1]


def choose_local(ctx, event_id):
    answer = edit(ctx, event_id, resolution='local', resolution_token=read(ctx, event_id)['conflict']['resolution_token'])
    assert answer['status'] == 'pending', answer


@pytest.mark.parametrize('removed_from', ['series', 'date'])
@pytest.mark.parametrize('order', ['removal first', 'removal last', 'removal last, one at a time'])
def test_refused_guest_removal_holds_a_queued_edit_across_a_series_and_its_date(removed_from, order):
    ctx, server, ((first, scope), (second, other)) = weekly(removed_from)
    server.down = True
    edit(ctx, first, attendees=guests('stays'), **scope)
    edit(ctx, second, title='Told', send_updates=True, **other)
    server.down, before = False, len(server.calls)
    refuse_patches(ctx, server)
    removal, notice = ctx.store.open_intents()
    ops.execute_intent(ctx.store, ctx.providers, removal, 'test')
    ctx.providers.adapter._request = server.request
    run_open_intents(ctx, rounds=2)
    assert not sent(server, before) and {i['state'] for i in ctx.store.open_intents()} == {'conflict'}
    if order == 'removal first':
        choose_local(ctx, removal['event_id'])
        choose_local(ctx, notice['event_id'])
    else:
        choose_local(ctx, notice['event_id'])
        if 'one at a time' in order:   # the worker meets the notice while the removal is still refused: it returns to its comparison
            run_open_intents(ctx)
            assert not sent(server, before) and {i['state'] for i in ctx.store.open_intents()} == {'conflict'}
        choose_local(ctx, removal['event_id'])
        if 'one at a time' in order:
            choose_local(ctx, notice['event_id'])
    run_open_intents(ctx, rounds=3)
    assert [call[:3] for call in sent(server, before)] == [('PATCH', 'none', ['stays']), ('PATCH', 'all', None)] and not ctx.store.open_intents()


@pytest.mark.parametrize('removed_from, later', [('series', 'edit'), ('date', 'edit'), ('date', 'delete')])
def test_guest_removal_that_waits_for_its_retry_is_not_overtaken_across_a_series_and_its_date(removed_from, later):
    ctx, server, ((first, scope), (second, other)) = weekly(removed_from)
    def busy(method, *args, **kwargs):
        if method == 'PATCH':
            raise ops.ProviderError('server', '429', 429, unsent=True)
        return server.request(method, *args, **kwargs)
    ctx.providers.adapter._request = busy
    assert edit(ctx, first, attendees=guests('stays'), **scope)['status'] == 'pending'   # its next attempt is not due yet
    ctx.providers.adapter._request, before = server.request, len(server.calls)
    if later == 'delete':   # the series goes with its dates and withdraws what waited for them
        tools.cal_delete(ctx, id=second, confirm=True, scope='all')
        run_open_intents(ctx, rounds=2)
        assert [call[0] for call in server.calls[before:] if call[0] != 'GET'] == ['DELETE'] and not ctx.store.open_intents()
        return
    assert edit(ctx, second, title='Told', send_updates=True, **other)['status'] == 'pending' and not sent(server, before)
    run_open_intents(ctx, rounds=2)
    assert [call[:3] for call in sent(server, before)] == [('PATCH', 'none', ['stays']), ('PATCH', 'all', None)] and not ctx.store.open_intents()
    series = next(item for item in server.live() if item['id'] != 'one-date')
    assert [g['email'] for g in series['attendees']] == guests('stays', *([] if removed_from == 'series' else ['leaves']))   # one date is one date


@pytest.mark.parametrize('compared', [False, True])
def test_guest_left_in_the_series_is_still_taken_out_of_the_date_before_its_notice(compared):
    """The date's own list was given when the series here had already lost that guest, so the edit itself drops nobody here."""
    ctx, server, ((series, scope), (date, _)) = weekly('series')
    server.down = True
    edit(ctx, series, attendees=guests('stays'), **scope)
    edit(ctx, date, attendees=guests('stays'))
    edit(ctx, date, title='Told', send_updates=True)
    server.down, before = False, len(server.calls)
    refuse_patches(ctx, server)
    removal, own, _notice = ctx.store.open_intents()
    ops.execute_intent(ctx.store, ctx.providers, removal, 'test')
    if compared:   # the edits of the date have met the refusal too
        run_open_intents(ctx)
    ctx.providers.adapter._request = server.request
    edit(ctx, series, resolution='provider', resolution_token=read(ctx, series)['conflict']['resolution_token'])
    run_open_intents(ctx, rounds=3)
    assert not sent(server, before) and {i['state'] for i in ctx.store.open_intents()} == {'conflict'}
    if compared:   # refused once more: the date still holds its notice, and a new one
        choose_local(ctx, own['event_id'])
        refuse_patches(ctx, server)
        run_open_intents(ctx)
        ctx.providers.adapter._request = server.request
        assert edit(ctx, date, title='Told', send_updates=True)['status'] == 'conflict' and not sent(server, before)
    choose_local(ctx, own['event_id'])
    run_open_intents(ctx, rounds=3)
    assert [call[:3] for call in sent(server, before)] == [('PATCH', 'none', ['stays']), ('PATCH', 'all', None)] and not ctx.store.open_intents()
    listed = {item['id']: [g['email'] for g in item['attendees']] for item in server.live()}
    assert listed.pop('one-date') == guests('stays') and list(listed.values()) == [guests('stays', 'leaves')]


@pytest.mark.parametrize('meet, landed', [(True, True), (False, True), (False, False), (True, False)])
def test_guest_named_by_an_unconfirmed_series_is_taken_out_of_the_date_before_its_notice(meet, landed):
    """The series was not confirmed when the guest was taken out of it and of its date; what Google made may name them."""
    ctx, calendar, server = meet_context()
    server.down = not landed
    server.lose_response.update({'POST'} if landed else ())
    series = made_event(ctx, calendar, meet, attendees=guests('stays', 'leaves'), rrule='FREQ=WEEKLY;COUNT=3')
    server.down = True
    edit(ctx, series, attendees=guests('stays'), scope='all')
    edit(ctx, series + '@' + DATE, attendees=guests('stays'))
    edit(ctx, series + '@' + DATE, title='Told', send_updates=True)
    server.down = False
    birth, removal, own, notice = ctx.store.open_intents()
    assert birth['kind'] == 'create' and [i['event_id'] for i in (removal, own)] == [series, notice['event_id']]
    refuse_patches(ctx, server)
    ops.execute_intent(ctx.store, ctx.providers, birth, 'test')
    (made,) = server.live()
    ctx.providers.adapter._instance_id = lambda *_args, **_kwargs: 'one-date'
    server.calendars['primary']['one-date'] = {**made, 'id': 'one-date', 'start': {'dateTime': DATE}, 'end': {'dateTime': '2027-03-17T10:00:00+00:00'}}
    named = [g['email'] for g in made['attendees']]
    if meet and not landed:   # created from the latest draft: nobody was left to take out
        assert named == guests('stays') and ctx.store.get_intent(removal['id'])['state'] == 'done'
    else:
        assert named == guests('stays', 'leaves')
        ops.execute_intent(ctx.store, ctx.providers, removal, 'test')
        ctx.providers.adapter._request = server.request
        edit(ctx, series, resolution='provider', resolution_token=read(ctx, series)['conflict']['resolution_token'])
    ctx.providers.adapter._request, before = server.request, len(server.calls)
    run_open_intents(ctx, rounds=3)
    if named != guests('stays'):   # the date changed in Google with its series: its edits are compared together, and nobody is told yet
        assert not sent(server, before) and {i['state'] for i in ctx.store.open_intents()} == {'conflict'}
        choose_local(ctx, own['event_id'])
        run_open_intents(ctx, rounds=3)
    assert [call[:4] for call in sent(server, before)] == [('PATCH', 'none', ['stays'], None), ('PATCH', 'all', None, 'Told')]
    assert not ctx.store.open_intents() and [g['email'] for g in server.events['one-date']['attendees']] == guests('stays')


def test_event_with_a_refused_guest_removal_is_deleted_after_its_comparison():
    ctx, calendar, server = meet_context()
    event_id = made_event(ctx, calendar, False, attendees=guests('stays', 'leaves'))
    refuse_patches(ctx, server)
    edit(ctx, event_id, attendees=guests('stays'))
    ctx.providers.adapter._request, before = server.request, len(server.calls)
    tools.cal_delete(ctx, id=event_id, confirm=True)
    run_open_intents(ctx)
    assert not any(call[0] == 'DELETE' for call in server.calls[before:]) and server.live()
    shown = read(ctx, event_id)['conflict']
    answer = edit(ctx, event_id, resolution='provider', resolution_token=shown['resolution_token'])
    assert answer.get('error') is None and not ctx.store.open_intents(), answer
    tools.cal_delete(ctx, id=event_id, confirm=True)
    run_open_intents(ctx)
    assert not server.live() and not ctx.store.open_intents()


@pytest.mark.parametrize('chosen', ['both refused, earlier first', 'both refused, later first', 'the later one still waits'])
def test_two_guest_removals_of_one_series_never_wait_for_each_other(chosen):
    ctx, server, ((date, _), (series, scope)) = weekly('date')
    server.down = True
    edit(ctx, date, attendees=guests('stays'), title='Date')
    edit(ctx, series, attendees=guests('stays'), send_updates=True, **scope)
    server.down, before = False, len(server.calls)
    refuse_patches(ctx, server)
    earlier, later = ctx.store.open_intents()
    ops.execute_intent(ctx.store, ctx.providers, earlier, 'test')
    if chosen.startswith('both'):
        run_open_intents(ctx)
    ctx.providers.adapter._request = server.request
    for event_id in {'both refused, earlier first': (earlier['event_id'], later['event_id']), 'both refused, later first': (later['event_id'], earlier['event_id'])
                     }.get(chosen, (earlier['event_id'],)):
        choose_local(ctx, event_id)
    run_open_intents(ctx, rounds=3)
    assert [call[:3] for call in sent(server, before)] == [('PATCH', 'none', ['stays']), ('PATCH', 'all', ['stays'])] and not ctx.store.open_intents()


# ── the answer is what is known now ─────────────────────────────────

@pytest.mark.parametrize('gone', [True, False])
def test_event_in_conflict_offers_no_earlier_link(gone):
    ctx, calendar, server = meet_context()
    made = book(ctx, meeting(calendar))
    server.live()[0].update(etag=server._etag(), **({'status': 'cancelled'} if gone else {'summary': 'Changed in Google'}))
    assert edit(ctx, made['event_id'], title='Mine')['status'] == 'conflict'
    count = len(server.calls)
    again = confirm(ctx, meeting(calendar), made['request_id'])
    assert again['status'] == 'conflict' and again['google_meet']['status'] == 'unknown' and LINK not in json.dumps(again)
    assert len(server.calls) == count   # a repeat asks Google nothing
    shown = read(ctx, made['event_id'])
    assert shown['google_meet']['status'] == ('cancelled' if gone else 'unknown') and LINK not in json.dumps(shown['google_meet'])
    assert ('event_url' in shown) == (not gone)
    edit(ctx, made['event_id'], resolution='provider', resolution_token=shown['conflict']['resolution_token'])
    after = confirm(ctx, meeting(calendar), made['request_id'])
    assert after['google_meet']['status'] == ('cancelled' if gone else 'ready') and len(posts(server)) == 1


def test_cancelled_event_that_google_names_only_by_id_can_be_accepted_as_cancelled():
    ctx, calendar, server = meet_context()
    server.lose_response.add('POST')
    made = book(ctx, meeting(calendar))
    (event_id, item), = server.events.items()
    server.events[event_id] = {'id': event_id, 'status': 'cancelled', 'etag': item['etag']}
    run_open_intents(ctx)
    conflict = read(ctx, made['event_id'])['conflict']
    refused = edit(ctx, made['event_id'], resolution='local', resolution_token=conflict['resolution_token'])
    assert refused['status'] not in ('updated', 'pending', 'created')
    edit(ctx, made['event_id'], resolution='provider', resolution_token=read(ctx, made['event_id'])['conflict']['resolution_token'])
    assert confirm(ctx, meeting(calendar), made['request_id'])['status'] == 'deleted'
    assert not ctx.store.open_intents() and not server.live() and not any(call[0] in ('PUT', 'PATCH') for call in server.calls)


def test_deleted_calendar_takes_its_links_with_it_and_a_disconnected_one_does_not():
    ctx, _, server = meet_context()
    team, other = add_calendar(ctx, 'team@group.calendar.google.com'), add_calendar(ctx, 'other@group.calendar.google.com')
    made, kept = book(ctx, meeting(team)), book(ctx, meeting(other))
    ctx.providers.adapter.delete_calendar = lambda calendar: {'deleted': True}
    ctx.store.update_calendar(other, {'deleted_at': '2026-12-25T00:00:00+00:00'})   # retired here, untouched at Google
    assert json.loads(management.cal_manage(ctx, action='delete', calendar_id=team, confirm=True))['status'] == 'done'
    count = len(server.calls)
    again = confirm(ctx, meeting(team), made['request_id'])
    assert again['status'] == again['assignments'][0]['status'] == 'deleted' and again['google_meet']['status'] == 'cancelled'
    assert again['event_url'] == '' and LINK not in json.dumps(again) and len(server.calls) == count
    shown = read(ctx, made['event_id'])
    assert shown['calendar_deleted'] and 'event_url' not in shown and shown['google_meet']['status'] == 'cancelled'
    assert 'calendar_deleted' not in read(ctx, kept['event_id'])
    assert confirm(ctx, meeting(other), kept['request_id'])['google_meet'] == {'status': 'ready', 'url': LINK}


def test_rejected_meeting_names_the_copies_that_remain():
    ctx, calendar, server = meet_context()
    second = add_calendar(ctx, 'second', publish_mode='busy')
    server.refusals = {'primary': refusal()}
    made = book(ctx, meeting([calendar, second]))
    left = made['assignments'][1]
    assert made['assignments'][0]['status'] == 'failed' and left['status'] == 'done' and left['event_id'] in made['message']


# ── one Google calendar behind two accounts ─────────────────────────

@pytest.mark.parametrize('meet', [True, False])
@pytest.mark.parametrize('earlier_copy', [False, True])
def test_second_route_to_a_calendar_is_neither_a_copy_nor_a_way_to_delete_the_event(meet, earlier_copy, monkeypatch):
    ctx, _, server = meet_context()
    two_accounts(ctx)
    ctx.providers.adapter_for = lambda _account: ctx.providers.adapter   # both accounts reach the same Google
    team = 'team@group.calendar.google.com'
    ours, theirs = add_calendar(ctx, team), add_calendar(ctx, team, SECOND)
    event_id = book(ctx, meeting(ours))['event_id'] if meet else json.loads(
        tools.cal_create(ctx, title='Sync', start=START, calendars=ours, confirm=True))['event']['id']
    if earlier_copy:   # as an earlier version left it: a linked row for each route, one event at Google
        with monkeypatch.context() as patch:
            patch.setattr(ops, 'google_place', lambda _store, _calendar: '')
            edit(ctx, event_id, calendars=[ours, theirs])
        assert len(ctx.store.group_masters(ctx.store.get_event(event_id)['link_group_id'])) == 2
    before = len(server.calls)
    edit(ctx, event_id, calendars=[ours, theirs])
    edit(ctx, event_id, calendars=[ours])
    run_open_intents(ctx, rounds=2)
    assert not [call for call in server.calls[before:] if call[0] != 'GET'] and len(server.live()) == 1
    assert not ctx.store.open_intents() and read(ctx, event_id)['event_url']
    assert json.loads(tools.cal_delete(ctx, id=event_id, confirm=True))['status'] == 'deleted' and not server.live()


def shared_event(ctx, monkeypatch):
    """One event at Google with a linked row for each of the two accounts that reach it, as an earlier version left it."""
    two_accounts(ctx)
    ctx.providers.adapter_for = lambda _account: ctx.providers.adapter
    team = 'team@group.calendar.google.com'
    ours, theirs = add_calendar(ctx, team), add_calendar(ctx, team, SECOND)
    event_id = json.loads(tools.cal_create(ctx, title='Sync', start=START, calendars=ours, confirm=True))['event']['id']
    with monkeypatch.context() as patch:
        patch.setattr(ops, 'google_place', lambda _store, _calendar: '')
        edit(ctx, event_id, calendars=[ours, theirs])
    return event_id, ours, theirs


def test_explicit_deletion_reaches_google_although_another_row_names_the_same_event(monkeypatch):
    ctx, _, server = meet_context()
    event_id, _, theirs = shared_event(ctx, monkeypatch)
    twin = next(row for row in ctx.store.group_masters(ctx.store.get_event(event_id)['link_group_id']) if row['calendar_id'] == theirs)
    ctx.store.update_event(twin['id'], {'link_state': ops.links.DIVERGED})
    assert json.loads(tools.cal_delete(ctx, id=event_id, confirm=True))['status'] == 'deleted'
    assert [call[0] for call in server.calls if call[0] == 'DELETE'] and not server.live()


def test_disconnected_account_is_no_route_to_the_shared_calendar(monkeypatch):
    ctx, calendar, _ = meet_context()
    event_id, ours, theirs = shared_event(ctx, monkeypatch)
    rows_ = ctx.store.group_masters(ctx.store.get_event(event_id)['link_group_id'])
    row, twin = (next(r for r in rows_ if r['calendar_id'] == where) for where in (ours, theirs))
    assert ops._same_google_event(ctx.store, row) and ops._one_route_each(ctx.store, [ours, theirs], [twin]) == ([theirs], '')
    ctx.store.update_calendar(theirs, {'deleted_at': '2027-01-01T00:00:00Z'})
    assert not ops._same_google_event(ctx.store, row) and ops._one_route_each(ctx.store, [ours], [twin]) == ([ours], '')


@pytest.mark.parametrize('meet', [True, False])
def test_assignment_to_the_other_route_alone_is_refused_and_changes_nothing(meet):
    ctx, _, server = meet_context()
    two_accounts(ctx)
    ctx.providers.adapter_for = lambda _account: ctx.providers.adapter
    team = 'team@group.calendar.google.com'
    full, busy, extra = add_calendar(ctx, team), add_calendar(ctx, team, SECOND, publish_mode='busy'), add_calendar(ctx, 'extra')
    event_id = book(ctx, meeting(full))['event_id'] if meet else json.loads(
        tools.cal_create(ctx, title='Sync', start=START, calendars=full, confirm=True))['event']['id']
    before = len(server.calls)
    for wanted in ([busy], [extra, busy]):
        answer = edit(ctx, event_id, calendars=wanted)
        assert answer['status'] == 'failed' and full in answer['reassign']['failed'] and busy in answer['reassign']['failed']
    assert len(server.calls) == before and rows(ctx, 'events') == 1
    assert edit(ctx, event_id, calendars=[full, busy, extra])['status'] == 'updated' and rows(ctx, 'events') == 2


def test_refused_deletion_leaves_the_event_and_says_why():
    ctx, calendar, server = meet_context()
    made, request = book(ctx, meeting(calendar)), ctx.providers.adapter._request
    def refuse(method, *args, **kwargs):
        if method == 'DELETE':
            raise refusal()
        return request(method, *args, **kwargs)
    ctx.providers.adapter._request = refuse
    tools.cal_delete(ctx, id=made['event_id'], confirm=True)
    again = confirm(ctx, meeting(calendar), made['request_id'])
    assert again['status'] == 'created' and again['google_meet'] == {'status': 'ready', 'url': LINK} and len(server.live()) == 1
    assert again['assignments'][0]['message']


def test_deletion_that_met_a_changed_event_is_a_conflict_until_it_is_resolved():
    ctx, calendar, server = meet_context()
    made = book(ctx, meeting(calendar))
    server.live()[0].update(summary='Changed in Google', etag=server._etag())
    tools.cal_delete(ctx, id=made['event_id'], confirm=True)
    count = len(server.calls)
    again = confirm(ctx, meeting(calendar), made['request_id'])
    assert again['status'] == again['assignments'][0]['status'] == 'conflict' and again['google_meet']['status'] == 'unknown'
    assert LINK not in json.dumps(again) and len(server.calls) == count and len(server.live()) == 1
    shown = read(ctx, made['event_id'])
    assert shown['google_meet']['status'] == 'unknown' and LINK not in json.dumps(shown['google_meet'])
    edit(ctx, made['event_id'], resolution='provider', resolution_token=shown['conflict']['resolution_token'])
    kept = confirm(ctx, meeting(calendar), made['request_id'])
    assert kept['status'] == 'created' and kept['google_meet'] == {'status': 'ready', 'url': LINK}


def test_preview_shows_that_no_reminders_were_asked_for():
    ctx, calendar, _ = meet_context()
    assert preview(ctx, meeting(calendar, reminders=[]))['preview']['reminders'] == []
    assert 'reminders' not in preview(ctx, meeting(calendar))['preview']


def test_each_accounts_own_primary_stays_a_separate_copy():
    ctx, calendar, server = meet_context()
    other = two_accounts(ctx)
    own = add_calendar(ctx, 'primary', SECOND)
    made = book(ctx, meeting(calendar))
    edit(ctx, made['event_id'], calendars=[calendar, own])
    assert len(server.live()) == len(other.live()) == 1
    edit(ctx, made['event_id'], calendars=[calendar])
    assert len(server.live()) == 1 and not other.live()


# ── reading and changing the event later ────────────────────────────

def test_reading_one_google_event_shows_its_page_and_its_meet():
    ctx, calendar, server = meet_context('pending')
    made = book(ctx, meeting(calendar))
    assert read(ctx, made['event_id'])['event_url'] == made['event_url'] and read(ctx, made['event_id'])['google_meet']['status'] == 'pending'
    plain, mine = (json.loads(tools.cal_create(ctx, title='Plain', start=START, calendars=where, confirm=True))['event']
                   for where in (calendar, add_local_calendar(ctx.store, 'mine')))
    assert read(ctx, plain['id'])['event_url'] and 'google_meet' not in read(ctx, plain['id'])
    assert not {'event_url', 'google_meet'} & set(read(ctx, mine['id']))
    item = server.events[plain['external_id']]   # its owner adds a Meet in Google itself
    item.update(conferenceData={'createRequest': {'requestId': 'made-in-google', 'status': {'statusCode': 'success'}}, 'entryPoints': video(LINK)},
                etag=server._etag())
    sync(ctx, calendar)
    assert read(ctx, plain['id'])['google_meet'] == {'status': 'ready', 'url': LINK}


def test_splitting_a_series_says_that_the_meet_stays_with_the_earlier_dates():
    ctx, calendar, server = meet_context()
    made = book(ctx, meeting(calendar, rrule='FREQ=WEEKLY;COUNT=4'))
    plain = json.loads(tools.cal_create(ctx, title='Plain', start=START, calendars=calendar, rrule='FREQ=WEEKLY;COUNT=4', confirm=True))
    listed = json.loads(tools.cal_events(ctx, start='2027-03-17T00:00Z', end='2027-03-18T00:00Z'))['events']
    for series, warned in ((made['event_id'], True), (plain['event']['id'], False)):
        date = next(event['id'] for event in listed if event['id'].startswith(series + '@'))
        shown = json.loads(tools.cal_update(ctx, id=date, scope='following', title='Later'))
        assert ('warning' in shown) == warned
        own_id = edit(ctx, date, location='Elsewhere')['event']['id'] if warned else date   # an edited date also has an ID of its own
        assert ('warning' in json.loads(tools.cal_update(ctx, id=own_id, scope='following', title='Later'))) == warned
        assert 'warning' not in json.loads(tools.cal_update(ctx, id=date, scope='following', calendars=calendar))   # nothing is split
        done = edit(ctx, date, scope='following', title='Later', expected_series_id=shown['expected_series_id'])
        assert ('warning' in done) == warned
    later = json.loads(tools.cal_events(ctx, start='2027-03-17T00:00Z', end='2027-03-18T00:00Z'))['events']
    assert len(later) == 2 and all('google_meet' not in read(ctx, event['id']) for event in later)
    assert read(ctx, made['event_id'])['google_meet']['url'] == LINK


def test_registered_tool_declares_and_accepts_the_new_arguments(monkeypatch):
    ctx, calendar, _, handlers = registered(monkeypatch)
    Google().attach(ctx.providers.adapter)
    properties = plugin.SCHEMAS['cal_create']['properties']
    assert properties['google_meet'] == {'type': 'boolean', 'default': False} and 'request_id' in properties
    args = meeting(calendar, attendees=[{'email': 'guest@example.test', 'name': 'Guest'}])
    prepared = json.loads(handlers['cal_create'](**args))
    assert prepared['status'] == 'needs_arguments'
    args = prepared['retry_arguments']
    args = {**args, 'request_id': json.loads(handlers['cal_create'](**args))['request_id'], 'confirm': True}
    made = json.loads(handlers['cal_create'](**args))
    assert made['google_meet']['status'] == 'ready'
    assert json.loads(handlers['cal_create'](**args))['event_id'] == made['event_id']


@contextlib.contextmanager
def statements(ctx):
    seen, connect = [], ctx.store._conn
    @contextlib.contextmanager
    def traced():
        with connect() as connection:
            connection.set_trace_callback(seen.append)
            yield connection
    ctx.store._conn = traced
    try:
        yield seen
    finally:
        ctx.store._conn = connect


def test_reading_one_event_does_not_scan_the_history_of_calendars_or_their_deletions():
    ctx, calendar, _ = meet_context()
    made = book(ctx, meeting([calendar, *(add_calendar(ctx, name) for name in 'abc')]))
    with statements(ctx) as seen:
        assert ctx.store.native_cache_source(ctx.store.get_event(made['event_id']))
        read(ctx, made['event_id'])
    query = next(sql for sql in seen if 'result_json FROM intents' in sql)
    with ctx.store._conn() as connection:
        plan = ' '.join(row[3] for row in connection.execute('EXPLAIN QUERY PLAN ' + query))
    assert 'SEARCH' in plan and 'event_id=?' in plan
    assert not [sql for sql in seen if "kind='calendar'" in sql]   # nothing was retired here


def test_shared_resource_lookup_still_uses_the_index_of_states():
    ctx, _, _ = meet_context()
    calendar = add_external_calendar(ctx.store)
    event = ctx.store.insert_event({'calendar_id': calendar, 'title': 'Shared', 'start_utc': START, 'end_utc': START, 'raw_payload': 'ics'})
    with statements(ctx) as seen:
        ctx.store.native_cache_source(ctx.store.get_event(event['id']))
    query = next(sql for sql in seen if 'result_json FROM intents' in sql)
    with ctx.store._conn() as connection:
        plan = ' '.join(row[3] for row in connection.execute('EXPLAIN QUERY PLAN ' + query))
    assert 'idx_intents_state' in plan and 'SCAN' not in plan


@pytest.mark.parametrize('case, warned', [('follows', True), ('no meet', False), ('apart', False), ('read only', False)])
def test_splitting_a_series_warns_about_the_meet_of_a_copy_that_is_split_with_it(case, warned):
    ctx, calendar, server = meet_context()
    source = add_local_calendar(ctx.store, 'mine')
    made = json.loads(tools.cal_create(ctx, title='Plain', start=START, calendars=[source, calendar], rrule='FREQ=WEEKLY;COUNT=4', confirm=True))['event']
    copy = next(e for e in ctx.store.group_masters(made['link_group_id']) if e['calendar_id'] == calendar)
    if case != 'no meet':   # its owner adds a Meet to the copy in Google itself
        item = server.live()[0]
        item.update(conferenceData={'createRequest': {'requestId': 'made-in-google', 'status': {'statusCode': 'success'}}, 'entryPoints': video(LINK)},
                    etag=server._etag())
        sync(ctx, calendar)
        assert read(ctx, copy['id'])['google_meet']['status'] == 'ready'
    if case == 'apart':
        ctx.store.update_event(copy['id'], {'link_state': 'diverged'})
    if case == 'read only':
        ctx.store.upsert_calendar({**ctx.store.get_calendar(calendar), 'writable': False})
    date = made['id'] + '@' + DATE
    shown = json.loads(tools.cal_update(ctx, id=date, scope='following', title='Later'))
    assert shown['status'] == 'needs_confirm' and ('Meet' in shown.get('warning', '')) == warned
    assert 'Meet' not in json.loads(tools.cal_update(ctx, id=date, title='Later')).get('warning', '')   # one date splits nothing
    done = edit(ctx, date, scope='following', title='Later', expected_series_id=shown['expected_series_id'])
    assert ('Meet' in done.get('warning', '')) == warned
    assert len(server.live()) == (2 if case in ('follows', 'no meet') else 1)
