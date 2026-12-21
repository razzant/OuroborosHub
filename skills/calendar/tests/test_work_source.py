"""Calendar schedule-source tests: real SQLite/occurrences with synthetic provider data."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import pytest
import yaml

SKILL = str(Path(__file__).resolve().parents[1])
if SKILL not in sys.path:
    sys.path.insert(0, SKILL)

from model import DAV_REPLACED, DEFAULT_LOCAL_CALENDAR_ID as LOCAL, iso_utc
import accounts
import ops
import plugin
import providers
import providers_google
import reminders
import tools
from google_host import HostGoogleAdapter
from host_sign_in import HostError
from providers_google import GoogleAdapter
from scripts import worker
from store import Store
import work_source as work
import work_google
import work_provider


UTC = timezone.utc
BASE = datetime(2031, 5, 5, 8, tzinfo=UTC)


@pytest.fixture
def case(tmp_path, monkeypatch):
    result = SimpleNamespace(store=Store(str(tmp_path)), now=BASE)
    for module in (work, worker, providers, providers_google):
        monkeypatch.setattr(module, 'now_utc', lambda: result.now)
    result.store.set_setting('timezone', 'UTC')
    return result


def read(case, **args):
    reply = json.loads(work.cal_work(case.store.state_dir, **args, confirm=getattr(case, 'confirm', None)))
    for row in [reply, *reply.get('windows', [])]:
        for field in ('observed_at', 'valid_until', 'due_at', 'not_after'):
            if field in row:
                row[field] = row[field].replace('Z', '+00:00')  # compare instants on Python 3.10 too
    return reply


def bind(case, **args):
    preview = read(case, action='preview', **args)
    assert preview.get('status') == 'preview', preview
    return preview['arguments']


def assert_wire(reply):
    assert set(reply) == {'state', 'observed_at', 'valid_until', 'windows'}
    observed, valid = [datetime.fromisoformat(reply[k].replace('Z', '+00:00')) for k in ('observed_at', 'valid_until')]
    assert observed.utcoffset() == valid.utcoffset() == timedelta()
    assert timedelta() < valid - observed <= timedelta(minutes=10)
    assert len(reply['windows']) <= 128
    assert len({w['key'] for w in reply['windows']}) == len(reply['windows'])
    assert reply['windows'] == sorted(reply['windows'], key=lambda w: (w['due_at'], w['not_after'], w['key']))
    for window in reply['windows']:
        assert set(window) == {'key', 'due_at', 'not_after'} and work.HEX.fullmatch(window['key'])
        due, end = [datetime.fromisoformat(window[k].replace('Z', '+00:00')) for k in ('due_at', 'not_after')]
        assert due.tzinfo is not None and end.tzinfo is not None and due < end
    return reply


def event(case, eid, start, **fields):
    return case.store.insert_event({'id': eid, 'title': f'Synthetic meeting {eid}', 'calendar_id': LOCAL,
                                    'tz': 'UTC', 'start_utc': iso_utc(start),
                                    'end_utc': iso_utc(start + timedelta(hours=1)), **fields})


def move(case, eid, start, **kwargs):
    return ops.update_event(case.store, None, eid,
                            {'start_utc': iso_utc(start), 'end_utc': iso_utc(start + timedelta(hours=1))}, **kwargs)


def test_registered_read_handler_works_without_host_and_leaves_no_rules(case, monkeypatch):
    handlers = {}
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, register_tool=lambda **k: handlers.update({k['name']: k}),
                          register_ui_tab=lambda *a, **k: None, register_companion_process=lambda *a: None)
    monkeypatch.setattr(plugin, 'register_routes', lambda *a: None)
    monkeypatch.setattr(plugin.tools, 'Context', lambda *a: pytest.fail('read must not construct network context'))
    event(case, 'evt_demo', BASE + timedelta(hours=4))
    with case.store._conn() as conn:
        before = tuple(conn.iterdump())
    plugin.register(api)
    handler = handlers['cal_work']['handler']
    preview = json.loads(handler(action='preview', event_id='evt_demo', minutes_before=120))
    assert preview['arguments'] == {'event_id': 'evt_demo', 'minutes_before': 120}
    result = handler(**preview['arguments'])
    slot = assert_wire(json.loads(result))['windows'][0]
    assert ops._parse_occurrence_key(slot['due_at']) == BASE + timedelta(hours=2)
    assert 'evt_demo' not in result and 'Synthetic meeting' not in result
    assert json.loads(handler(action='lookup', key=slot['key'], **preview['arguments']))['window']['event_id'] == 'evt_demo'
    manifest = yaml.safe_load((Path(plugin.__file__).parent / 'SKILL.md').read_text(encoding='utf-8').split('---')[1])
    declared = {d['name']: d for d in manifest['tools']}
    assert len(handlers) == len(declared) == 11 and 'cal_work_rule' not in handlers
    assert manifest['version'] == '2.2.1' and manifest['plugin_api'] == '2.0'
    assert set(manifest['permissions']) == {'tool', 'route', 'widget', 'net', 'read_settings', 'companion_process', 'notify_owner'}
    assert declared['cal_work'] == {'name': 'cal_work', 'effect': 'read', 'target': ['event_id', 'series_ids']}
    with case.store._conn() as conn:
        assert tuple(conn.iterdump()) == before and not any('work_rules' in s for s in before)
    assert not (Path(case.store.state_dir) / 'schedule-sources.json').exists()


def test_read_before_cache_initialization_does_not_create_it(tmp_path):
    state = tmp_path / 'state-never-created'
    assert json.loads(work.cal_work(str(state), event_id='evt_demo', minutes_before=30))['state'] == 'unavailable'
    assert not state.exists()


@pytest.mark.parametrize('args', [
    {'event_id': 'Synthetic meeting evt_demo', 'minutes_before': 5},
    {'event_id': 'evt_demo', 'minutes_before': 0},
    {'event_id': 'evt_demo', 'minutes_before': True},
    {'event_id': 'evt_demo', 'minutes_before': 5, 'days_before': 1},
    {'event_id': 'evt_demo', 'days_before': 1, 'at': '20:00', 'timezone': 'Not/AZone'},
    {'event_id': 'evt_demo', 'series_ids': ['evt_demo'], 'minutes_before': 5},
    {'event_id': 'evt_demo@', 'minutes_before': 5},
    {'series_ids': ['evt_demo'], 'minutes_before': 5},
])
def test_unusable_selection_cannot_open_window(case, args):
    event(case, 'evt_demo', BASE + timedelta(hours=3))
    assert read(case, **args)['state'] == 'unavailable'


def test_single_a_to_b_to_a_restart_and_open_window(case):
    first = BASE + timedelta(hours=4)
    event(case, 'evt_demo', first)
    args = bind(case, event_id='evt_demo', minutes_before=120)
    original = assert_wire(read(case, **args))['windows'][0]
    for current in (BASE + timedelta(days=1), first):
        move(case, 'evt_demo', current)
        ops.update_event(case.store, None, 'evt_demo', {'title': 'Changed title, not identity'})
        case.store = Store(case.store.state_dir)
        actual = assert_wire(read(case, **args))['windows'][0]
        assert actual['key'] == original['key'] and actual['due_at'] == iso_utc(current - timedelta(hours=2))
    case.now = first - timedelta(minutes=3)
    open_window = assert_wire(read(case, **args))
    assert open_window['observed_at'] == iso_utc(case.now) and open_window['windows'] == [original]
    case.now = first
    assert assert_wire(read(case, **args))['state'] == 'ended'
    assert read(case, action='lookup', key=original['key'], **args)['window']['event_id'] == 'evt_demo'


@pytest.mark.parametrize('change', [{'my_response': 'declined'}, None])
def test_cancel_or_decline_does_not_open_window(case, change):
    event(case, 'evt_demo', BASE + timedelta(hours=4))
    args = bind(case, event_id='evt_demo', minutes_before=5)
    assert assert_wire(read(case, **args))['windows']
    if change:
        ops.update_event(case.store, None, 'evt_demo', change)
    else:
        ops.delete_event(case.store, None, 'evt_demo')
    result = assert_wire(read(case, **args))
    assert result['state'] == 'ended' and not result['windows']


def test_local_observation_is_not_dated_after_the_sqlite_snapshot(case, monkeypatch):
    start = BASE + timedelta(hours=2, seconds=2)
    event(case, 'local', start)
    read_selection = work._selection
    def before_cancel(view, *args):
        selected = read_selection(view, *args)
        case.now += timedelta(seconds=4)
        ops.delete_event(case.store, None, 'local')
        return selected
    monkeypatch.setattr(work, '_selection', before_cancel)
    result = assert_wire(read(case, event_id='local', minutes_before=120))
    assert result['observed_at'] == iso_utc(BASE) < result['windows'][0]['due_at']


def test_series_and_exact_slot_move_together_without_rekeying(case):
    first = BASE + timedelta(days=1)
    event(case, 'evt_series', first, rrule='FREQ=WEEKLY;COUNT=5;BYDAY=TU')
    event(case, 'evt_other', first + timedelta(hours=3), rrule='FREQ=WEEKLY;COUNT=5')
    event(case, 'evt_unselected', first + timedelta(hours=4), rrule='FREQ=WEEKLY;COUNT=5')
    address = 'evt_series@' + iso_utc(first)
    recurring = bind(case, series_ids=['evt_other', 'evt_series'], days_before=1, at='20:30', timezone='Europe/Paris')
    exact = bind(case, event_id=address, minutes_before=120)
    assert set(recurring['anchors'][1]) == work.CLOCK_FIELDS
    assert 'Synthetic' not in json.dumps(recurring['anchors'])
    assert read(case, series_ids=['evt_series'], minutes_before=5)['state'] == 'unavailable'
    assert read(case, action='preview', event_id='evt_series@' + iso_utc(first + timedelta(days=2)), minutes_before=5)['status'] == 'unavailable'
    windows = assert_wire(read(case, **recurring))['windows']
    assert {w['not_after'] for w in windows} == {iso_utc(first), iso_utc(first + timedelta(hours=3))}
    series_key = next(w['key'] for w in windows if w['not_after'] == iso_utc(first))
    single_key = assert_wire(read(case, **exact))['windows'][0]['key']
    effective = first + timedelta(hours=5)
    move(case, address, effective)
    for start in (first + timedelta(days=1), first):
        move(case, 'evt_series', start, scope='all')
        moved = assert_wire(read(case, **exact))['windows'][0]
        assert moved['key'] == single_key
        assert moved['not_after'] == iso_utc(effective + (start - first))
        source = read(case, action='lookup', key=series_key, **recurring)['window']
        assert source['not_after'] == moved['not_after']
        assert case.store.get_event(source['event_id'])['master_id'] == 'evt_series'
    ops.update_event(case.store, None, 'evt_series@' + iso_utc(first + timedelta(days=7)), {'title': 'Synthetic suffix'}, scope='following')
    for args in (recurring, exact):
        result = read(case, **args)
        assert result['state'] == 'unavailable' and result['rebind'] is True and 'bind' in result['reason']


def test_days_before_dst_spring_gap_fall_fold_and_date_follow_owner(case):
    timing = work._timing(None, 0, '02:30', 'Europe/Paris')
    zone = ZoneInfo('Europe/Paris')
    for effective, opened in [('2031-03-30T10:00', '2031-03-30T01:30'), ('2031-10-26T10:00', '2031-10-26T00:30')]:
        day = datetime.fromisoformat(effective).replace(tzinfo=zone)
        assert work._opens(day, timing) == datetime.fromisoformat(opened).replace(tzinfo=UTC)
    event(case, 'evt_floating', BASE + timedelta(hours=6), time_kind='floating')
    args = bind(case, event_id='evt_floating', days_before=1, at='20:30', timezone='Europe/Paris')
    before = assert_wire(read(case, **args))['windows'][0]
    case.store.set_setting('timezone', 'Europe/Paris')
    after = assert_wire(read(case, **args))['windows'][0]
    assert after['not_after'] == iso_utc(BASE + timedelta(hours=4))
    assert after['due_at'] == before['due_at'] and after['key'] == before['key']


def test_oversized_projection_is_unavailable_without_truncation(case):
    start = BASE + timedelta(hours=1)
    event(case, 'evt_hourly', start, rrule='FREQ=HOURLY;COUNT=160')
    args = bind(case, series_ids=['evt_hourly'], minutes_before=1)
    result = read(case, **args)
    assert result['state'] == 'unavailable' and 'windows' not in result


def test_future_exact_events_with_no_current_window_are_not_ended(case):
    start = BASE + timedelta(days=30)
    event(case, 'evt_distant', start)
    far = bind(case, event_id='evt_distant', minutes_before=120)
    assert assert_wire(read(case, **far))['state'] == 'ready' and not read(case, **far)['windows']
    move(case, 'evt_distant', BASE + timedelta(hours=2))
    evening = bind(case, event_id='evt_distant', days_before=0, at='20:30', timezone='UTC')
    assert assert_wire(read(case, **evening))['state'] == 'ready' and not read(case, **evening)['windows']
    move(case, 'evt_distant', BASE + timedelta(hours=13))
    assert len(assert_wire(read(case, **evening))['windows']) == 1


def test_minutes_use_elapsed_time_and_all_day_uses_its_civil_date(case):
    case.now = datetime(2031, 3, 29, 8, tzinfo=UTC)
    case.store.set_setting('timezone', 'Europe/Paris')
    event(case, 'floating', datetime(2031, 3, 30, 3, 30, tzinfo=UTC), time_kind='floating')
    window = assert_wire(read(case, event_id='floating', minutes_before=45))['windows'][0]
    assert window['due_at'] == '2031-03-30T00:45:00+00:00'
    case.store.set_setting('timezone', 'Asia/Tokyo')
    event(case, 'whole-day', datetime(2031, 3, 31, 0, tzinfo=UTC), all_day=True)
    reply = assert_wire(read(case, event_id='whole-day', days_before=1, at='16:00', timezone='Europe/Paris'))
    assert reply['windows'][0]['due_at'] == '2031-03-30T14:00:00+00:00'


def test_lookup_filters_one_key_before_the_window_limit(case):
    case.now = BASE.replace(hour=4, minute=45)
    start = BASE.replace(hour=5) - timedelta(days=3)
    event(case, 'dense', start, rrule='FREQ=DAILY;BYHOUR=' + ','.join(map(str, range(5, 21))))
    args = bind(case, series_ids=['dense'], minutes_before=30)
    windows = assert_wire(read(case, **args))['windows']
    assert len(windows) == 113
    selected = windows[0]
    found = read(case, action='lookup', key=selected['key'], **args)
    assert found['window']['event_id'] == 'dense@' + iso_utc(BASE.replace(hour=5))


def test_full_projection_fits_the_old_host_tool_result_limit(case):
    event(case, 'hourly', BASE + timedelta(hours=1), rrule='FREQ=HOURLY;COUNT=128')
    args = bind(case, series_ids=['hourly'], minutes_before=30)
    raw = work.cal_work(case.store.state_dir, **args)
    assert len(raw.encode()) <= work.TOOL_RESULT_LIMIT and len(json.loads(raw)['windows']) == 128
    assert len(assert_wire(read(case, **args))['windows']) == 128


@pytest.mark.parametrize('prior', ['', 'accepted'])
def test_unanswered_moved_date_inherits_series_decline(case, prior):
    first = BASE + timedelta(days=1)
    event(case, 'series', first, rrule='FREQ=WEEKLY;COUNT=3', my_response=prior)
    address = 'series@' + iso_utc(first)
    moved = first + timedelta(hours=2)
    move(case, address, moved)
    override = case.store.exceptions_for('series')[0]
    assert override['my_response'] == ''
    args = bind(case, event_id=address, minutes_before=30)
    assert assert_wire(read(case, **args))['windows']
    reminders.set_rules(case.store, default=[30])
    case.now = moved - timedelta(minutes=40)
    def plan():
        return reminders.plan(case.store, lambda s, e: ops.expand_window(case.store, s, e, owner_tz=UTC), now=case.now)
    assert plan() == 1
    ops.update_event(case.store, None, 'series', {'my_response': 'declined'}, scope='all')
    assert assert_wire(read(case, **args))['state'] == 'ended'
    assert reminders._occurrence_state(case.store, case.store.get_event('series'), moved, case.now,
                                       UTC, iso_utc(first))[1]['my_response'] == 'declined'
    assert plan() == 0 and not case.store.upcoming_reminders(case.now)
    ops.update_event(case.store, None, address, {'my_response': 'accepted'}, scope='this')
    assert assert_wire(read(case, **args))['windows']
    assert plan() == 1


@pytest.mark.parametrize('time_kind', ['absolute', 'floating'])
@pytest.mark.parametrize('minutes', [30, 60])
def test_spring_gap_move_preserves_exact_and_series_keys_for_a_retained_exception(case, time_kind, minutes):
    paris = ZoneInfo('Europe/Paris')
    first = datetime(2031, 3, 23, 3, 30, tzinfo=paris)
    gap = datetime(2031, 3, 30, 3, 30, tzinfo=paris)
    duration = timedelta(minutes=minutes)
    end = iso_utc(gap.astimezone(UTC) + duration)
    case.now = gap.astimezone(UTC) - timedelta(minutes=10)  # the actual work window is open
    case.store.set_setting('timezone', 'Europe/Paris')
    event(case, 'series', first, end_utc=iso_utc(first + duration), tz='Europe/Paris', time_kind=time_kind, rrule='FREQ=WEEKLY;COUNT=2')
    address = 'series@' + iso_utc(gap)
    ops.update_event(case.store, None, address, {'title': 'Retained exception'}, scope='this')
    exact = bind(case, event_id=address, minutes_before=30)
    whole = bind(case, series_ids=['series'], minutes_before=30)
    original = assert_wire(read(case, **exact))['windows'][0]
    assert original['due_at'] < iso_utc(case.now) < original['not_after']
    assert original in read(case, **whole)['windows']
    override, = case.store.exceptions_for('series')
    for target in (first.replace(hour=2), first):
        move(case, 'series', target, scope='all')
        saved = case.store.get_event(override['id'])
        assert (saved['recurrence_id'], saved['start_utc'], saved['end_utc']) == (iso_utc(gap), iso_utc(gap), end)
        assert assert_wire(read(case, **exact))['windows'] == [original]
        assert assert_wire(read(case, **whole))['windows'] == [original]
        for args in (whole, exact):
            found = read(case, action='lookup', key=original['key'], **args)['window']
            assert found == {**original, 'event_id': override['id']}


def test_spring_gap_virtual_half_hour_keeps_exact_and_series_windows(case):
    paris = ZoneInfo('Europe/Paris')
    first = datetime(2031, 3, 23, 3, 30, tzinfo=paris)
    gap = datetime(2031, 3, 30, 1, 30, tzinfo=UTC)  # 02:30 nominal, 03:30 after the gap
    duration = timedelta(minutes=30)
    case.now = gap - timedelta(minutes=10)
    case.store.set_setting('timezone', 'Europe/Paris')
    event(case, 'spring', first, end_utc=iso_utc(first + duration), tz='Europe/Paris',
          time_kind='floating', rrule='FREQ=WEEKLY;COUNT=2')
    address = 'spring@' + iso_utc(gap)
    exact = bind(case, event_id=address, minutes_before=30)
    whole = bind(case, series_ids=['spring'], minutes_before=30)
    original, = assert_wire(read(case, **exact))['windows']
    assert original['due_at'] == iso_utc(gap - duration) and original['not_after'] == iso_utc(gap)

    for target, owner_zone, start in (
        (first.replace(hour=2), 'Europe/Paris', gap),
        (first.replace(hour=2), 'UTC', gap + timedelta(hours=1)),
        (first, 'Europe/Paris', gap),
    ):
        ops.update_event(case.store, None, 'spring', {
            'start_utc': iso_utc(target), 'end_utc': iso_utc(target + duration),
        }, scope='all')
        case.store.set_setting('timezone', owner_zone)
        zone = ZoneInfo(owner_zone)
        assert not case.store.exceptions_for('spring')
        expected = {**original, 'due_at': iso_utc(start - duration), 'not_after': iso_utc(start)}
        for args in (exact, whole):
            assert assert_wire(read(case, **args))['windows'] == [expected]
            assert read(case, action='lookup', key=original['key'], **args)['window'] == {**expected, 'event_id': address}
        shown, = ops.expand_window(case.store, start + timedelta(seconds=1), start + timedelta(seconds=2), owner_tz=zone)
        assert (shown['id'], shown['start_utc'], shown['end_utc']) == (address, iso_utc(start), iso_utc(start + duration))
        ctx = tools.Context(SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {}))
        detail = json.loads(tools.cal_events(ctx, id=address))
        assert detail['status'] == 'ok' and iso_utc(datetime.fromisoformat(detail['event']['start'])) == iso_utc(start)


@pytest.mark.parametrize('hour', [2, 3], ids=['same-displayed-time', 'move-by-one-hour'])
def test_spring_gap_scope_all_uses_the_displayed_floating_slot_after_travel(case, hour):
    paris = ZoneInfo('Europe/Paris')
    first = datetime(2031, 3, 23, 2, 30, tzinfo=paris)
    duration = timedelta(minutes=30)
    original_key = '2031-03-30T01:30:00+00:00'
    address = f'spring-edit@{original_key}'
    case.now = datetime(2031, 3, 30, 2, 20, tzinfo=UTC)
    event(case, 'spring-edit', first, end_utc=iso_utc(first + duration), tz='Europe/Paris',
          time_kind='floating', rrule='FREQ=WEEKLY;COUNT=2;BYHOUR=2')
    exact = bind(case, event_id=address, minutes_before=30)
    whole = bind(case, series_ids=['spring-edit'], minutes_before=30)
    original, = assert_wire(read(case, **exact))['windows']
    ctx = tools.Context(SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {}))
    assert json.loads(tools.cal_events(ctx, id=address))['event']['start'] == '2031-03-30T02:30:00+00:00'

    result = json.loads(tools.cal_update(ctx, id=address, scope='all', start=f'2031-03-30T0{hour}:30', confirm=True))
    assert result['status'] == 'updated', result
    master = case.store.get_event('spring-edit')
    expected_first = first.replace(hour=hour)
    assert master['start_utc'] == iso_utc(expected_first)
    assert master['end_utc'] == iso_utc(expected_first + duration)
    assert f'BYHOUR={hour}' in master['rrule']
    assert not case.store.exceptions_for(master['id'])
    displayed_start = datetime(2031, 3, 30, hour, 30, tzinfo=UTC)
    shown, = ops.expand_window(case.store, displayed_start, displayed_start + timedelta(seconds=1), owner_tz=UTC)
    assert (shown['id'], shown['start_utc'], shown['end_utc']) == (
        address, iso_utc(displayed_start), iso_utc(displayed_start + duration))
    expected = {**original, 'due_at': iso_utc(displayed_start - duration), 'not_after': iso_utc(displayed_start)}
    for args in (exact, whole):
        assert assert_wire(read(case, **args))['windows'] == [expected]
        assert read(case, action='lookup', key=expected['key'], **args)['window'] == {**expected, 'event_id': address}


@pytest.mark.parametrize('recorded_zone', ['UTC', 'Europe/Moscow'])
@pytest.mark.parametrize('edit,displayed,nominal_hour,minutes', [
    ({'start': '2031-03-30T03:30'}, '2031-03-30T03:30', 2, 30),
    ({'start': '2031-03-30T04:30'}, '2031-03-30T04:30', 4, 30),
    ({'end': '2031-03-30T04:15'}, '2031-03-30T03:30', 2, 45),
    ({'duration_min': 75}, '2031-03-30T03:30', 2, 75),
    ({'start': '2031-03-31T00:30'}, '2031-03-31T00:30', 0, 30),
], ids=['same', 'move', 'end-only', 'duration-only', 'next-day'])
def test_spring_gap_scope_all_edits_in_the_recorded_series_clock(case, recorded_zone, edit, displayed, nominal_hour, minutes):
    paris, recorded = ZoneInfo('Europe/Paris'), ZoneInfo(recorded_zone)
    first = datetime(2031, 3, 23, 2, 30, tzinfo=recorded)
    slot = first + timedelta(days=7)
    event(case, 'travel', first, end_utc=iso_utc(first + timedelta(minutes=30)), tz=recorded_zone,
          time_kind='floating', rrule='FREQ=WEEKLY;COUNT=2')
    case.store.set_setting('timezone', 'Europe/Paris')
    ctx = tools.Context(SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {}))
    address = 'travel@' + iso_utc(slot)
    assert json.loads(tools.cal_events(ctx, id=address))['event']['start'] == '2031-03-30T03:30:00+02:00'

    result = json.loads(tools.cal_update(ctx, id=address, scope='all', confirm=True, **edit))
    assert result['status'] == 'updated', result
    start = datetime.fromisoformat(displayed).replace(tzinfo=paris)
    duration = timedelta(minutes=minutes)
    case.now = start.astimezone(UTC) - timedelta(minutes=10)
    nominal = start.replace(hour=nominal_hour, tzinfo=recorded)
    anchor = nominal - timedelta(days=7)
    master = case.store.get_event('travel')
    assert (master['start_utc'], master['end_utc']) == (iso_utc(anchor), iso_utc(anchor + duration))
    assert not case.store.exceptions_for(master['id'])
    updated_address = 'travel@' + iso_utc(nominal)
    item = json.loads(tools.cal_events(ctx, id=updated_address))['event']
    assert item['start'] == start.isoformat() and item['end'] == (start + duration).isoformat()
    for args in (bind(case, event_id=updated_address, minutes_before=30), bind(case, series_ids=['travel'], minutes_before=30)):
        window, = assert_wire(read(case, **args))['windows']
        assert window['due_at'] == iso_utc(start - timedelta(minutes=30)) and window['not_after'] == iso_utc(start)
        assert read(case, **args, action='lookup', key=window['key'])['window']['event_id'] == updated_address


def test_spring_gap_start_only_edit_materializes_one_floating_date(case):
    paris = ZoneInfo('Europe/Paris')
    first = datetime(2031, 3, 23, 1, 45, tzinfo=paris)
    slot = datetime(2031, 3, 30, 0, 45, tzinfo=UTC)
    case.now = slot
    case.store.set_setting('timezone', 'Europe/Paris')
    master = event(case, 'one-edit', first, end_utc=iso_utc(first + timedelta(minutes=30)), tz='Europe/Paris',
                   time_kind='floating', rrule='FREQ=WEEKLY;COUNT=2')
    address = 'one-edit@' + iso_utc(slot)
    ctx = tools.Context(SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {}))
    result = json.loads(tools.cal_update(ctx, id=address, start='2031-03-30T02:45', confirm=True))
    assert result['status'] == 'updated', result
    override, = case.store.exceptions_for(master['id'])
    assert override['recurrence_id'] == iso_utc(slot)
    assert (override['start_utc'], override['end_utc']) == ('2031-03-30T01:45:00+00:00', '2031-03-30T02:15:00+00:00')


def test_fall_fold_virtual_half_hour_overlaps_both_sides_of_the_clock_jump(case):
    paris = ZoneInfo('Europe/Paris')
    first = datetime(2031, 10, 19, 2, 45, tzinfo=paris)
    event(case, 'fall', first, end_utc=iso_utc(first + timedelta(minutes=30)), tz='Europe/Paris',
          time_kind='floating', rrule='FREQ=WEEKLY;COUNT=2')
    start = datetime(2031, 10, 26, 0, 45, tzinfo=UTC)  # first 02:45
    end = datetime(2031, 10, 26, 2, 15, tzinfo=UTC)  # 03:15 in the same wall clock
    second_hour = start + timedelta(minutes=44)
    for left, right in ((start - timedelta(minutes=5), start + timedelta(minutes=25)),
                        (second_hour, second_hour + timedelta(seconds=1))):
        shown, = ops.expand_window(case.store, left, right, owner_tz=paris)
        assert (shown['start_utc'], shown['end_utc']) == (iso_utc(start), iso_utc(end))
    assert ops.expand_window(case.store, end, end + timedelta(seconds=1), owner_tz=paris) == []


@pytest.mark.parametrize('history', [False, True])
def test_legacy_local_reply_ambiguity_holds_only_its_date_and_preserves_a_proven_reply(case, history):
    first = BASE + timedelta(hours=3)
    event(case, 'legacy', first, rrule='FREQ=DAILY;COUNT=3', my_response='accepted')
    address = 'legacy@' + iso_utc(first)
    move(case, address, first + timedelta(minutes=10))
    old, = case.store.exceptions_for('legacy')
    case.store.update_event(old['id'], {'my_response': 'accepted'})  # same row shape in 2.1.2, with or without a reply
    exact = bind(case, event_id=address, minutes_before=30)
    series = bind(case, series_ids=['legacy'], minutes_before=30)
    key = assert_wire(read(case, **exact))['windows'][0]['key']
    if history:
        account = case.store.get_calendar(old['calendar_id'])['account_id']
        receipt = case.store.add_intent('rsvp', account, old['calendar_id'], old['id'], {'response': 'accepted'})
        case.store.settle_intent(receipt['id'], 'done', {'ok': True})
    ops.update_event(case.store, None, 'legacy', {'my_response': 'declined'}, scope='all')
    sched = read(case, **series)
    if history:
        assert [w['key'] for w in sched['windows']] == [key]
        assert read(case, **exact)['windows'][0]['key'] == key
    else:
        assert read(case, **exact)['state'] == 'unavailable' and not sched['windows']
        assert read(case, action='lookup', key=key, **series)['status'] == 'unavailable'
        assert case.store.get_event(old['id'])['my_response'] == 'accepted'
        ops.update_event(case.store, None, address, {'my_response': 'accepted'}, scope='this')
        assert read(case, **exact)['windows'][0]['key'] == key


def test_legacy_local_decline_does_not_hold_the_other_dates(case):
    first = BASE + timedelta(hours=3)
    event(case, 'legacy', first, rrule='FREQ=DAILY;COUNT=3', my_response='accepted')
    move(case, 'legacy@' + iso_utc(first), first + timedelta(minutes=10))
    old, = case.store.exceptions_for('legacy')
    case.store.update_event(old['id'], {'my_response': 'declined'})
    args = bind(case, series_ids=['legacy'], minutes_before=30)
    ends = [w['not_after'] for w in assert_wire(read(case, **args))['windows']]
    assert ends == [iso_utc(first + timedelta(days=n)) for n in (1, 2)]


@pytest.mark.parametrize('far_slot', [False, True])
@pytest.mark.parametrize('consumer', ['plan', 'deliver'])
def test_legacy_local_reply_holds_reminders_until_the_date_is_answered(case, monkeypatch, far_slot, consumer):
    moved = BASE + timedelta(hours=3, minutes=10)
    first = moved - timedelta(minutes=10) + timedelta(days=14 if far_slot else 0)
    slot = iso_utc(first)
    address = 'legacy@' + slot
    event(case, 'legacy', first, rrule='FREQ=DAILY;COUNT=3', my_response='accepted')
    move(case, address, moved)
    old, = case.store.exceptions_for('legacy')
    case.store.update_event(old['id'], {'my_response': 'accepted'})  # legacy copy, no evidence of a date-specific answer
    reminders.set_rules(case.store, default=[30])
    monkeypatch.setattr(reminders, 'now_utc', lambda: case.now)
    fire = moved - timedelta(minutes=30)
    case.now = fire - timedelta(minutes=10)
    def plan():
        reminders.plan(case.store, lambda s, e: ops.expand_window(case.store, s, e, owner_tz=UTC), now=case.now)
    def due():
        return [r for r in case.store.due_reminders(fire) if r['recurrence_id'] == slot]
    sent = []
    channel = SimpleNamespace(send=lambda key, _: (sent.append(key) or ('sent', 'fixture')))
    plan()
    queue, = due()
    ops.update_event(case.store, None, 'legacy', {'my_response': 'declined'}, scope='all')
    if consumer == 'plan':
        plan()
        assert not due()
    else:
        # Run without a replan: delivery must independently recheck its queued date.
        case.now = fire
        reminders.deliver_due(case.store, channel, UTC, now=case.now)
        assert not sent
    assert case.store.get_event(old['id'])['my_response'] == 'accepted'
    ops.update_event(case.store, None, address, {'my_response': 'accepted'}, scope='this')
    plan()
    case.now = fire
    assert reminders.deliver_due(case.store, channel, UTC, now=case.now)['sent'] == 1
    assert sent == [queue['notice_id']]


@pytest.mark.parametrize('count,dates,dense', [(3, 120, False), (4, 150, True)])
def test_preview_refuses_arguments_that_cannot_be_carried_by_the_host(case, count, dates, dense):
    ids = []
    for i in range(count):
        eid = f'series-{i}'
        start = BASE + timedelta(hours=i+1)
        event(case, eid, start, rrule='FREQ=MINUTELY;COUNT=1' if dense else 'FREQ=WEEKLY;COUNT=1',
              rdates=','.join(iso_utc(start + timedelta(weeks=w+2)) for w in range(dates)))
        ids.append(eid)
    args = {'series_ids': ids, 'minutes_before': 30}
    with case.store.read_snapshot() as view:
        _, long_args = work._selection(view, '', ids, None, True)
    encoded = json.dumps({**args, **long_args}, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    assert len(encoded) > 8192 and (len(encoded) > 15000) is dense
    result = read(case, action='preview', **args)
    assert result['status'] == 'unavailable' and 'arguments' not in result and 'fewer series' in result['reason']


def test_preview_carries_two_short_series_and_rejects_future_external_overlap(case, monkeypatch):
    feed = google(case, monkeypatch)
    start = BASE + timedelta(days=8)
    feed.items = [wire('daily', start, recurrence=['RRULE:FREQ=DAILY;COUNT=9']),
                  wire('weekly', start, recurrence=['RRULE:FREQ=WEEKLY;COUNT=3'])]
    assert feed.sync()['status'] == 'ok'
    daily, weekly = (case.store.find_by_external(feed.cid, external_id=name)['id'] for name in ('daily', 'weekly'))
    too_wide = read(case, action='preview', series_ids=[daily], minutes_before=9*1440)
    assert too_wide['state'] == 'unavailable' and 'shorter lead time' in too_wide['reason'] and len(feed.calls) == 1
    acceptable = read(case, action='preview', series_ids=[daily, weekly], minutes_before=2*1440)
    assert acceptable['state'] == 'ready' and len(acceptable['arguments']['anchors']) == 2
    assert set(acceptable['arguments']['series_ids']) == {daily, weekly}
    assert assert_wire(read(case, **acceptable['arguments']))['windows'] and len(feed.calls) == 1
    case.now = start + timedelta(days=7, minutes=-1)
    eight = read(case, action='preview', series_ids=[daily], minutes_before=8*1440)
    assert eight['state'] == 'ready'


def google(case, monkeypatch):
    aid, cid = 'test-account', 'test-calendar'
    case.store.upsert_account({'id': aid, 'provider': 'google'})
    case.store.upsert_calendar({'id': cid, 'account_id': aid, 'provider': 'google', 'external_id': 'example'})
    adapter = GoogleAdapter('owner@example.test', 'not-a-token', '', BASE + timedelta(days=1), 'unused', '', None)
    fake = SimpleNamespace(items=[], fail=False, omit_calendar=False, omitted=set(), calls=[], cid=cid, aid=aid,
                           advance=timedelta(), token='test-next', listing=None, instances=None, instance_page=None)

    def respond(method, path, params=None, *a, **kw):
        assert method == 'GET'
        fake.calls.append((path, params))
        if fake.fail:
            raise ops.ProviderError('network', 'synthetic access failure')
        if path.endswith('/instances'):
            if fake.instance_page is not None:
                return 200, {}, fake.instance_page
            matching = [{'id': 'weekly_auto', 'recurringEventId': 'weekly',
                         'originalStartTime': item['start'], **{k: v for k, v in item.items() if k != 'id'}}
                        for item in fake.items if item['id'] == 'weekly']
            candidate = fake.instances(params) if callable(fake.instances) else fake.instances
            return 200, {}, {'items': candidate if candidate is not None else matching}
        if path.endswith('/events'):
            case.now += fake.advance
            if fake.listing is not None:
                return 200, {}, fake.listing(params)
            return 200, {}, {'items': [r for r in fake.items if r.get('id') not in fake.omitted], 'nextSyncToken': fake.token}
        resource = next((item for item in fake.items if item['id'] == path.rsplit('/', 1)[-1]), None)
        if resource is not None:
            return 200, {}, resource
        raise ops.ProviderError('not_found', 'synthetic absence', 404)

    monkeypatch.setattr(adapter, '_request', respond)
    monkeypatch.setattr(adapter, 'list_calendars', lambda: [] if fake.omit_calendar else [case.store.get_calendar(cid)])
    fake.providers = SimpleNamespace(adapter_for=lambda _: adapter)
    fake.sync = lambda: worker.sync_account(case.store, fake.providers, case.store.get_account(aid), UTC)
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    monkeypatch.setattr(work_google, '_adapter', lambda _p, key: (adapter, lambda: None) if key == aid else pytest.fail(key))
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    return fake


def wire(eid, start, **extra):
    return {'id': eid, 'iCalUID': f'{eid}@example.test', 'status': 'confirmed', 'etag': iso_utc(start),
            'summary': 'Synthetic provider event', 'start': {'dateTime': iso_utc(start)},
            'end': {'dateTime': iso_utc(start + timedelta(hours=1))}, **extra}


@pytest.mark.parametrize('loss', ['disconnect', 'missing-calendar', 'missing-account', 'freeBusyReader', 'none'])
def test_work_access_loss_before_any_due_time(case, loss):
    aid, cid = 'synthetic-account', 'synthetic-calendar'
    case.store.upsert_account({'id': aid, 'provider': 'google'})
    cal = {'id': cid, 'account_id': aid, 'provider': 'google'}
    case.store.upsert_calendar(cal)
    event(case, 'future', BASE + timedelta(days=30), calendar_id=cid)
    args = {'event_id': 'future', 'minutes_before': 30}
    case.confirm = lambda *_: pytest.fail('access already decided from the local snapshot')
    assert assert_wire(read(case, **args))['windows'] == []

    if loss == 'disconnect':
        case.store.delete_account(aid)
    elif loss in ('missing-calendar', 'missing-account'):
        with case.store._conn() as conn:
            if loss == 'missing-calendar':
                conn.execute('DELETE FROM calendars WHERE id=?', (cid,))
            else:
                conn.execute('DELETE FROM accounts WHERE id=?', (aid,))
    else:
        case.store.upsert_calendar({**cal, 'access_role': loss})

    reply = read(case, **args)
    assert set(reply) == {'state', 'reason', 'access_lost'}
    assert reply['state'] == 'unavailable' and reply['access_lost'] is True
    assert read(case, action='preview', **args) == {
        'status': 'preview', 'state': 'unavailable', 'reason': reply['reason'], 'arguments': args, 'windows': []}
    assert read(case, action='lookup', key='0' * 32, **args) == {'status': 'unavailable', 'reason': reply['reason']}


@pytest.mark.parametrize('kind,status,reason,lost', [
    ('auth', 400, '', True), ('auth', 401, '', True),
    ('auth', 404, 'unknown_account', True), ('auth', 409, 'refresh_rejected', True),
    ('auth', 0, '', False), ('auth', 409, 'handover_unconfirmed', True),
    ('server', 403, '', False), ('forbidden', 403, '', False),
    ('server', 503, 'provider_unreachable', False), ('network', 0, '', False), ('not_found', 404, '', False),
])
def test_work_access_loss_during_confirmation_requires_proven_refusal(case, monkeypatch, kind, status, reason, lost):
    feed = google(case, monkeypatch)
    feed.items = [wire('selected', BASE + timedelta(minutes=20))]
    assert feed.sync()['status'] == 'ok'
    row = case.store.find_by_external(feed.cid, external_id='selected')
    args = bind(case, event_id=row['id'], minutes_before=30)
    key = assert_wire(read(case, **args))['windows'][0]['key']
    calls = []

    def refuse(method, path, *_args, **_kwargs):
        calls.append((method, path))
        raise ops.ProviderError(kind, 'synthetic private provider response', status, reason=reason)

    monkeypatch.setattr(feed.providers.adapter_for(feed.aid), '_request', refuse)
    reply = read(case, **args)
    assert reply['reason'] == 'Could not confirm the selected Calendar event and time'
    assert reply['state'] == 'unavailable' and 'rebind' not in reply and 'windows' not in reply
    if lost:
        assert reply['access_lost'] is True
    else:
        assert 'access_lost' not in reply
    assert len(calls) == 1 and calls[0][0] == 'GET' and calls[0][1].endswith('/events/selected')
    assert read(case, action='lookup', key=key, **args) == {'status': 'unavailable', 'reason': reply['reason']}
    assert calls == calls[:1] * 2


@pytest.mark.parametrize('status,reason,flag', [
    (409, 'token_rejected', 'access_lost'), (409, 'expired', 'access_lost'),
    (409, 'identity_mismatch', 'access_lost'), (409, 'not_signed_in', 'access_lost'),
    (409, 'identity_unavailable', 'access_lost'), (409, 'min_valid_unmet', None),
    (409, '', None), (503, 'sign_in_storage_unavailable', None),
    (404, '', None), (404, 'unknown_account', 'access_lost'),
    (409, 'consent_changed', 'rebind'), (503, 'watch_verification_unavailable', None),
    (409, 'connection_changed', 'rebind'), (409, 'account_selection_required', 'rebind'),
    (409, 'provider_scope_mismatch', 'access_lost'), (409, 'no_client', 'access_lost'),
    (409, 'provider_scope_unconfirmed', 'access_lost'), (409, 'insufficient_scope', 'access_lost'),
    (409, 'provider_approval_required', 'access_lost'), (409, 'invalid_token_response', None),
    (503, 'identity_unavailable', None), (409, 'unrecognized', None),
    (409, 'handover_unconfirmed', 'access_lost'), (503, 'provider_unreachable', None),
])
def test_work_classifies_host_token_refusal_before_google_read(case, monkeypatch, status, reason, flag):
    feed = google(case, monkeypatch)
    feed.items = [wire('selected', BASE + timedelta(minutes=20))]
    assert feed.sync()['status'] == 'ok'
    event_id = case.store.find_by_external(feed.cid, external_id='selected')['id']
    args = bind(case, event_id=event_id, minutes_before=30)
    key = assert_wire(read(case, **args))['windows'][0]['key']
    calls = []

    def token(account, **kwargs):
        calls.append((account, kwargs))
        raise HostError(status, {'reason': reason, 'hint': 'synthetic private host response'})

    adapter = HostGoogleAdapter(feed.aid.removeprefix('google:'),
                                {'account': 'host-account', 'connection_id': 'selected-connection'},
                                SimpleNamespace(token=token))
    adapter._pin_read_connection = True
    monkeypatch.setattr(work_google, '_adapter', lambda *_: (adapter, lambda: None))
    monkeypatch.setattr(providers_google.urllib.request, 'urlopen', lambda *_a, **_kw: pytest.fail('unexpected Google read'))

    message = 'Could not confirm the selected Calendar event and time'
    expected = {'state': 'unavailable', 'reason': message}
    if flag:
        expected[flag] = True
    assert read(case, **args) == expected
    assert read(case, action='lookup', key=key, **args) == {'status': 'unavailable', 'reason': message}
    assert calls == [('host-account', {'connection_id': 'selected-connection', 'rejected': None})] * 2


@pytest.mark.parametrize('original_series', [False, True])
def test_rebind_requires_a_confirmed_shape_change(case, monkeypatch, original_series):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(hours=4)
    feed.items = [wire('selected', first, recurrence=['RRULE:FREQ=DAILY;COUNT=2'] if original_series else [])]
    assert feed.sync()['status'] == 'ok'
    event_id = case.store.find_by_external(feed.cid, external_id='selected')['id']
    target = {'series_ids': [event_id]} if original_series else {'event_id': event_id}
    args = bind(case, **target, minutes_before=30)
    assert assert_wire(read(case, **args))['windows']
    with case.store.transaction() as txn:
        ops._stage_update_event(txn, event_id, {'rrule': 'FREQ=WEEKLY;COUNT=2'}, scope='all')
    pending, = case.store.intents_for_event(event_id)
    assert pending['state'] == 'pending'
    held = read(case, **args)
    leased = case.store.lease_intent(pending['id'], 'synthetic')
    assert case.store.acknowledge_write(leased, case.store.get_event(event_id), {'etag': 'confirmed'}, pending['expected_etag'])
    changed = read(case, **args)
    assert changed['state'] == 'unavailable' and changed['rebind'] is True and 'windows' not in changed
    assert 'access_lost' not in changed
    assert held['state'] == 'unavailable' and 'rebind' not in held and 'unsettled' in held['reason']
    preview = read(case, action='preview', event_id=event_id, minutes_before=30)
    assert preview['status'] == 'unavailable' and 'series_ids' in preview['reason'] and 'rebind' not in preview
    assert assert_wire(read(case, **bind(case, series_ids=[event_id], minutes_before=30)))['windows']
    assert len(feed.calls) == 1  # local admission reads do not try to settle the queued provider write


def test_google_work_uses_ordinary_deltas_then_confirms_one_open_event(case, monkeypatch):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(hours=4)
    feed.items = [wire('selected', first)]
    assert feed.sync()['status'] == 'ok'
    row = case.store.find_by_external(feed.cid, external_id='selected')
    args = bind(case, event_id=row['id'], minutes_before=30)
    initial = assert_wire(read(case, **args))
    assert initial['windows'][0]['not_after'] == iso_utc(first)
    assert initial['valid_until'] == iso_utc(BASE + timedelta(minutes=10))
    assert len(feed.calls) == 1 and feed.calls[0][1]['timeMin']
    earlier = BASE + timedelta(minutes=25)
    feed.items = [wire('selected', earlier)]
    feed.token = 'chain-2'
    feed.sync()
    assert feed.calls[-1][1]['syncToken'] == 'test-next'
    moved = assert_wire(read(case, **args))['windows'][0]
    assert moved['key'] == initial['windows'][0]['key'] and moved['not_after'] == iso_utc(earlier)
    assert feed.calls[-1][0].endswith('/events/selected')
    assert len(feed.calls) == 3

    feed.items[0]['attendees'] = [{'email': 'owner@example.test', 'self': True, 'responseStatus': 'declined'}]
    assert not assert_wire(read(case, **args))['windows']
    feed.items = [{'id': 'selected', 'status': 'cancelled'}]
    assert not assert_wire(read(case, **args))['windows']
    feed.fail = True
    assert read(case, **args)['state'] == 'unavailable'
    assert not case.store.get_event(row['id'])['deleted_at']


def test_google_forecast_expires_before_its_first_unverified_due_time(case, monkeypatch):
    feed = google(case, monkeypatch)
    feed.items = [wire('meeting', BASE + timedelta(minutes=35))]
    feed.sync()
    row = case.store.find_by_external(feed.cid, external_id='meeting')
    before = assert_wire(read(case, event_id=row['id'], minutes_before=30))
    assert before['valid_until'] == before['windows'][0]['due_at'] == iso_utc(BASE + timedelta(minutes=5))
    assert len(feed.calls) == 1


def test_google_work_holds_stale_original_slot_until_exception_moves_into_local_window(case, monkeypatch):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(minutes=40)
    master = wire('weekly', first, recurrence=['RRULE:FREQ=WEEKLY;COUNT=5'])
    feed.items = [master]
    feed.sync()  # bounded ordinary listing knows the series but not its moved exception
    mid = case.store.find_by_external(feed.cid, external_id='weekly')['id']
    args = bind(case, event_id=mid + '@' + iso_utc(first), minutes_before=60)
    control_key = assert_wire(read(case, **args))['windows'][0]['key']
    before = len(feed.calls)
    feed.instance_page = {'items': [], 'nextPageToken': 'unexpected-second-page'}
    assert read(case, **args)['state'] == 'unavailable' and len(feed.calls) == before + 2
    assert [path.rsplit('/', 1)[-1] for path, _ in feed.calls[before:]] == ['weekly', 'instances']
    feed.instance_page = None
    moved = wire('exception', BASE - timedelta(days=400), recurringEventId='weekly', originalStartTime={'dateTime': iso_utc(first)})
    feed.instances = [moved]
    assert read(case, **args)['state'] == 'unavailable'  # stale local original time cannot start work
    query = feed.calls[-1][1]
    assert query == {'originalStart': iso_utc(first), 'maxResults': 2, 'showDeleted': 'true'}
    assert all('timeMin' not in (params or {}) for _, params in feed.calls[1:])
    feed.instances = [{'id': 'exception', 'status': 'cancelled', 'recurringEventId': 'weekly', 'originalStartTime': moved['originalStartTime']}]
    assert not assert_wire(read(case, **args))['windows']  # omitted cancellation never revives the slot
    latest = wire('exception', first + timedelta(minutes=6), recurringEventId='weekly', originalStartTime=moved['originalStartTime'])
    feed.instances = [latest]
    assert read(case, **args)['state'] == 'unavailable'  # wait for normal cache to catch up
    feed.items = [master, latest]
    feed.token = 're-timed'
    assert feed.sync()['status'] == 'ok'
    result = assert_wire(read(case, **args))['windows'][0]
    assert result['key'] == control_key and result['not_after'] == iso_utc(first + timedelta(minutes=6))
    assert feed.calls[-1][0].endswith('/events/exception')


def test_moved_series_rejects_override_stranded_on_old_anchor(case, monkeypatch):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(days=1)
    master = wire('weekly', first, recurrence=['RRULE:FREQ=WEEKLY;COUNT=5'])
    exception = wire('exception', first + timedelta(hours=2), recurringEventId='weekly', originalStartTime={'dateTime': iso_utc(first)})
    feed.items = [master, exception]
    feed.sync()
    mid = case.store.find_by_external(feed.cid, external_id='weekly')['id']
    args = bind(case, event_id=mid + '@' + iso_utc(first), minutes_before=120)
    assert assert_wire(read(case, **args))['windows'][0]['not_after'] == iso_utc(first + timedelta(hours=2))
    feed.items = [wire('weekly', first + timedelta(days=1), recurrence=master['recurrence']), exception]
    feed.sync()
    assert read(case, **args)['state'] == 'unavailable'


def test_google_pinned_override_checks_changed_master_before_cancellation(case, monkeypatch):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(minutes=20)
    master = wire('weekly', first, recurrence=['RRULE:FREQ=DAILY;COUNT=3'])
    exception = wire('exception', first, recurringEventId='weekly', originalStartTime=master['start'])
    feed.items = [master, exception]
    assert feed.sync()['status'] == 'ok'
    mid = case.store.find_by_external(feed.cid, external_id='weekly')['id']
    exc = case.store.exceptions_for(mid)[0]
    assert exc['external_id'] == 'exception' and not exc['kept_master']
    args = bind(case, event_id=exc['id'], minutes_before=30)
    key = assert_wire(read(case, **args))['windows'][0]['key']
    feed.items = [wire('weekly', first + timedelta(days=1), recurrence=master['recurrence']),
                  {'id': 'exception', 'status': 'cancelled'}]
    before = len(feed.calls)
    reply = read(case, **args)
    assert reply['state'] == 'unavailable' and 'rebind' not in reply and 'waiting for ordinary sync' in reply['reason']
    assert [p.rsplit('/', 1)[-1] for p, _ in feed.calls[before:]] == ['weekly']
    assert read(case, action='lookup', key=key, **args)['status'] == 'unavailable'
    feed.items[0] = master
    assert assert_wire(read(case, **args))['state'] == 'ended'


def test_google_open_virtual_dates_share_one_master_read_and_wait_after_a_whole_move(case, monkeypatch):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(hours=10)
    second = first + timedelta(days=1)
    master = wire('weekly', first, recurrence=['RRULE:FREQ=DAILY;COUNT=2'])
    feed.items = [master]
    feed.sync()
    mid = case.store.find_by_external(feed.cid, external_id='weekly')['id']
    exact = bind(case, event_id=mid + '@' + iso_utc(second), minutes_before=1800)
    whole = bind(case, series_ids=[mid], minutes_before=1800)
    case.now = first - timedelta(minutes=20)

    def instance(params):
        slot = params['originalStart']
        return [wire('instance-'+slot, datetime.fromisoformat(slot), recurringEventId='weekly', originalStartTime={'dateTime': slot})]

    feed.instances = instance
    start = len(feed.calls)
    first_result = assert_wire(read(case, **whole))['windows']
    assert len(first_result) == 2 and [p.rsplit('/', 1)[-1] for p, _ in feed.calls[start:]] == ['weekly', 'instances', 'instances']
    wanted = assert_wire(read(case, **exact))['windows'][0]
    assert wanted == first_result[1]
    feed.items = [wire('weekly', second, recurrence=master['recurrence'])]
    start = len(feed.calls)
    held = read(case, **exact)
    assert held['state'] == 'unavailable' and 'waiting for ordinary sync' in held['reason']
    assert len(feed.calls) == start + 1  # the new first meeting has the old second's apparent slot
    assert feed.sync()['status'] == 'ok'
    case.now = second - timedelta(minutes=20)
    moved = assert_wire(read(case, **exact))['windows'][0]
    assert moved['key'] == wanted['key'] and moved['not_after'] == iso_utc(second + timedelta(days=1))


@pytest.mark.parametrize('linked', [False, True])
def test_google_received_instance_retains_key_after_attach_and_cancel(case, monkeypatch, linked):
    feed = google(case, monkeypatch)
    start = BASE + timedelta(days=1)
    invite = wire('instance', start + timedelta(hours=2), recurringEventId='series', originalStartTime={'dateTime': iso_utc(start)})
    feed.items = [invite]
    feed.sync()
    row = case.store.find_by_external(feed.cid, external_id='instance')
    assert not row['master_id']
    args = bind(case, event_id=row['id'], minutes_before=30)
    original = assert_wire(read(case, **args))['windows'][0]
    if linked:
        case.store.update_event(row['id'], {'link_group_id': 'own-invitation'})
        event(case, 'copy', start, link_group_id='own-invitation')
    feed.items = [wire('series', start, recurrence=['RRULE:FREQ=WEEKLY;COUNT=5']), invite]
    feed.sync()
    master = case.store.find_by_external(feed.cid, external_id='series')
    assert bool(case.store.get_event(row['id'])['master_id']) is not linked
    assert read(case, **args)['windows'] == [original]
    slot_args = bind(case, event_id=master['id'] + '@' + iso_utc(start), minutes_before=30)
    feed.items = [{'id': 'series', 'status': 'cancelled'}, invite]
    feed.sync()
    assert read(case, **args)['windows'] == [original]
    assert read(case, **slot_args)['rebind'] is True
    feed.items = [{'id': 'instance', 'recurringEventId': 'series', 'status': 'cancelled'}]
    feed.sync()
    assert assert_wire(read(case, **args))['state'] == 'ended'


def test_google_bad_delta_keeps_ordinary_cursor_and_processes_later_tombstone(case, monkeypatch):
    feed = google(case, monkeypatch)
    one, two = [wire(eid, BASE + timedelta(minutes=20)) for eid in ('one', 'two')]
    feed.items = [one, two]
    feed.sync()
    selected = case.store.find_by_external(feed.cid, external_id='one')
    other = case.store.find_by_external(feed.cid, external_id='two')
    feed.items = [{**one, 'start': {'dateTime': 'broken'}}]
    feed.token = 'after-bad'
    assert feed.sync()['parse_errors']
    assert case.store.get_sync_state(feed.cid)['cursor'] == 'after-bad'
    assert read(case, event_id=selected['id'], minutes_before=30)['state'] == 'unavailable'
    feed.items = [one, {'id': 'two', 'status': 'cancelled'}]
    assert feed.sync()['status'] == 'ok' and feed.calls[-1][1]['syncToken'] == 'after-bad'
    assert case.store.get_event(other['id'])['deleted_at']
    assert assert_wire(read(case, event_id=selected['id'], minutes_before=30))['windows']
    assert len([params for _, params in feed.calls if params and 'timeMin' in params]) == 1


def test_google_identityless_cancellation_cannot_cancel_a_named_slot(case, monkeypatch):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(hours=2)
    master = wire('weekly', first, recurrence=['RRULE:FREQ=DAILY;COUNT=3'])
    exception = wire('exception', first + timedelta(minutes=10), recurringEventId='weekly', originalStartTime=master['start'])
    feed.items = [master, exception]
    assert feed.sync()['status'] == 'ok'
    mid = case.store.find_by_external(feed.cid, external_id='weekly')['id']
    override_id = case.store.exceptions_for(mid)[0]['id']
    feed.items = [{'status': 'cancelled', 'recurringEventId': 'weekly', 'originalStartTime': master['start']}]
    adapter = feed.providers.adapter_for(feed.aid)
    rows, _, _, cancelled = adapter.fetch(case.store.get_calendar(feed.cid), cursor=feed.token)
    assert not rows and not cancelled and adapter.parse_errors == ['cancellation has no resource identity']
    assert feed.sync()['parse_errors'] and case.store.get_event(override_id)['status'] == 'confirmed'
    feed.items = [{'id': 'exception', 'status': 'cancelled'}]
    assert feed.sync()['status'] == 'ok' and case.store.get_event(override_id)['status'] == 'cancelled'


def test_google_disconnect_during_provider_read_discards_positive_window(case, monkeypatch):
    feed = google(case, monkeypatch)
    feed.items = [wire('meeting', BASE + timedelta(minutes=20))]
    feed.sync()
    selected = case.store.find_by_external(feed.cid, external_id='meeting')
    guarded = case.confirm

    def disconnect(checks, timing):
        result = guarded(checks, timing)
        case.store.delete_account(feed.aid)
        return result

    case.confirm = disconnect
    assert read(case, event_id=selected['id'], minutes_before=30)['state'] == 'unavailable'


def test_google_large_legacy_cache_does_not_start_a_bootstrap_or_block_selected_work(case, monkeypatch):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(minutes=20)
    meeting = wire('selected', first)
    feed.items = [meeting]
    with case.store.transaction() as view:
        view.set_sync_state(feed.cid, cursor='old-cursor', cursor_kind=worker.GOOGLE_CURSOR_KIND)
        for i in range(320):
            eid = f'older_{i}'
            view.insert_event({'id': eid, 'calendar_id': feed.cid, 'origin': 'external', 'external_id': eid,
                               'start_utc': iso_utc(BASE - timedelta(days=7)), 'end_utc': iso_utc(BASE - timedelta(days=7)),
                               'rrule': 'FREQ=DAILY;COUNT=2', 'tz': 'UTC'})
    feed.sync()
    selected = case.store.find_by_external(feed.cid, external_id='selected')['id']
    assert assert_wire(read(case, event_id=selected, minutes_before=30))['windows']
    assert len(feed.calls) == 2 and feed.calls[0][1]['syncToken'] == 'old-cursor' and feed.calls[1][0].endswith('/events/selected')
    assert case.store.get_event('older_319')['deleted_at'] is None


def test_only_selected_series_and_relevant_overrides_leave_sqlite(case, monkeypatch):
    feed = google(case, monkeypatch)
    first = BASE + timedelta(hours=4)
    master = event(case, 'series', first - timedelta(days=700), calendar_id=feed.cid, external_id='weekly',
                   rrule='FREQ=DAILY', origin='external')
    with case.store.transaction() as tx:
        for i in range(80):
            old = iso_utc(first - timedelta(days=400-i))
            tx.insert_event({'id': f'held-{i}', 'calendar_id': feed.cid, 'start_utc': old, 'end_utc': old,
                             'recurrence_id': old, 'raw_payload': json.dumps({'recurringEventId': 'not-selected'})})
            tx.insert_event({'id': f'override-{i}', 'calendar_id': feed.cid, 'start_utc': old, 'end_utc': old,
                             'recurrence_id': old, 'master_id': master['id']})
            tx.insert_event({'id': f'old-selected-{i}', 'calendar_id': feed.cid, 'start_utc': old, 'end_utc': old,
                             'recurrence_id': old, 'kept_master': master['id'] if i % 2 else '',
                             'raw_payload': json.dumps({'recurringEventId': 'weekly', 'originalStartTime': {'dateTime': old}})})
        held = first + timedelta(days=2)
        tx.insert_event({'id': 'held-selected', 'calendar_id': feed.cid, 'start_utc': iso_utc(held+timedelta(hours=2)),
                         'end_utc': iso_utc(held+timedelta(hours=3)), 'recurrence_id': iso_utc(held), 'tz': 'UTC',
                         'raw_payload': json.dumps({'recurringEventId': 'weekly', 'originalStartTime': {'dateTime': iso_utc(held)}})})
        old_slot, moved_time = iso_utc(first-timedelta(days=300)), iso_utc(first+timedelta(hours=3))
        tx.insert_event({'id': 'held-moved-in', 'calendar_id': feed.cid, 'start_utc': moved_time,
                         'end_utc': iso_utc(first+timedelta(hours=4)), 'recurrence_id': old_slot, 'tz': 'UTC',
                         'kept_master': master['id'], 'raw_payload': json.dumps({'recurringEventId': 'weekly'})})
        skipped = iso_utc(first+timedelta(days=3))
        tx.insert_event({'id': 'held-moved-out', 'calendar_id': feed.cid, 'start_utc': old_slot,
                         'end_utc': old_slot, 'recurrence_id': skipped, 'tz': 'UTC', 'kept_master': master['id'],
                         'raw_payload': json.dumps({'recurringEventId': 'weekly'})})
    far = first - timedelta(days=600)
    enters = event(case, 'enters', first + timedelta(hours=2), calendar_id=feed.cid,
                   master_id=master['id'], recurrence_id=iso_utc(far))
    event(case, 'leaves', first + timedelta(days=600), calendar_id=feed.cid,
          master_id=master['id'], recurrence_id=iso_utc(first + timedelta(days=1)))
    held_seen, overrides_seen = [], []
    load_held, load_overrides = ops.native_instance, Store.exceptions_for

    def native(record):
        held_seen.append(record['id'])
        return load_held(record)

    def overrides(store, *args, **kwargs):
        rows = load_overrides(store, *args, **kwargs)
        overrides_seen.extend(row['id'] for row in rows)
        return rows

    monkeypatch.setattr(ops, 'native_instance', native)
    monkeypatch.setattr(Store, 'exceptions_for', overrides)
    args = bind(case, series_ids=[master['id']], minutes_before=30)
    windows = assert_wire(read(case, **args))['windows']
    effective = {win['not_after'] for win in windows}
    assert enters['start_utc'] in effective and iso_utc(first + timedelta(days=1)) not in effective
    assert iso_utc(held+timedelta(hours=2)) in effective and iso_utc(held) not in effective
    assert 'held-moved-in' in held_seen and iso_utc(first+timedelta(hours=3)) in effective
    assert skipped not in effective
    assert set(held_seen) == {'held-selected', 'held-moved-in', 'held-moved-out'} and set(overrides_seen) == {'enters', 'leaves'}
    assert not feed.calls


def test_google_work_pin_rejects_wrong_host_connection_and_local_rebind(case, monkeypatch):
    gh = work_google.google_host
    key = 'test-user'
    marks = {key: {'account': 'test-host', 'connection_id': 'old-grant'}}
    case.store.set_setting(gh.MOVED, marks)
    aid, cid = f'google:{key}', 'hosted-calendar'
    case.store.upsert_account({'id': aid, 'provider': 'google'})
    case.store.upsert_calendar({'id': cid, 'account_id': aid, 'provider': 'google', 'external_id': 'synthetic'})
    start = BASE + timedelta(minutes=20)
    event(case, 'hosted', start, calendar_id=cid, external_id='hosted', origin='external')
    asked, reads = [], []
    outcome = SimpleNamespace(connection='different-grant', rebind=False)

    def host_open(request, **kwargs):
        assert request.full_url.startswith('http://127.0.0.1:1/')
        if request.full_url.endswith('/identity'):
            assert request.get_method() == 'GET'
            data = {'ok': True, 'sign_in_version': 1}
        else:
            assert request.get_method() == 'POST' and request.full_url.endswith('/sign-in/token')
            asked.append(json.loads(request.data))
            data = {'access_token': 'test-hosted', 'connection_id': outcome.connection,
                    'expires_at': iso_utc(BASE + timedelta(hours=1))}
        return nullcontext(SimpleNamespace(read=lambda: json.dumps(data).encode()))

    def google_get(request, **kwargs):
        assert request.get_method() == 'GET' and request.full_url.endswith('/events/hosted')
        assert request.get_header('Authorization') == 'Bearer test-hosted'
        reads.append('GET')
        if outcome.rebind:
            case.store.set_setting(gh.MOVED, {key: {**marks[key], 'connection_id': 'new-grant'}})
        return nullcontext(SimpleNamespace(status=200, headers={}, read=lambda: json.dumps(wire('hosted', start)).encode()))

    monkeypatch.setenv('HOST_SERVICE_URL', 'http://127.0.0.1:1')
    monkeypatch.setenv('HOST_SERVICE_TOKEN', 'synthetic-skill-token')
    monkeypatch.setattr(providers_google.urllib.request, 'build_opener', lambda *a: SimpleNamespace(open=host_open))
    monkeypatch.setattr(providers_google.urllib.request, 'urlopen', google_get)
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    args = {'event_id': 'hosted', 'minutes_before': 30}
    assert read(case, **args)['state'] == 'unavailable' and not reads
    outcome.connection = 'old-grant'
    result = assert_wire(read(case, **args))
    assert result['windows'][0]['not_after'] == iso_utc(start) and reads == ['GET']
    outcome.rebind = True
    assert read(case, **args)['state'] == 'unavailable' and reads == ['GET', 'GET']
    assert [ask['connection_id'] for ask in asked] == ['old-grant'] * 3
    assert {ask['account'] for ask in asked} == {'test-host'}

    outcome.rebind = False
    case.store.set_setting(gh.MOVED, {key: {'account': 'test-host'}})
    assert read(case, **args)['state'] == 'unavailable' and len(asked) == 3
    ordinary = providers.Providers({}, case.store.state_dir, host=work_google.HostSignIn(), read_only_vault=True).adapter_for(aid)
    assert ordinary.read_current({'id': cid, 'external_id': 'synthetic'}, {'external_id': 'hosted'})['event']['external_id'] == 'hosted'
    assert 'connection_id' not in asked[-1] and reads == ['GET'] * 3


def test_google_work_does_not_create_missing_vault_salt(case):
    from credentials import SALT_FILE, TOKENS_FILE

    path = Path(case.store.state_dir)
    (path / TOKENS_FILE).write_bytes(b'synthetic encrypted file with missing salt')
    resolver = providers.Providers({'CALENDAR_TOKEN_KEY': 'test-secret'}, str(path), read_only_vault=True)
    assert resolver.vault_error and not (path / SALT_FILE).exists()


def test_google_legacy_oauth_refreshes_in_memory_and_rejects_a_rebound_grant(case, monkeypatch):
    from credentials import TOKENS_FILE, save_tokens

    login = 'legacy@example.test'
    aid, cid, phrase = 'google:' + login, 'legacy-calendar', 'synthetic-password'
    entry = {'generation': 'g1', 'email': login, 'access_token': 'test-expired', 'refresh_token': 'test-refresh',
             'expires_at': iso_utc(BASE - timedelta(hours=1))}
    path = Path(case.store.state_dir) / TOKENS_FILE
    save_tokens(case.store.state_dir, phrase, {login: entry})
    before = path.read_bytes()
    case.store.upsert_account({'id': aid, 'provider': 'google', 'login': login})
    case.store.upsert_calendar({'id': cid, 'account_id': aid, 'provider': 'google', 'external_id': 'synthetic'})
    start = BASE + timedelta(minutes=20)
    event(case, 'legacy', start, calendar_id=cid, external_id='legacy', origin='external')
    refreshes, reads = [], []
    def refresh(payload):
        refreshes.append(payload['grant_type'])
        return {'access_token': 'test-refreshed', 'expires_in': 3600}
    def get(request, **kwargs):
        assert request.get_method() == 'GET' and request.full_url.endswith('/events/legacy')
        assert request.get_header('Authorization') == 'Bearer test-refreshed'
        reads.append('GET')
        if len(reads) == 2:
            save_tokens(case.store.state_dir, phrase, {login: {**entry, 'generation': 'g2'}})
        return nullcontext(SimpleNamespace(status=200, headers={}, read=lambda: json.dumps(wire('legacy', start)).encode()))
    monkeypatch.setattr(work_google, 'HostSignIn', lambda: SimpleNamespace(state=lambda: work_google.google_host.ABSENT))
    monkeypatch.setattr(providers_google, '_token_request', refresh)
    monkeypatch.setattr(providers_google.urllib.request, 'urlopen', get)
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {
        'CALENDAR_TOKEN_KEY': phrase, 'GOOGLE_OAUTH_CLIENT_ID': 'test-client'})
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    args = {'event_id': 'legacy', 'minutes_before': 30}
    assert assert_wire(read(case, **args))['windows']
    assert path.read_bytes() == before and refreshes == ['refresh_token']
    assert read(case, **args)['state'] == 'unavailable' and reads == ['GET', 'GET']


def test_google_pagination_preserves_rows_and_missing_final_token_recovers(case, monkeypatch):
    feed = google(case, monkeypatch)
    recipients = [wire(eid, BASE + timedelta(hours=2)) for eid in ('page_one', 'page_two', 'page_three')]
    def pages(params):
        page = params.get('pageToken')
        if page is None:
            return {'items': recipients[:1], 'nextPageToken': 'page-two'}
        if page == 'page-two':
            return {'items': recipients[1:2], 'nextPageToken': 'page-three'}
        assert page == 'page-three'
        return {'items': recipients[2:], 'nextSyncToken': feed.token}
    feed.listing = pages
    assert feed.sync()['status'] == 'ok'
    assert [params['pageToken'] for _, params in feed.calls] == [None, 'page-two', 'page-three']
    assert {row['external_id'] for row in case.store.window(BASE, BASE + timedelta(days=1), [feed.cid])} == {'page_one', 'page_two', 'page_three'}
    assert case.store.get_sync_state(feed.cid)['cursor'] == 'test-next'
    feed.token = None
    recipients[1] = wire('page_two', BASE + timedelta(hours=3))
    assert feed.sync()['parse_errors'] and not case.store.get_sync_state(feed.cid)['cursor']
    assert case.store.find_by_external(feed.cid, external_id='page_two')['start_utc'] == iso_utc(BASE + timedelta(hours=3))
    feed.token = 'fresh-token'
    assert feed.sync()['status'] == 'ok' and feed.calls[-1][1].get('timeMin')
    assert case.store.get_sync_state(feed.cid)['cursor'] == 'fresh-token'


def test_known_delete_ends_an_external_selection_and_unknown_id_waits(case, monkeypatch):
    feed = google(case, monkeypatch)
    feed.items = [wire('meeting', BASE + timedelta(hours=3))]
    feed.sync()
    row = case.store.find_by_external(feed.cid, external_id='meeting')
    args = bind(case, event_id=row['id'], minutes_before=30)
    intent = case.store.add_intent('delete', feed.aid, feed.cid, row['id'], {})
    assert read(case, **args)['state'] == 'unavailable'
    leased = case.store.lease_intent(intent['id'], 'synthetic')
    assert case.store.acknowledge_write(leased, row, {}, '', delete=True)
    assert assert_wire(read(case, **args))['state'] == 'ended'
    assert read(case, event_id='unknown-id', minutes_before=30)['state'] == 'unavailable'


def caldav(case):
    cid, aid, email = 'test-dav', 'test-caldav', 'owner@example.test'
    case.store.upsert_account({'id': aid, 'provider': 'caldav', 'login': email})
    case.store.upsert_calendar({'id': cid, 'account_id': aid, 'provider': 'caldav', 'href': 'https://calendar.example.test/dav/'})
    requests = []
    row = event(case, 'evt_dav', BASE + timedelta(hours=4), calendar_id=cid, origin='external', etag='etag1',
                href='https://calendar.example.test/dav/selected.ics', uid='selected',
                attendees_json=json.dumps([{'email': email, 'status': 'accepted'}]))
    fake = SimpleNamespace(row=row, ctag='known-version', omit=False, cid=cid)
    adapter = SimpleNamespace(list_calendars=lambda: [{**case.store.get_calendar(cid), 'ctag': fake.ctag}], parse_errors=[])
    adapter.exists = lambda href: requests.append(('HEAD', href)) or True

    def fetch(*args, **kwargs):
        requests.append(('REPORT', cid))
        return ([], '', 'window', []) if fake.omit else ([{**fake.row}], '', 'window', [row['href']])

    adapter.fetch = fetch
    resolver = SimpleNamespace(adapter_for=lambda _: adapter)
    fake.requests = requests
    fake.sync = lambda: worker.sync_account(case.store, resolver, case.store.get_account(aid), UTC)
    return fake


def test_caldav_confirms_virtual_spring_slot_after_owner_zone_change(case, monkeypatch):
    fake = caldav(case)
    href = fake.row['href']
    paris = ZoneInfo('Europe/Paris')
    case.store.set_setting('timezone', 'Europe/Paris')
    wire = '\r\n'.join(['BEGIN:VCALENDAR', 'VERSION:2.0', 'BEGIN:VEVENT', 'UID:selected',
                        'DTSTART:20310323T023000', 'DTEND:20310323T030000', 'RRULE:FREQ=WEEKLY;COUNT=2',
                        'END:VEVENT', 'END:VCALENDAR', ''])
    master, = providers.ics_to_rows(wire, fake.cid, href, 'etag1', paris)
    case.store.update_event(fake.row['id'], master)
    adapter = providers.CalDAVAdapter('owner@example.test', 'synthetic', 'https://calendar.example.test/dav/')
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    gets = []
    monkeypatch.setattr(adapter, 'get', lambda url: (gets.append(url) or wire, 'etag1'))
    monkeypatch.setattr(work_provider, '_caldav_adapter', lambda *_: (adapter, lambda: None))
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    slot = datetime(2031, 3, 30, 1, 30, tzinfo=UTC)
    address = fake.row['id'] + '@' + iso_utc(slot)
    case.now = slot - timedelta(minutes=10)
    exact = bind(case, event_id=address, minutes_before=30)
    full = bind(case, series_ids=[fake.row['id']], minutes_before=30)
    original, = assert_wire(read(case, **exact))['windows']

    case.store.set_setting('timezone', 'UTC')
    case.now += timedelta(hours=1)
    expected = {**original, 'due_at': '2031-03-30T02:00:00+00:00', 'not_after': '2031-03-30T02:30:00+00:00'}
    for args in (exact, full):
        assert assert_wire(read(case, **args))['windows'] == [expected]
        assert read(case, action='lookup', key=expected['key'], **args)['window'] == {**expected, 'event_id': address}
    assert gets == [href] * 5


def test_caldav_preview_stays_ready_for_a_cached_decline_until_exact_confirmation(case, monkeypatch):
    fake = caldav(case)
    href = fake.row['href']
    case.store.update_event(fake.row['id'], {'my_response': 'declined', 'attendees_json': json.dumps([
        {'email': 'owner@example.test', 'status': 'declined'}])})
    adapter = providers.CalDAVAdapter('owner@example.test', 'synthetic', 'https://calendar.example.test/dav/')
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    calls = []
    def get(url):
        calls.append(url)
        return dav_event('selected', BASE + timedelta(hours=4), 'ATTENDEE;PARTSTAT=ACCEPTED:mailto:owner@example.test'), 'etag2'
    monkeypatch.setattr(adapter, 'get', get)
    monkeypatch.setattr(work_provider, '_caldav_adapter', lambda *_: (adapter, lambda: None))
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)

    preview = read(case, action='preview', event_id=fake.row['id'], minutes_before=30)
    assert preview['status'] == 'preview' and preview['state'] == 'ready' and preview['windows'] == []
    args = preview['arguments']
    due = BASE + timedelta(hours=3, minutes=30)
    case.now = due - timedelta(seconds=1)
    before = assert_wire(read(case, **args))
    assert before['state'] == 'ready' and before['windows'] == [] and before['valid_until'] == iso_utc(due)
    assert calls == []
    case.now = due
    after = assert_wire(read(case, **args))
    window, = after['windows']
    assert after['state'] == 'ready' and window['due_at'] == iso_utc(due)
    assert window['not_after'] == iso_utc(BASE + timedelta(hours=4)) and calls == [href]


def test_caldav_admission_uses_exact_read_even_if_the_ctag_is_unchanged(case, monkeypatch):
    fake = caldav(case)
    args = bind(case, event_id=fake.row['id'], minutes_before=240)
    remote = SimpleNamespace(uid='selected', status='ACCEPTED', error=None)
    adapter = providers.CalDAVAdapter('owner@example.test', 'no-password', 'https://calendar.example.test/dav/')
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    def get(href):
        assert href == fake.row['href']
        fake.requests.append(('GET', href))
        if remote.error:
            raise ops.ProviderError(remote.error, 'private external response body')
        text = ('BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n'
                f'UID:{remote.uid}\r\nDTSTART:20310505T120000Z\r\nDTEND:20310505T130000Z\r\n'
                f'ATTENDEE;PARTSTAT={remote.status}:mailto:owner@example.test\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n')
        return text, 'wire-etag'
    monkeypatch.setattr(adapter, 'get', get)
    monkeypatch.setattr(work_provider, '_caldav_adapter', lambda *_: (adapter, lambda: None))
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    fake.sync()
    case.now += timedelta(minutes=3)
    fake.sync()
    assert [verb for verb, _ in fake.requests] == ['REPORT']
    first = read(case, **args)
    assert assert_wire(first)['windows'] and first['observed_at'] == iso_utc(case.now)
    assert [verb for verb, _ in fake.requests] == ['REPORT', 'GET']
    event(case, 'other', BASE + timedelta(hours=4), calendar_id=fake.cid, sync_state='conflict')
    assert read(case, event_id='other', minutes_before=240)['state'] == 'unavailable'
    assert assert_wire(read(case, **args))['windows'] == first['windows']
    case.store.delete_event('other')
    key = first['windows'][0]['key']
    case.store.update_event(fake.row['id'], {'my_response': 'declined', 'attendees_json': json.dumps([
        {'email': 'owner@example.test', 'status': 'declined'}])})
    assert assert_wire(read(case, **args))['windows'] == first['windows']  # phone accepted
    remote.status = 'DECLINED'
    assert assert_wire(read(case, **args))['state'] == 'ended'
    assert read(case, action='lookup', key=key, **args)['status'] == 'not_found'
    for error in ('auth', 'forbidden', 'network', 'not_found'):
        remote.error = error
        assert read(case, action='lookup', key=key, **args)['status'] == 'unavailable'
        assert 'private external' not in json.dumps(read(case, **args))
    remote.error, remote.uid = None, 'replacement'
    assert read(case, **args)['state'] == 'unavailable'
    assert read(case, action='lookup', key=key, **args)['status'] == 'unavailable'
    case.store.update_event(args['event_id'], {'link_group_id': 'following-copy'})
    copy = event(case, 'copy', BASE+timedelta(hours=4), link_group_id='following-copy', is_primary=0)
    case.store.schedule_reminder(args['event_id'], fake.row['start_utc'], 30, iso_utc(BASE + timedelta(hours=3, minutes=30)), 'held-notice')
    case.store.schedule_reminder(args['event_id'], fake.row['start_utc'], 35, iso_utc(BASE + timedelta(hours=3, minutes=25)), 'settled-notice')
    with case.store._conn() as conn:
        conn.execute("UPDATE reminders SET state='sent' WHERE notice_id='settled-notice'")
    fake.ctag = 'replacement'
    fake.row = {**fake.row, 'id': 'ignored-on-import', 'uid': 'replacement', 'external_id': 'replacement', 'etag': 'wire-etag',
                'start_utc': iso_utc(BASE+timedelta(hours=6)), 'end_utc': iso_utc(BASE+timedelta(hours=7))}
    assert fake.sync()['deleted'] == 1
    old = case.store.get_event(args['event_id'])
    new = case.store.find_by_external(fake.cid, external_id='replacement')
    assert old['uid'] == 'selected' and old['deleted_at'] and old['sync_state'] == DAV_REPLACED and new['id'] != old['id']
    ctx = tools.Context(api)
    listed = json.loads(tools.cal_events(ctx, start=iso_utc(BASE), end=iso_utc(BASE+timedelta(days=1)), calendars=[fake.cid]))
    assert [row['id'] for row in listed['events']] == [new['id']]
    assert ops.busy_intervals(ops.expand_window(case.store, BASE, BASE+timedelta(days=1), [fake.cid]))[0] == [
        (BASE+timedelta(hours=6), BASE+timedelta(hours=7))]
    assert not case.store.get_event(copy['id'])['deleted_at']
    with case.store._conn() as conn:
        assert [r[0] for r in conn.execute('SELECT notice_id FROM reminders WHERE event_id=?', (old['id'],))] == ['settled-notice']
    assert read(case, **args)['rebind'] is True


DAV_NS = 'xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav"'


def dav_event(uid, start, *props):
    return '\r\n'.join(['BEGIN:VCALENDAR', 'VERSION:2.0', 'BEGIN:VEVENT', f'UID:{uid}', f'DTSTART:{start:%Y%m%dT%H%M%SZ}',
                       f'DTEND:{start+timedelta(hours=1):%Y%m%dT%H%M%SZ}', *props, 'END:VEVENT', 'END:VCALENDAR', ''])


def dav_report(*rows):
    return '<D:multistatus '+DAV_NS+'>'+''.join(f'<D:response><D:href>{href}</D:href><D:propstat><D:prop>'
        f'<D:getetag>{etag}</D:getetag><C:calendar-data>{escape(text)}</C:calendar-data></D:prop><D:status>HTTP/1.1 200 OK</D:status>'
        '</D:propstat></D:response>' for href, etag, text in rows)+'</D:multistatus>'


@pytest.mark.parametrize('resource_etag', ['series-one', 'series-two'])
def test_caldav_bad_override_keeps_its_cached_resource_and_retries(case, monkeypatch, resource_etag):
    fake = caldav(case)
    collection = case.store.get_calendar(fake.cid)
    href, sibling = '/dav/selected.ics', '/dav/other.ics'
    first = BASE + timedelta(hours=4)
    master = dav_event('selected', first, 'RRULE:FREQ=DAILY;COUNT=2')
    rid = f'RECURRENCE-ID:{first:%Y%m%dT%H%M%SZ}'
    def resource(moved):
        override = dav_event('selected', moved, rid).split('VERSION:2.0\r\n', 1)[1]
        return master.replace('END:VCALENDAR\r\n', override)
    broken = master.replace('END:VCALENDAR', f'BEGIN:VEVENT\r\nUID:selected\r\n{rid}\r\nEND:VEVENT\r\nEND:VCALENDAR')
    draft = SimpleNamespace(ctag='initial', etag='series-one', data=resource(first+timedelta(hours=2)), other=first, reports=0)
    adapter = providers.CalDAVAdapter('owner@example.test', 'synthetic', collection['href'])
    def request(method, url, *a, **kw):
        assert method == 'REPORT' and url == collection['href']
        draft.reports += 1
        return 207, {}, dav_report((href, draft.etag, draft.data),
                                   (sibling, draft.ctag, dav_event('other', draft.other)))
    monkeypatch.setattr(adapter, '_request', request)
    monkeypatch.setattr(adapter, 'list_calendars', lambda: [{**collection, 'ctag': draft.ctag}])
    resolver = SimpleNamespace(adapter_for=lambda _: adapter)
    def sync():
        return worker.sync_account(case.store, resolver, case.store.get_account(collection['account_id']), UTC)
    assert not sync().get('parse_errors') and draft.reports == 1
    cached = case.store.get_event(fake.row['id'])
    override, = case.store.exceptions_for(cached['id'])
    args = bind(case, event_id=cached['id'] + '@' + iso_utc(first), minutes_before=30)
    initial = assert_wire(read(case, **args))['windows'][0]
    assert initial['not_after'] == override['start_utc'] == iso_utc(first + timedelta(hours=2))
    draft.ctag, draft.etag, draft.data, draft.other = 'updated', resource_etag, broken, first + timedelta(hours=1)
    assert sync()['parse_errors'] and draft.reports == 2
    assert case.store.get_event(override['id'])['deleted_at'] is None
    assert case.store.get_event(cached['id']) == cached
    assert case.store.find_by_external(fake.cid, external_id='other')['start_utc'] == iso_utc(draft.other)
    assert case.store.get_sync_state(fake.cid)['cursor'] == ''
    assert assert_wire(read(case, **args))['windows'] == [initial]
    recovered = first + timedelta(hours=3 if resource_etag == 'series-two' else 2)
    draft.data = resource(recovered)  # same collection tag and same resource ETag that arrived in the partial read
    assert not sync().get('parse_errors') and draft.reports == 3
    assert case.store.get_sync_state(fake.cid)['cursor'] == draft.ctag
    repaired, = case.store.exceptions_for(cached['id'])
    assert repaired['id'] == override['id'] and repaired['start_utc'] == iso_utc(recovered)
    assert assert_wire(read(case, **args))['windows'][0]['key'] == initial['key']
    assert not sync().get('parse_errors') and draft.reports == 3


def test_caldav_report_invalid_resource_does_not_acknowledge_new_ctag(case, monkeypatch):
    fixture = caldav(case)
    collection = case.store.get_calendar(fixture.cid)
    adapter = providers.CalDAVAdapter('owner@example.test', 'no-password', 'https://calendar.example.test/dav/')
    fake = SimpleNamespace(ctag='before', partial=False, start=BASE+timedelta(days=1), calls=[])
    def request(method, url, *a, **kw):
        fake.calls.append(method)
        if method == 'HEAD':
            return 200, {}, ''  # Existence cannot tell when the event moved.
        if method == 'GET':
            return 200, {'etag': fake.ctag}, dav_event('selected', fake.start)
        assert method == 'REPORT'
        xml = ('<D:multistatus xmlns:D="DAV:"><D:response><D:href>/dav/selected.ics</D:href>'
               '<D:status>HTTP/1.1 503 Service Unavailable</D:status></D:response></D:multistatus>') if fake.partial else (
               dav_report(('/dav/selected.ics', fake.ctag, dav_event('selected', fake.start))))
        return 207, {}, xml
    monkeypatch.setattr(adapter, '_request', request)
    monkeypatch.setattr(adapter, 'list_calendars', lambda: [{**collection, 'ctag': fake.ctag}])
    resolver = SimpleNamespace(adapter_for=lambda _: adapter)
    account = case.store.get_account(collection['account_id'])
    def sync():
        return worker.sync_account(case.store, resolver, account, UTC)
    assert sync()['status'] == 'ok' and case.store.get_sync_state(fixture.cid)['cursor'] == 'before'
    args = bind(case, event_id=fixture.row['id'], minutes_before=30)
    assert read(case, **args)['windows'][0]['not_after'] == iso_utc(fake.start)
    fake.ctag, fake.partial, fake.start = 'after', True, BASE+timedelta(minutes=20)
    assert sync()['parse_errors'] and case.store.get_sync_state(fixture.cid)['cursor'] == ''
    assert case.store.get_event(fixture.row['id'])['start_utc'] == iso_utc(BASE+timedelta(days=1))
    fake.partial = False
    assert sync()['status'] == 'ok'
    assert case.store.get_event(fixture.row['id'])['start_utc'] == iso_utc(fake.start)
    assert case.store.get_sync_state(fixture.cid)['cursor'] == 'after'
    sync()
    assert fake.calls == ['REPORT', 'REPORT', 'REPORT']
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    monkeypatch.setattr(work_provider, '_caldav_adapter', lambda *_: (adapter, lambda: None))
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    assert assert_wire(read(case, **args))['windows'][0]['not_after'] == iso_utc(fake.start) and fake.calls[-1] == 'GET'


@pytest.mark.parametrize('partial', [False, True])
def test_dav_replacement_and_later_uid_relocation_keep_distinct_identities(case, monkeypatch, partial):
    fake = caldav(case)
    old = fake.row
    cal = case.store.get_calendar(fake.cid)
    first, second = BASE + timedelta(hours=4), BASE + timedelta(hours=6)
    href, moved_href = '/dav/selected.ics', '/dav/relocated.ics'
    adapter = providers.CalDAVAdapter('owner@example.test', 'synthetic', cal['href'])
    stage = SimpleNamespace(first=True, partial=False, relocated=False, incomplete_replacement=False, calls=[])

    def transport(method, url, *a, **kwargs):
        stage.calls.append(method)
        assert method == 'REPORT'
        resources = [(href, 'old', dav_event('selected', first))] if stage.first else [
            (href, '' if stage.incomplete_replacement else 'replacement', dav_event('replacement', second))]
        if stage.relocated:
            resources.append((moved_href, 'relocated', dav_event('selected', first)))
        report = dav_report(*resources)
        if stage.partial:
            report = report.replace('</D:multistatus>', '<D:response><D:href>/dav/elsewhere.ics</D:href>'
                                    '<D:status>HTTP/1.1 503 Service Unavailable</D:status></D:response></D:multistatus>')
        return 207, {}, report

    monkeypatch.setattr(adapter, '_request', transport)
    initial_tag = 'same-tag' if partial else 'before'
    tags = SimpleNamespace(value=initial_tag)
    monkeypatch.setattr(adapter, 'list_calendars', lambda: [{**cal, 'ctag': tags.value}])
    resolver = SimpleNamespace(adapter_for=lambda _: adapter)
    def sync():
        return worker.sync_account(case.store, resolver, case.store.get_account(cal['account_id']), UTC)

    assert sync()['status'] == 'ok'
    case.store.update_event(old['id'], {'link_group_id': 'following-copy'})
    copy = event(case, 'untouched-copy', first, link_group_id='following-copy', is_primary=0)
    case.store.schedule_reminder(old['id'], old['start_utc'], 30, iso_utc(first-timedelta(minutes=30)), 'retired-notice')
    stage.first, stage.partial = False, partial
    tags.value = 'same-tag'
    case.now += timedelta(minutes=1)
    if partial:
        # Ordinary periodically forced REPORT while ctag stays the same.
        case.now += timedelta(days=1)
        case.store.set_sync_state(fake.cid, last_ok_at=iso_utc(case.now-timedelta(days=365)))
        stage.incomplete_replacement = True
        assert sync()['parse_errors'] and not case.store.get_event(old['id'])['deleted_at']
        assert case.store.find_by_external(fake.cid, external_id='replacement') is None
        stage.incomplete_replacement = False
    result = sync()
    assert bool(result.get('parse_errors')) is partial and result['deleted'] == 1
    replacement = case.store.find_by_external(fake.cid, external_id='replacement')
    assert replacement['id'] != old['id'] and case.store.get_event(old['id'])['sync_state'] == DAV_REPLACED
    assert [r['id'] for r in case.store.window(BASE, BASE+timedelta(days=1), [fake.cid])] == [replacement['id']]
    with case.store._conn() as conn:
        assert not conn.execute('SELECT 1 FROM reminders WHERE notice_id=?', ('retired-notice',)).fetchone()
    assert not case.store.get_event(copy['id'])['deleted_at']
    if not partial:
        tags.value = 'relocation'
    else:
        assert case.store.get_sync_state(fake.cid)['cursor'] == ''
        assert sync()['deleted'] == 0 and stage.calls == ['REPORT'] * 4
    stage.partial, stage.relocated = False, True
    assert sync()['status'] == 'ok'
    original = case.store.get_event(old['id'])
    assert original['href'].endswith(moved_href) and not original['deleted_at']
    assert case.store.get_event(replacement['id'])['uid'] == 'replacement'
    before = list(stage.calls)
    assert sync()['status'] == 'ok' and stage.calls == before


@pytest.mark.parametrize('protected', [False, True])
def test_caldav_href_replacement_checks_for_uid_move_and_pending_writes(case, protected):
    fake = caldav(case)
    href = fake.row['href']
    cal = case.store.get_calendar(fake.cid)
    replacement = {**fake.row, 'uid': 'replacement', 'external_id': 'replacement', 'etag': 'new'}
    replacement.pop('id')  # Provider rows carry their wire identity, not a local primary key.
    original = {**fake.row, 'href': href + '.moved', 'etag': 'moved'}
    if protected:
        pending = case.store.add_intent('update', cal['account_id'], fake.cid, fake.row['id'], {})
    rows = [replacement] if protected else [replacement, original]
    adapter = SimpleNamespace(list_calendars=lambda: [{**cal, 'ctag': 'new'}], parse_errors=[],
                              fetch=lambda *a, **kw: (rows, '', 'window', [row['href'] for row in rows]))
    assert worker.sync_account(case.store, SimpleNamespace(adapter_for=lambda _: adapter),
                               case.store.get_account(cal['account_id']), UTC)['deleted'] == 0
    old = case.store.get_event(fake.row['id'])
    assert not old['deleted_at']
    assert old['href'] == (href if protected else original['href'])
    assert case.store.find_by_external(fake.cid, external_id='replacement')['id'] != old['id']
    if protected:
        assert case.store.get_intent(pending['id'])['state'] == 'pending' and case.store.get_sync_state(fake.cid)['cursor'] == ''


@pytest.mark.parametrize('known', [False, 'principal', True])
def test_caldav_non_email_login_uses_discovered_attendee_address_or_holds_ambiguous_decline(case, monkeypatch, known):
    site = 'https://calendar.example.test'
    start = BASE + timedelta(minutes=20)
    remote = SimpleNamespace(props=['ATTENDEE;PARTSTAT=ACCEPTED:MaIlTo:Person@Example.Test'], calls=[])
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    def transport(self, method, url, body=None, headers=None):
        remote.calls.append((method, url))
        if method == 'PROPFIND':
            if url == site + '/dav/':
                properties = '<D:current-user-principal><D:href>/principals/person</D:href></D:current-user-principal>'
            elif url == site + '/principals/person':
                properties = '<C:calendar-home-set><D:href>/home/</D:href></C:calendar-home-set>'
                if known is True:
                    properties += '<C:calendar-user-address-set><D:href>MAILTO:Person@Example.Test</D:href></C:calendar-user-address-set>'
                elif known == 'principal':
                    properties += '<C:calendar-user-address-set><D:href>/principals/person</D:href></C:calendar-user-address-set>'
            else:
                assert url == site + '/home/'
                properties = '<D:resourcetype><C:calendar/></D:resourcetype>'
            assert 'calendar-user-address-set' in body or url.endswith('/home/')
            return 207, {}, f'<D:multistatus {DAV_NS}><D:response><D:href>/home/</D:href><D:propstat><D:prop>{properties}</D:prop>' \
                '</D:propstat></D:response></D:multistatus>'
        ics = dav_event('invited', start, *remote.props)
        if method == 'REPORT':
            return 207, {}, dav_report(('/home/invited.ics', 'wire', ics))
        assert method == 'GET' and url == site + '/home/invited.ics'
        return 200, {'etag': 'wire'}, ics
    monkeypatch.setattr(providers.CalDAVAdapter, '_request', transport)
    ctx = tools.Context(api)
    connected = accounts.connect_caldav(ctx, login='person', password='synthetic', server_url=site+'/dav/')
    assert connected['status'] == 'connected'
    aid, cid = connected['account_id'], connected['calendars'][0]['id']
    assert worker.sync_account(case.store, ctx.providers, case.store.get_account(aid), UTC)['status'] == 'ok'
    row = case.store.find_by_external(cid, external_id='invited')
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    args = bind(case, event_id=row['id'], minutes_before=30)
    assert assert_wire(read(case, **args))['windows']
    remote.props = ['ATTENDEE;PARTSTAT=DECLINED:MaIlTo:Person@Example.Test']
    declined = read(case, **args)
    assert declined['state'] == ('ended' if known is True else 'unavailable')
    remote.props = ['ATTENDEE;PARTSTAT=DECLINED:mailto:another@example.test'] if known is True else []
    assert assert_wire(read(case, **args))['windows']
    optional_lookup = [] if known is True else ['PROPFIND', 'PROPFIND']
    assert [method for method, _ in remote.calls] == ['PROPFIND']*4 + ['REPORT', 'GET', 'GET'] + optional_lookup + ['GET']


def test_caldav_exact_work_read_guards_origin_before_credentials_leave(case, monkeypatch):
    fixture = caldav(case)
    row = {**fixture.row, 'href': 'https://another.example.test/dav/selected.ics'}
    adapter = providers.CalDAVAdapter('owner@example.test', 'no-password', 'https://calendar.example.test/dav/')
    monkeypatch.setattr(providers.urllib.request, 'build_opener', lambda *_: pytest.fail('foreign origin reached CalDAV transport'))
    with pytest.raises(ops.ProviderError, match='configured server origin'):
        work_provider._caldav_rows(adapter, case.store.get_calendar(fixture.cid), row, UTC)


@pytest.mark.parametrize('provider', ['caldav', 'yandex'])
@pytest.mark.parametrize('address_set, other_status', [('known', 'ACCEPTED'), ('known', 'DECLINED'), ('principal', 'DECLINED'), ('denied', 'ACCEPTED')])
def test_existing_caldav_reads_missing_attendee_addresses_only_to_resolve_ambiguity(case, monkeypatch, provider, address_set, other_status):
    from credentials import _mutate_tokens, load_tokens
    from model import calendar_id

    login, member = 'synthetic-login', 'member@example.test'
    site = 'https://calendar.example.test' if provider == 'caldav' else providers.YANDEX_BASE
    server = site + ('/dav/' if provider == 'caldav' else '/')
    home = site + ('/saved-home/' if provider == 'caldav' else f'/calendars/{login}/')
    aid = provider + ':' + login
    settings = {}
    if provider == 'caldav':
        # The 2.1.2 credential entry has home_url but no address set.
        entry = {'provider': provider, 'login': login, 'password': 'synthetic', 'server_url': server, 'home_url': home}
        _mutate_tokens(case.store.state_dir, '', lambda vault: vault.update({aid: entry}) or True)
    else:
        settings['YANDEX_CALDAV_ACCOUNTS'] = json.dumps([{'login': login, 'app_password': 'synthetic'}])
    cid, href = calendar_id(provider, login, 'team'), home + 'team/'
    case.store.upsert_account({'id': aid, 'provider': provider, 'login': login})
    case.store.upsert_calendar({'id': cid, 'provider': provider, 'account_id': aid, 'external_id': 'team', 'href': href})
    first = BASE + timedelta(minutes=20)
    wire_state = SimpleNamespace(attendee=f'ATTENDEE;PARTSTAT=DECLINED:mailto:{member}', calls=[])

    def multistatus(url, prop):
        return (f'<D:multistatus {DAV_NS}><D:response><D:href>{url}</D:href><D:propstat><D:prop>{prop}</D:prop>'
                '<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response></D:multistatus>')

    def transport(adapter, method, url, body=None, headers=None):
        assert adapter.home == home  # discovery cannot retarget an existing connection
        wire_state.calls.append((method, url))
        if method == 'PROPFIND' and headers['Depth'] == '1':
            assert url == home
            return 207, {}, multistatus(href, '<D:resourcetype><C:calendar/></D:resourcetype>')
        if method == 'PROPFIND':
            assert headers['Depth'] == '0' and 'calendar-user-address-set' in body
            if url == server:
                return 207, {}, multistatus(url, '<D:current-user-principal><D:href>/principal/me</D:href></D:current-user-principal>')
            assert url == site + '/principal/me'
            if address_set == 'denied':
                raise ops.ProviderError('forbidden', 'synthetic denial', 403)
            address = f'MAILTO:{member.upper()}' if address_set == 'known' else '/principal/me'
            return 207, {}, multistatus(url, '<C:calendar-home-set><D:href>/other-home/</D:href></C:calendar-home-set>'
                                         f'<C:calendar-user-address-set><D:href>{address}</D:href></C:calendar-user-address-set>')
        ics = dav_event('invitation', first, 'RRULE:FREQ=DAILY;COUNT=2', wire_state.attendee)
        if method == 'REPORT':
            assert url == href
            return 207, {}, dav_report((href+'event.ics', 'v1', ics))
        assert method == 'GET' and url == href + 'event.ics'
        return 200, {'etag': 'v1'}, ics

    monkeypatch.setattr(providers.CalDAVAdapter, '_request', transport)
    resolver = providers.Providers(settings, case.store.state_dir, read_only_vault=True)
    case.now -= timedelta(days=2)
    assert worker.sync_account(case.store, resolver, case.store.get_account(aid), UTC)['status'] == 'ok'
    assert wire_state.calls == [('PROPFIND', home), ('REPORT', href)]
    saved = case.store.find_by_external(cid, external_id='invitation')
    case.store.update_event(saved['id'], {'my_response': 'declined'})
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: settings)
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    args = bind(case, series_ids=[saved['id']], minutes_before=2100)
    assert not assert_wire(read(case, **args))['windows']
    assert len(wire_state.calls) == 2  # no address discovery before the windows open
    case.now = BASE
    wire_state.attendee = f'ATTENDEE;PARTSTAT={other_status}:mailto:other@example.test'
    admitted = read(case, **args)
    assert wire_state.calls[2:] == [('GET', href+'event.ics'), ('PROPFIND', server), ('PROPFIND', site+'/principal/me')]
    if address_set == 'known':
        # The two dates use the same resource and reuse the authenticated address lookup in this read.
        assert len(assert_wire(admitted)['windows']) == 2
        wire_state.attendee = f'ATTENDEE;PARTSTAT=DECLINED:mailto:{member}'
        assert assert_wire(read(case, **args))['windows'] == []
    else:
        assert admitted['state'] == 'unavailable' and 'rebind' not in admitted
    assert case.store.get_event(saved['id'])['my_response'] == 'declined'
    assert case.store.get_calendar(cid)['href'] == href
    if provider == 'caldav':
        assert load_tokens(case.store.state_dir, '', create_key=False) == {aid: entry}


def test_caldav_own_date_attendee_wins_and_removal_restores_series_response(case, monkeypatch):
    fake = caldav(case)
    cal = case.store.get_calendar(fake.cid)
    adapter = providers.CalDAVAdapter('owner@example.test', 'synthetic', cal['href'])
    start = BASE + timedelta(minutes=20)
    wire_state = SimpleNamespace(master='DECLINED', override='ACCEPTED', tag='v1')
    def response(value):
        return f'ATTENDEE;PARTSTAT={value}:mailto:owner@example.test\r\n' if value else ''
    def transport(method, url, *a, **kwargs):
        text = (dav_event('selected', start, 'RRULE:FREQ=DAILY;COUNT=3', response(wire_state.master).strip())
                .removesuffix('END:VCALENDAR\r\n') +
                f'BEGIN:VEVENT\r\nUID:selected\r\nRECURRENCE-ID:{start:%Y%m%dT%H%M%SZ}\r\n'
                f'DTSTART:{start:%Y%m%dT%H%M%SZ}\r\n' + response(wire_state.override) +
                'END:VEVENT\r\nEND:VCALENDAR\r\n')
        if method == 'GET':
            return 200, {'etag': wire_state.tag}, text
        assert method == 'REPORT'
        return 207, {}, dav_report(('/dav/selected.ics', wire_state.tag, text))

    monkeypatch.setattr(adapter, '_request', transport)
    monkeypatch.setattr(adapter, 'list_calendars', lambda: [{**cal, 'ctag': wire_state.tag}])
    monkeypatch.setattr(work_provider, '_caldav_adapter', lambda *_: (adapter, lambda: None))
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    account = case.store.get_account(cal['account_id'])
    resolver = SimpleNamespace(adapter_for=lambda _: adapter)
    def sync():
        assert worker.sync_account(case.store, resolver, account, UTC)['status'] == 'ok'

    sync()
    eid = fake.row['id']
    exc, = case.store.exceptions_for(eid)
    args = bind(case, event_id=exc['id'], minutes_before=30)
    before, = assert_wire(read(case, **args))['windows']
    assert case.store.get_event(eid)['my_response'] == 'declined'
    assert exc['my_response'] == 'accepted'
    wire_state.override, wire_state.tag = '', 'v2'
    assert assert_wire(read(case, **args))['state'] == 'ended'  # canonical answer inherited at exact read
    sync()
    assert case.store.get_event(exc['id'])['my_response'] == ''
    wire_state.master, wire_state.tag = '', 'v3'
    assert assert_wire(read(case, **args))['windows'] == [before]  # full resource has no attendees
    sync()
    assert case.store.get_event(eid)['my_response'] == ''


def test_caldav_whole_ics_report_moves_and_cancels_the_same_occurrence(case, monkeypatch):
    pytest.importorskip('icalendar')
    fixture = caldav(case)
    collection = case.store.get_calendar(fixture.cid)
    adapter = providers.CalDAVAdapter('owner@example.test', 'no-password', 'https://calendar.example.test/dav/')
    start = BASE + timedelta(days=1)
    feed = SimpleNamespace(tag='v1', override='')
    monkeypatch.setattr(adapter, 'list_calendars', lambda: [{**collection, 'ctag': feed.tag}])

    def request(method, href, *args, **kwargs):
        if method == 'HEAD':
            assert href.endswith('selected.ics')
            raise ops.ProviderError('not_found', 'synthetic absence', 404)
        assert method in ('REPORT', 'GET')
        source = ('BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Synthetic fixture//EN\r\n'
                  'BEGIN:VEVENT\r\nUID:weekly\r\nDTSTART:20310506T080000Z\r\nDTEND:20310506T090000Z\r\n'
                  'RRULE:FREQ=WEEKLY;COUNT=3\r\nEND:VEVENT\r\n' + feed.override + 'END:VCALENDAR\r\n')
        if method == 'GET':
            assert href.endswith('weekly.ics')
            return 200, {'etag': feed.tag}, source
        return 207, {}, ('<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav"><D:response>'
                        '<D:href>/dav/weekly.ics</D:href><D:propstat><D:prop><D:getetag>' + feed.tag + '</D:getetag>'
                        '<C:calendar-data><![CDATA[' + source + ']]></C:calendar-data></D:prop>'
                        '<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response></D:multistatus>')

    monkeypatch.setattr(adapter, '_request', request)
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    monkeypatch.setattr(work_provider, '_caldav_adapter', lambda *_: (adapter, lambda: None))
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    def sync():
        return worker.sync_account(case.store, SimpleNamespace(adapter_for=lambda _: adapter),
                                   case.store.get_account(collection['account_id']), UTC)

    assert sync().get('parse_errors') is None
    master = case.store.find_by_external(fixture.cid, external_id='weekly')
    address = master['id'] + '@' + iso_utc(start)
    args = bind(case, event_id=address, minutes_before=30)
    original = assert_wire(read(case, **args))['windows'][0]
    feed.tag = 'v2'
    feed.override = ('BEGIN:VEVENT\r\nUID:weekly\r\nRECURRENCE-ID:20310506T080000Z\r\n'
                     'DTSTART:20310506T140000Z\r\nDTEND:20310506T150000Z\r\nEND:VEVENT\r\n')
    assert sync().get('parse_errors') is None
    moved = assert_wire(read(case, **args))['windows'][0]
    assert moved['key'] == original['key'] and moved['not_after'] == iso_utc(start + timedelta(hours=6))
    override = case.store.exceptions_for(master['id'])[0]
    assert bind(case, event_id=override['id'], minutes_before=30) == args
    assert read(case, action='lookup', key=moved['key'], **args)['window']['event_id'] == override['id']
    feed.tag, override_text = 'undo', feed.override
    feed.override = ''
    assert read(case, action='lookup', key=moved['key'], **args)['status'] == 'unavailable'
    assert sync().get('parse_errors') is None
    assert case.store.get_event(override['id'])['deleted_at']
    assert assert_wire(read(case, **args))['windows'] == [original]
    assert read(case, action='lookup', key=moved['key'], **args)['window']['event_id'] == address
    feed.tag = 'v3'
    feed.override = override_text.replace('END:VEVENT', 'STATUS:CANCELLED\r\nEND:VEVENT')
    assert sync().get('parse_errors') is None
    assert assert_wire(read(case, **args))['state'] == 'ended'


def test_caldav_does_not_use_the_new_first_date_as_the_old_second_date(case, monkeypatch):
    fake = caldav(case)
    cid, href = fake.cid, fake.row['href']
    cal = case.store.get_calendar(cid)
    first = BASE + timedelta(hours=4)
    provider = SimpleNamespace(start=first, tag='before', requests=[])
    adapter = providers.CalDAVAdapter('owner@example.test', 'synthetic', cal['href'])
    monkeypatch.setattr(adapter, 'list_calendars', lambda: [{**cal, 'ctag': provider.tag}])

    def request(method, url, *a, **kw):
        provider.requests.append(method)
        text = dav_event('selected', provider.start, 'RRULE:FREQ=DAILY;COUNT=2')
        if method == 'GET':
            assert url == href
            return 200, {'etag': provider.tag}, text
        assert method == 'REPORT'
        return 207, {}, dav_report((href, provider.tag, text))

    monkeypatch.setattr(adapter, '_request', request)
    monkeypatch.setattr(work_provider, '_caldav_adapter', lambda *_: (adapter, lambda: None))
    resolver = SimpleNamespace(adapter_for=lambda _: adapter)
    api = SimpleNamespace(get_state_dir=lambda: case.store.state_dir, get_settings=lambda _: {})
    case.confirm = lambda checks, timing: work_provider.confirm(api, checks, timing)
    def sync():
        return worker.sync_account(case.store, resolver, case.store.get_account(cal['account_id']), UTC)
    assert sync()['status'] == 'ok'
    second = first + timedelta(days=1)
    address = fake.row['id'] + '@' + iso_utc(second)
    args = bind(case, event_id=address, minutes_before=1800)
    recurring = bind(case, series_ids=[fake.row['id']], minutes_before=1800)
    case.now = first - timedelta(minutes=20)  # both windows are open
    before = len(provider.requests)
    assert len(assert_wire(read(case, **recurring))['windows']) == 2
    assert provider.requests[before:] == ['GET']
    original = assert_wire(read(case, **args))['windows'][0]
    provider.start, provider.tag = second, 'after'
    stale = read(case, **args)
    assert stale['state'] == 'unavailable' and 'waiting for ordinary sync' in stale['reason']
    assert sync()['status'] == 'ok'
    case.now = second - timedelta(minutes=20)
    moved = assert_wire(read(case, **args))['windows'][0]
    assert moved['key'] == original['key'] and moved['not_after'] == iso_utc(second+timedelta(days=1))
