"""Explicit resolution of one physical calendar's pending command.

Inspection names all dependent changes. Network reads precede the local CAS;
resolved intents are history, never successful writes or successful prerequisites.
"""
import hashlib
import json

import ops
import links
from model import CALDAV_PROVIDERS, caldav_partstat, civil_in_basis, event_public, get_tz, new_id, now_utc, parse_stored
from providers import ics_to_rows
from store import EVENT_COLUMNS, Store, moves_occurrence_address

_UNFINISHED = ('pending', 'conflict', 'failed', 'uncertain')
_PROVIDER_FIELDS = ('title', 'description', 'location', 'start_utc', 'end_utc', 'tz', 'time_kind',
                    'all_day', 'rrule', 'rdates', 'exdates', 'recurrence_id', 'status',
                    'organizer', 'attendees_json', 'my_response', 'availability',
                    'external_id', 'href', 'etag', 'raw_payload')


def _payload(intent):
    return json.loads(intent.get('payload_json') or '{}')


def _snapshot(c, event_id):
    found = c.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
    if found is None:
        return None
    row = dict(found)
    selected = [dict(i) for i in c.execute('SELECT * FROM intents WHERE event_id=? ORDER BY rowid', (event_id,))]
    anchor = next((i for i in selected if Store.needs_reconciliation(i)), None)
    if anchor is None:
        anchor = next((i for i in reversed(selected) if i['state'] in _UNFINISHED), None)
    op_id = _payload(anchor).get('op_id') if anchor else None
    all_intents = [dict(i) for i in c.execute('SELECT * FROM intents WHERE calendar_id=? ORDER BY rowid', (row['calendar_id'],))]
    command = [i for i in all_intents if op_id and _payload(i).get('op_id') == op_id]
    included = {i['id'] for i in command}
    while True:
        dependent_ops = {_payload(i).get('op_id') for i in all_intents if i['state'] in _UNFINISHED
                         and (_payload(i).get('after_intent_id') in included
                              or included.intersection(_payload(i).get('prior_intent_ids', [])))}
        extra = [i for i in all_intents if i['id'] not in included and
                 _payload(i).get('op_id') in dependent_ops and _payload(i).get('op_id')]
        if not extra:
            break
        command.extend(extra)
        included.update(i['id'] for i in extra)
    command = [i for i in all_intents if i['id'] in included]
    roots = {row.get('master_id') or row['id']}
    ids = {row['id']}
    for intent in command:
        p = _payload(intent)
        ids.add(intent['event_id'])
        ids.update(p.get('created_ids', []))
        ids.update(move['id'] for move in p.get('kept_date_moves', []))
        roots.add(p.get('family_root_id') or row.get('master_id') or row['id'])
    # Separate split segments are related by this command, not link_group_id.
    marks = ','.join('?' for _ in ids)
    candidate_rows = [dict(r) for r in c.execute(f'SELECT * FROM events WHERE calendar_id=? AND id IN ({marks})',
                                               (row['calendar_id'], *sorted(ids)))]
    roots.update(r['id'] for r in candidate_rows if not r.get('master_id'))
    root_marks = ','.join('?' for _ in roots)
    rows = [dict(r) for r in c.execute(f'SELECT * FROM events WHERE calendar_id=? AND '
            f'(id IN ({marks}) OR master_id IN ({root_marks}) OR id IN ({root_marks})) ORDER BY id',
            (row['calendar_id'], *sorted(ids), *sorted(roots), *sorted(roots)))]
    ids.update(r['id'] for r in rows)
    marks = ','.join('?' for _ in ids)
    intents = [dict(i) for i in c.execute(f'SELECT * FROM intents WHERE calendar_id=? AND event_id IN ({marks}) ORDER BY rowid',
                                        (row['calendar_id'], *sorted(ids)))]
    cal = c.execute('SELECT * FROM calendars WHERE id=?', (row['calendar_id'],)).fetchone()
    return {'event': row, 'calendar': dict(cal) if cal else None, 'rows': rows,
            'intents': intents, 'op_id': op_id, 'command_ids': [i['id'] for i in command]}


def _templates(state):
    unfinished = [i for i in state['intents'] if i['state'] in _UNFINISHED]
    command_ids = set(state['command_ids'])
    if state['calendar'] and state['calendar']['provider'] in CALDAV_PROVIDERS:
        command = [i for i in unfinished if i['id'] in command_ids]
        if _caldav_rekeys(command):
            # The selected address can itself have a separate rejected edit.
            # Settling the rekey and its dependents must keep that edit's receipt.
            return command
    return [i for i in unfinished if i['id'] in command_ids or i['event_id'] == state['event']['id']]


def _meaning(state):
    """Retry clocks do not change a comparison; live leases are checked at commit."""
    if state is None:
        return None
    return {**state,
            'event': {k: v for k, v in state['event'].items() if k != 'updated_at'},
            'rows': [{k: v for k, v in r.items() if k != 'updated_at'} for r in state['rows']],
            'intents': [{**{k: i[k] for k in ('id', 'kind', 'event_id', 'scope', 'payload_json', 'expected_etag', 'state')},
                         'unknown_delivery': bool(Store.unknown_delivery(i))} for i in state['intents']]}


def _read_provider_state(adapter, calendar, row, master, payload):
    address = {**row, 'master_external_id': master.get('external_id') or '',
               'master_href': master.get('href') or '', 'master_etag': master.get('etag') or '',
               'master_tz': master.get('tz') or '', 'master_all_day': master.get('all_day', row.get('all_day'))}
    if not row.get('master_id') and not (row.get('external_id') or row.get('href')):
        identity = getattr(adapter, 'created_identity', None)
        if not callable(identity):
            raise ops.ProviderError('unsupported', 'The original creation has no recoverable provider address')
        address.update(identity(calendar, row))
    try:
        current = adapter.read_current(calendar, address, payload)
    except ops.ProviderError as exc:
        if exc.kind not in ('not_found', 'gone'):
            raise
        return {'event': None, 'etag': '', 'absence_confirmed': True, 'gone': exc.kind == 'gone'}
    if current.get('cancelled') and current['event'] is None and not (row.get('master_id') or row.get('recurrence_id')):
        # Google may return only the ID and the status of a cancelled event. That settles this ID; one date of a series
        # is not settled by it, because its slot would return to the series.
        current['absence_confirmed'] = True
    return current


def _load(ctx, event_id):
    base, occurrence = ops._series_id(str(event_id))
    row = ctx.store.get_event(base)
    if row is None:
        return None, None, {'status': 'not_found'}
    if occurrence:
        master, key = ops.resolve_occurrence(ctx.store, row, occurrence)
        # A series date that is still its own kept record resolves to that record (key '').
        row = next(iter(ctx.store.exceptions_for(master['id'], slots=(key,))), row) if key else master
    # An unpublished segment or moved date can have no independent provider
    # comparison. Follow its durable prerequisites to the actionable conflict.
    queue = [i['id'] for i in ctx.store.intents_for_event(row['id']) if i['state'] in _UNFINISHED]
    visited = set()
    while queue:
        iid = queue.pop()
        if iid in visited:
            continue
        visited.add(iid)
        intent = ctx.store.get_intent(iid)
        if not intent:
            continue
        if Store.needs_reconciliation(intent) and intent['event_id'] != row['id']:
            return _load(ctx, intent['event_id'])
        p = _payload(intent)
        queue.extend(p.get('prior_intent_ids', []))
        if p.get('after_intent_id'):
            queue.append(p['after_intent_id'])
    with ctx.store._conn() as c:
        c.execute('BEGIN')
        state = _snapshot(c, row['id'])
    if state is None:
        return None, None, {'status': 'not_found'}
    templates = _templates(state)
    if state['event'].get('sync_state') != 'conflict' and not any(Store.needs_reconciliation(i) for i in templates):
        return state, None, {'status': 'not_conflicted'}
    # A failed dependent points to the actionable head, not a nonexistent remote segment.
    head = next((i for i in templates if Store.needs_reconciliation(i)), None)
    if head and head['event_id'] != row['id']:
        return _load(ctx, head['event_id'])
    row = state['event']
    affected = {i['event_id'] for i in templates}
    independent = [i for i in state['intents'] if i['state'] in _UNFINISHED and i not in templates]
    body = {'status': 'conflict', 'event_id': row['id'], 'local': event_public(row, ctx.tz, compact=False),
            'delivery_outcome_unknown': any(i['state'] == 'uncertain' or Store.unknown_delivery(i) for i in templates),
            'operations': [{'id': i['id'], 'event_id': i['event_id'], 'kind': i['kind'], 'state': i['state']}
                           for i in templates],
            'affected_events': [event_public(r, ctx.tz, compact=False) for r in state['rows'] if r['id'] in affected and r['id'] != row['id']],
            'preserved_operations': [i['id'] for i in independent],
            'choice_scope': 'Only this calendar copy: local retries the listed dependent command; provider discards its unconfirmed changes, preserving independent earlier edits.'}
    cal = state['calendar']
    adapter = ctx.providers.adapter_for(cal['account_id']) if cal else None
    if adapter is None:
        return state, None, {**body, 'status': 'unavailable', 'message': 'аккаунт не подключён; выбор не применён'}
    try:
        targets, resources = _read_targets(state, adapter, templates)
    except ops.ProviderError as exc:
        return state, None, {**body, 'status': 'unavailable', 'message': exc.message}
    current = {**targets[row['id']], 'targets': targets, 'resources': resources}
    remote = current.get('event')
    if current.get('cancelled') or current.get('gone'):
        body['provider_gone'] = True   # Google said so itself; its 404 also fits a calendar it no longer shows us
    elif remote is None and current.get('absence_confirmed') and ops.meet_may_exist(state['intents'], row):
        body.update(provider_absence='unconfirmed', message=ops.MEET_NOT_SHOWN)
    body['provider'] = event_public(remote, ctx.tz, compact=False) if remote else None
    if (remote is None or not current.get('etag')) and not (
            current.get('absence_confirmed') or current.get('address_unverified') and current.get('etag')):
        return state, current, {**body, 'message': 'у провайдера нет выбранного события или ETag; '
                               'локальное намерение сохранено, пересоздание требует отдельного выбора'}
    body['provider_events'] = {eid: event_public(value['event'], ctx.tz, compact=False) if value['event'] else None
                               for eid, value in targets.items() if eid != row['id']}
    unbound = [eid for eid, value in targets.items() if value.get('address_unverified')]
    if unbound:
        body['unbound_events'] = unbound
        body['message'] = ('Адрес некоторых исключений нельзя подтвердить. Выбор provider уберёт старые привязки; '
                           'после синхронизации открой нужную дату заново.')
    encoded = json.dumps([_meaning(state), current], sort_keys=True, ensure_ascii=False, default=str).encode()
    body['resolution_token'] = hashlib.sha256(encoded).hexdigest()
    return state, current, body


def inspect(ctx, event_id):
    return _load(ctx, event_id)[2]


def _rollback_rows(state):
    """Earliest preimages of the unconfirmed command suffix, not just its head.

    A completed write has changed its target and is not rolled back.
    Later dependent commands may introduce topology their predecessor never saw.
    """
    before, created = {}, set()
    # A CalDAV master write can settle before its exception rekeys. Its
    # preimages of the still-unconfirmed dates were captured before the move;
    # a later dependent edit already sees those dates at their staged slots.
    rekeys = (_caldav_rekeys(_templates(state)) if state['calendar']['provider'] in CALDAV_PROVIDERS else {})
    unconfirmed = {(eid, _payload(intent).get('op_id')) for moves in rekeys.values()
                   for eid, (_, _, intent) in moves.items()}
    for intent in state['intents']:
        if intent['id'] not in state['command_ids']:
            continue
        payload = _payload(intent)
        if intent['state'] in _UNFINISHED:
            for row in payload.get('restore_rows', []):
                before.setdefault(row['id'], row)
            created.update(payload.get('created_ids', []))
        elif intent['state'] == 'done':
            for row in payload.get('restore_rows', []):
                if (row['id'], payload.get('op_id')) in unconfirmed:
                    before.setdefault(row['id'], row)
    return before, created


def _caldav_rekeys(templates):
    moves = {}
    for intent in templates:
        p = _payload(intent)
        desired = p.get('desired') or {}
        master_id, old, new = desired.get('master_id'), p.get('previous_recurrence_id'), desired.get('recurrence_id')
        if master_id and old and new and old != new and not p.get('relocated_from_master'):
            moves.setdefault(master_id, {}).setdefault(intent['event_id'], (old, new, intent))
    return moves


def _caldav_rekey_views(state, adapter, rows, templates):
    """Read each affected VCALENDAR once; its RECURRENCE-ID may still be at the old key."""
    views = {}
    cal = state['calendar']
    for mid, rekeys in _caldav_rekeys(templates).items():
        master = rows[mid]
        current = _read_provider_state(adapter, cal, master, {}, {})
        native = (current['event'] or {}).get('raw_payload') or ''
        slots, collisions = {}, set()
        if native and current['event'].get('uid') == master['uid']:
            gaps = []
            parsed = ics_to_rows(native, cal['id'], master['href'], current['etag'], get_tz(master.get('tz') or ''),
                                 allow_sparse_cancel=True, parse_errors=gaps)
            if gaps:
                raise ops.ProviderError('parse', 'неполный ресурс CalDAV; сравнение переноса недоступно')
            excluded = ops.excluded_slots(civil_in_basis(current['event'], master))
            for item in parsed:
                if item['uid'] == master['uid'] and item.get('recurrence_id'):
                    key = civil_in_basis(item, master)['recurrence_id']
                    if key in excluded:
                        continue  # A stale VEVENT may not resurrect a date removed by EXDATE.
                    if key in slots:
                        collisions.add(key)
                    slots[key] = item
        else:
            current = {**current, 'event': None}
        seen = hashlib.sha256(native.encode('utf-8')).hexdigest() if native else None
        uncertain = {eid: new for eid, (_, new, i) in rekeys.items()
                     if (i['state'] == 'uncertain' or Store.unknown_delivery(i))
                     and (not seen or seen != _payload(i).get('caldav_rekey_input'))}
        views[mid] = current, slots, collisions, rekeys, uncertain
    return views


def _read_targets(state, adapter, templates):
    rows = {r['id']: r for r in state['rows']}
    before, created = _rollback_rows(state)
    anchor = state['event']['id']
    by_event = {}
    for intent in templates:
        by_event.setdefault(intent['event_id'], intent)
    if anchor not in by_event:
        by_event[anchor] = None
    rekey_views = (_caldav_rekey_views(state, adapter, rows, templates)
                   if state['calendar']['provider'] in CALDAV_PROVIDERS else {})
    targets = {}
    for eid, intent in by_event.items():
        row = before.get(eid) or rows[eid]
        mid = row.get('master_id') or ''
        if eid in rekey_views:
            targets[eid] = rekey_views[eid][0]
            continue
        if mid in rekey_views:
            current, slots, collisions, rekeys, uncertain = rekey_views[mid]
            if eid in created:
                # This is a different local row, even if its intended key was occupied at comparison time.
                targets[eid] = {'event': None, 'etag': current['etag'], 'source_master_id': mid,
                                'address_unverified': any(i['event_id'] == eid and i['attempts'] for i in templates)}
                continue
            old = rekeys[eid][0] if eid in rekeys else row.get('recurrence_id')
            ambiguous = (eid in uncertain or old in uncertain.values() or old in collisions
                         or old in {key for other, (key, _, _) in rekeys.items() if eid != other})
            observed = slots.get(old) if not ambiguous else None
            if observed:
                try:
                    response = caldav_partstat(observed, getattr(adapter, 'login', ''), check_unknown=True)
                    if response is not None:
                        observed = {**observed, 'my_response': response}
                except ValueError:
                    pass  # Unresolved attendance does not make the occurrence address ambiguous.
            targets[eid] = {'event': observed, 'etag': current['etag'], 'source_master_id': mid,
                            'verified_slot': old if observed else None,
                            'address_unverified': ambiguous, 'absence_confirmed': observed is None and not ambiguous
                            and (current.get('absence_confirmed') or bool(current.get('etag')))}
            continue
        if eid == anchor:
            row = rows[eid]
            intent = next((i for i in templates if i['event_id'] == eid and Store.needs_reconciliation(i)), None)
            targets[eid] = _read_provider_state(adapter, state['calendar'], row, rows.get(row.get('master_id'), {}),
                                                _payload(intent) if intent else {})
            targets[eid]['source_master_id'] = row.get('master_id') or ''
            continue
        creates = [i for i in state['intents'] if i['event_id'] == eid and i['kind'] == 'create']
        if eid in created and creates and all(i['attempts'] == 0 for i in creates):
            targets[eid] = {'event': None, 'etag': '', 'never_sent': True}
            continue
        master = before.get(row.get('master_id')) or rows.get(row.get('master_id'), {})
        targets[eid] = _read_provider_state(adapter, state['calendar'], row, master, _payload(intent))
        targets[eid]['source_master_id'] = row.get('master_id') or ''
    return targets, {mid: view[0] for mid, view in rekey_views.items()}


def _clones(state, current, templates, new_op):
    ids = {i['id']: new_id('int') for i in templates}
    rekey_ids = {intent['id'] for moves in _caldav_rekeys(templates).values()
                 for _, _, intent in moves.values()} if current['resources'] else set()
    before = _rollback_rows(state)[0] if rekey_ids else {}
    clones = []
    for original in templates:
        payload = {**_payload(original), 'op_id': new_op}
        payload.setdefault('retries', original['id'])   # chosen before or after another command, it keeps its place among them
        payload.pop('caldav_rekey_input', None)  # the new attempt records its own GET before it writes
        eid = original['event_id']
        if original['id'] in rekey_ids and eid in before:
            # The completed master is not cloned. Carry the preimage of the
            # still-unconfirmed date with its own retry, not the staged slot.
            payload['restore_rows'] = [before[eid], *(r for r in payload.get('restore_rows', []) if r['id'] != eid)]
        dependency = payload.get('after_intent_id')
        if dependency in ids:
            payload['after_intent_id'] = ids[dependency]
        payload['prior_intent_ids'] = [ids.get(i, i) for i in payload.get('prior_intent_ids', [])]
        desired = payload.get('desired') or next(r for r in state['rows'] if r['id'] == original['event_id'])
        payload['desired'] = {k: v for k, v in desired.items() if k in EVENT_COLUMNS and k != 'raw_payload'}
        expected = original['expected_etag']
        observed = current['targets'].get(original['event_id'], {})
        # Inspection may read this occurrence at its old series address. A
        # retry targets the staged new resource: its create ACK binds the
        # CalDAV version, and Google resolves the new instance after creation.
        moving = payload.get('relocated_from_master') and (
            observed.get('source_master_id') != desired.get('master_id'))
        if moving:
            expected = ''
            payload.pop('_provider_external_id', None)
        elif observed.get('etag'):
            expected = observed['etag']
            if state['calendar']['provider'] == 'google':
                payload['_provider_external_id'] = (observed.get('event') or {}).get('external_id') or ''
        # A Meet creation whose answer was lost stays unanswered under its new ID until Google accepts or shows that event.
        unknown = ({'delivery': 'unknown', 'delivery_error': '', **Store.unknown_delivery(original)}
                   if original['kind'] == 'create' and payload.get('google_meet')
                   and (original['state'] == 'uncertain' or Store.unknown_delivery(original)) else {})
        ts = now_utc().isoformat(timespec='microseconds')
        clones.append({**original, 'id': ids[original['id']], 'payload_json': json.dumps(payload),
                       'expected_etag': expected, 'state': 'pending', 'attempts': 0,
                       'lease_until': None, 'lease_owner': '', 'result_json': json.dumps(unknown),
                       'created_at': ts, 'updated_at': ts, 'next_attempt_at': ts})
    return clones


def _accept_provider(local, state, current, templates):
    row = state['event']
    affected = {i['event_id'] for i in templates}
    retired = {i['id'] for i in templates}
    independent = {i['event_id'] for i in state['intents'] if i['state'] in _UNFINISHED and i['id'] not in retired}
    before_rows, created = _rollback_rows(state)
    # The resource ETag belongs to the master even when only an exception was disputed.
    # Do not rebase unrelated queued work or replace a master's independent local edits.
    for mid, resource in current['resources'].items():
        if mid not in affected and mid not in independent and resource['event'] and resource['etag']:
            master = local.get_event(mid)
            observed = civil_in_basis(resource['event'], master)
            fields = _PROVIDER_FIELDS
            if master['etag'] == resource['etag'] and master['sync_state'] == 'synced' and not master['deleted_at']:
                # Like ordinary sync, equal-version observations enrich the cache, not the accepted master.
                fields = ('raw_payload', 'status', 'time_kind', 'href', 'external_id', 'attendees_json', 'my_response')
                if not master['tz'] and observed.get('time_kind') != master['time_kind']:
                    fields += ('tz',)
            elif master['origin'] != 'external':
                fields = tuple(k for k in fields if k != 'availability')
            local.update_event(mid, {k: observed[k] for k in fields if k in observed})
    local.restore_kept_date_moves(move for i in reversed(templates) for move in reversed(_payload(i).get('kept_date_moves', [])))
    restore = list(before_rows.values())
    for before in restore:
        if before['id'] in affected:
            local.update_event(before['id'], {k: v for k, v in before.items() if k != 'id'})
    # Retain history but withdraw a segment whose prerequisite never succeeded.
    # A possibly sent create is never inferred absent from an empty identity.
    for eid in created:
        if eid not in affected or eid == row['id']:
            continue
        creates = [i for i in state['intents'] if i['event_id'] == eid and i['kind'] == 'create']
        existing = local.get_event(eid)
        never_sent = creates and all(i['attempts'] == 0 for i in creates)
        if existing and never_sent and eid not in independent:
            local.delete_event(eid)
            local.drop_reminders_for(eid)
    for eid in affected:
        target = current['targets'][eid]
        observed = target['event']
        if eid in independent:
            # The restored preimage keeps local edits. The shared-resource
            # snapshot separately establishes whether this ID still has a slot.
            if target.get('source_master_id') in current['resources']:
                if observed is None:
                    local.delete_event(eid)
                else:
                    identity = {k: observed[k] for k in ('external_id', 'href', 'etag')}
                    local.update_event(eid, {**identity, 'recurrence_id': target['verified_slot']})
            else:
                local.update_event(eid, {'sync_state': 'pending'})
        else:
            if observed is None:
                local.delete_event(eid)
            else:
                previous = before_rows.get(eid) or next(r for r in state['rows'] if r['id'] == eid)
                master_id = target.get('source_master_id') or previous.get('master_id')
                slot_basis = (before_rows.get(master_id) or next((r for r in state['rows'] if r['id'] == master_id), {})) if master_id else previous
                observed = civil_in_basis(observed, previous, recurrence_basis=slot_basis)
                fields = {k: observed[k] for k in _PROVIDER_FIELDS if k in observed}
                if master_id in current['resources'] and previous['origin'] != 'external':
                    fields.pop('availability', None)  # TRANSP does not represent local soft availability.
                fields.update(sync_state='synced', deleted_at=None)
                local.update_event(eid, fields)
                current_row = local.get_event(eid)
                master = local.get_event(current_row.get('master_id')) if current_row.get('master_id') else current_row
                if master and master.get('link_group_id') and not links.source_is(local, master) and (current_row.get('link_state') == links.DIVERGED or links.changed(previous, observed, provider_observation=True)):
                    local.update_event(master['id'], {'link_state': links.DIVERGED})
                    local.update_event(eid, {'link_state': links.DIVERGED})
        local.drop_reminders_for(eid)
    local.set_sync_state(row['calendar_id'], cursor='')


def resolve(ctx, event_id, choice, token):
    if choice not in ('local', 'provider'):
        return {'status': 'error', 'message': 'resolution: local | provider'}
    state, current, body = _load(ctx, event_id)
    if not token or body.get('resolution_token') != token:
        return {**body, 'snapshot_changed': True, 'message': 'снимок изменился или недоступен; покажи обе версии заново'}
    row = state['event']
    templates = _templates(state)
    if choice == 'local' and state['calendar']['provider'] in CALDAV_PROVIDERS and (
            any(t.get('address_unverified') for t in current['targets'].values()) or any(
                (i['state'] == 'uncertain' or Store.unknown_delivery(i)) and moves_occurrence_address(_payload(i))
                for i in templates)):
        return {**body, 'message': 'Неизвестно, по какому адресу осталось исключение CalDAV; перенос нельзя повторить. '
                                  'Сверь версию провайдера перед новым изменением.'}
    cancelled_slot = current.get('excluded_occurrence') or (row.get('master_id') and current.get('cancelled'))
    restoring = cancelled_slot and any(
        i['kind'] == 'update' and i['event_id'] == row['id'] and i['state'] == 'conflict'
        and _payload(i).get('restore_kept_slot') and (_payload(i).get('changes') or {}).get('status') in ('confirmed', 'tentative')
        for i in templates)
    if choice == 'local' and (not templates or (((current['event'] or {}).get('status') == 'cancelled' or current.get('cancelled')) and not restoring)
                              or any(i['kind'] == 'create' and i['event_id'] == row['id'] and i['state'] != 'uncertain' for i in templates)
                              or current['event'] is None and not any(i['kind'] == 'create' and i['state'] == 'uncertain' for i in templates)):
        return {**body, 'message': 'нет однозначной прежней операции для повтора; можно выбрать provider и задать новое изменение'}
    if choice == 'local' and not state['calendar'].get('writable', True):
        return {**body, 'status': 'error', 'message': 'календарь только для чтения'}
    new_op = new_id('op')
    clones = _clones(state, current, templates, new_op) if choice == 'local' else []
    changed = False
    with ctx.store.transaction() as local:
        with local._conn() as c:
            fresh = _snapshot(c, row['id'])
            changed = _meaning(fresh) != _meaning(state)
            if not changed:
                if any(parse_stored(i.get('lease_until')) and parse_stored(i['lease_until']) > now_utc()
                       for i in fresh['intents']):
                    return {**body, 'status': 'busy', 'message': 'операция этой серии ещё выполняется; дождись её исхода'}
                for i in templates:
                    local.settle_intent(i['id'], 'resolved', {'resolution': choice, 'superseded_by': new_op,
                                         **({'absence': 'unconfirmed'} if choice == 'provider' and body.get('provider_absence') else {}),
                                         'previous': json.loads(i.get('result_json') or '{}')})
                if choice == 'provider':
                    _accept_provider(local, state, current, templates)
                if clones:
                    for clone in clones:
                        columns = list(clone)
                        c.execute('INSERT INTO intents (' + ','.join(columns) + ') VALUES (' +
                                  ','.join('?' for _ in columns) + ')', tuple(clone[k] for k in columns))
                        local.update_event(clone['event_id'], {'sync_state': 'pending_delete' if clone['kind'] == 'delete' else 'pending'})
                    local.update_event(row['id'], {'raw_payload': (current['event'] or {}).get('raw_payload') or ''})
    if changed:
        return {**inspect(ctx, event_id), 'snapshot_changed': True, 'message': 'локальный снимок изменился; выбор не применён'}
    return {'status': 'pending' if clones else 'resolved', 'event_id': row['id'], 'resolution': choice,
            'queued': [i['id'] for i in clones], 'affected_events': sorted({i['event_id'] for i in templates}),
            **({'unbound_events': body['unbound_events']} if choice == 'provider' and body.get('unbound_events') else {}),
            'message': 'перечисленные изменения поставлены заново; запись ещё не подтверждена' if clones else
                       'принята версия провайдера; зависимые неподтверждённые изменения этой копии отменены' +
                       ('. После синхронизации открой нужную дату заново.' if body.get('unbound_events') else '')}
