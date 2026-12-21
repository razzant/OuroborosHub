"""One Google instance ID, one stored meeting, across Google's "this and following" split.

Google ends series A and starts series B; an instance ID of A past the cut becomes an instance of B. Calendar 2.2.0
imported it under B and kept A's copy, which A, now ending earlier, still listed outside its range. The companion
settles a fresh split from its feed and heals such copies later from exact reads, by one rule: the instance ID belongs
where Google now puts it. A copy elsewhere leaves only once Google's word on the instance is exact, the instance's
current copy stands proven, and the copy's own series no longer generates that date or leaves in the same read; until
then the copies at the same hour share the date's delivered notices. A confirmed cancellation leaves no live copy, and
the series Google names keeps that date cancelled, or a record of the cancellation waits for that series. Separately
received records of one instance become one, the oldest (the one whose cancellation the owner confirmed, if any): it
keeps its ID, settings and cal_work key and only moves; the other copies under the series it joins make room. The
owner's latest own choice of each setting goes with the date. An instance that cannot settle yet for a reason that can
pass settles in a later pass: a confirmed cancellation from its stored word, any other from a few exact reads. Repair
sends nothing to Google. Only a record joining a linked series in the feed reaches that series' copies, as any received
date does there; a copy that would need more stays, with a gap in the sync report.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import links
import ops
import reminders as rem
from model import (AVAIL_FREE, AVAIL_SOFT, PROVIDER_LOCAL, civil_in_basis, has_recurrence, instance_slot, iso_utc,
                   native_instance, now_utc, own_reminders, parse_stored)
from store import Store

# Exact reads per Google calendar and pass, for stored copies of one instance that disagree about its series while
# the delta says nothing about it. They rotate, so an instance that keeps failing does not hold back the others.
TWIN_READS = 5
# Exact reads of an instance a pass left waiting (Read.gap); after them only Google's next word on it settles it.
TWIN_RETRIES = 3
# Read failures that end this pass's reads: an outage or a lost access says nothing about any instance.
_OUTAGE = ('network', 'server', 'auth', 'forbidden', 'uncertain', 'retry')
# Per-calendar instance hints: a confirmed cancellation or pending exact reads, or a reason to wait for new evidence.
_WAITING = 'google_twin_waiting:'
# The owner's own settings of a date, which go with it to the copy that stays, and their names in an owner command.
_CHOICES = {'visibility': 'visibility', 'reminders_json': 'reminders', 'availability': 'availability'}


class Read:
    """One Google sync pass as the settling sees it.

    ``basis``: stored rows before the network read; ``protected``: series whose delivered version the feed did not
    apply; ``retiring``: Google IDs the feed cancels; ``gaps``: the pass's report. ``apply_held`` is the companion's
    own way to apply an observation to a received date. ``copy_commands``: this feed's commands per linked copy,
    checked against the copy as this pass read it and staged after the feed. ``waiting``: instances this pass leaves
    for a later one.
    """

    def __init__(self, cal, rows, basis, protected, retiring, gaps, *, apply_held, copy_commands=None):
        self.cal, self.basis, self.protected, self.retiring, self.gaps = cal, basis, protected, retiring, gaps
        self.apply_held = apply_held
        self.copy_commands = {} if copy_commands is None else copy_commands
        self.waiting = set()
        self.skips = {}   # why another exact read would not resolve the current split
        self._original = {}   # only rows changed by the current savepoint
        # (old record, the copies that made room for it): carry notices and choices once the feed applied its version.
        self.joined = []
        # Google series ID → the version this feed delivered.
        self.fed = {r['external_id']: r.get('etag') or '' for r in rows if r.get('external_id') and not r.get('recurrence_id')}
        self.before = {}   # Google instance ID → its stored copies before this read
        for old in basis.values():
            if old['calendar_id'] == cal['id'] and old['external_id'] and old['recurrence_id'] and not old['deleted_at']:
                self.before.setdefault(old['external_id'], []).append(old)

    def refresh(self, store, key):
        self._original.setdefault(key, self.basis[key])
        self.basis[key] = store.get_event(key)

    def crossed(self, eid, parent):
        """A copy disagreed with Google's series, or separately stored copies still compete for this date."""
        copies = self.before.get(eid, ())
        return _split_copies(copies) or any((self.basis.get(home) or {}).get('external_id') != parent
                                           for c in copies if (home := _copy_home(c)))

    def as_read(self, row):
        """The stored row is the one this pass decided on: unchanged since the read began, or a series it delivered."""
        if not row or row['id'] in self.protected:
            return False
        if not row['recurrence_id'] and row['etag'] and self.fed.get(row['external_id']) == row['etag']:
            return True
        return row['id'] in self.basis and Store._same_observation(row, self.basis[row['id']])

    def leaving(self, series):
        """The stored series leaves in this read (Google cancels it here) or is gone already."""
        return not series or bool(series.get('deleted_at')) or (series.get('external_id') or '') in self.retiring

    def gap(self, eid, text, lasting=False):
        """An instance stays as it is, for the report. Unless the reason is ``lasting`` (a copy that is the owner's own
        or has copies in other calendars), the instance waits for a later pass (``settle``)."""
        self.gaps.append('Google instance ' + eid + ': ' + text)
        if not lasting:
            self.waiting.add(eid)


def rebind(store, row, target, seen):
    """Prepare a split before ordinary import: True imports as usual, False means the incoming address is not safe to
    apply, and a stored row is the received record the observation applies to where it stands."""
    eid = row['external_id']
    if not seen.crossed(eid, row.get('master_external_id') or ''):
        return True
    if not _exact_instance(row) or (row['status'] != 'cancelled' and not row.get('etag')):
        seen.gap(eid, 'incomplete split address or version; waiting for a complete observation.')
        return False
    if target is not None and not target['deleted_at']:
        # The ordinary worker looks up by slot before ID. A different event already there must not be overwritten.
        if _claims(store, target, instance_slot(row, target)) - {c['id'] for c in seen.before[eid]}:
            seen.gap(eid, 'another event owns the target slot; both records stay unchanged.')
            return False
        joined = _isolated(store, seen, eid, _rebind_received, store, row, target, seen)
        if joined:
            return joined   # apply the observation before projecting into the new series' linked calendars
    elif any(_received_copy(c) and c['master_id'] for c in seen.before[eid]):
        # The new series may arrive a pass later. A second independent record would lose the old watch.
        held = _isolated(store, seen, eid, _hold_received, store, row, seen)
        return False if held is None else held
    return True


def _hold_received(store, row, seen):
    """The received record of an instance whose new series is not stored. It leaves its old series once that leaves or
    no longer generates the date (True: the ordinary import finds it by ID). Otherwise, and while the owner's open card
    holds it, it takes the observation where it stands, so the instance's current series stays recorded for a later
    exact read; that record is returned."""
    eid = row['external_id']
    records = [c for c in _instance_copies(store, seen.cal['id'], eid) if _received_copy(c)]
    if len(records) != 1:
        seen.gap(eid, 'has several separately received records; this observation waits for a later one.')
        return False
    record = records[0]
    if not record['master_id']:
        return True   # the ordinary import updates its only received record in place
    if _drafted(store, record):
        seen.gap(eid, 'record ' + record['id'] + ' holds the owner\'s open card; it stays with its series for now.')
        return record
    old = store.get_event(record['master_id'])
    if (old is None or not _clean(store, seen, record, old) or _linked(store, record, old)
            or (not seen.leaving(old) and _generates(old, record['recurrence_id']) is not False)):
        return record
    if not ops.detach_kept_date(store, record):
        return record
    remember_slot(store, record, old['id'])
    store.update_event(record['id'], {'kept_master': '', 'raw_payload': _native_parent(record, row),
                                      'recurrence_id': row['recurrence_id']})
    seen.refresh(store, record['id'])
    return True


def settle(store, rows, reads, seen):
    """After the feed: settle the instances whose copies stood in another series than Google names, from this feed's
    last word on each (a sparse cancellation included), then from exact reads (``exact_reads``) of instances the feed
    did not carry, then from Google's confirmed cancellation that an earlier pass could not settle yet. Last, the
    instances this pass leaves waiting are kept for a later pass (``_remember_waiting``)."""
    for before, room in seen.joined:
        record = store.get_event(before['id'])
        if record is not None and not record['deleted_at']:
            _isolated(store, seen, record['external_id'], _carry_join, store, seen, before, room, record)
    key = _WAITING + seen.cal['id']
    stored = store.get_setting(key) or {}
    waiting = dict(stored) if isinstance(stored, dict) else {}
    words = {row['external_id']: row for row in rows if row.get('recurrence_id') and row.get('external_id')}
    latest = {row['external_id']: row for row in rows
              if row.get('recurrence_id') and row.get('external_id') and row.get('master_external_id')}
    for eid, row in latest.items():
        if seen.crossed(eid, row['master_external_id']):
            _isolated(store, seen, eid, _settle_twins, store, row, seen)
    for eid in sorted(seen.retiring - set(latest)):
        # A sparse cancellation names neither series nor slot, and the feed applies it to one copy at most.
        if _split_copies(seen.before.get(eid, ())):
            bare = {'external_id': eid, 'status': 'cancelled', 'master_external_id': '', 'recurrence_id': '',
                    'etag': '', 'raw_payload': ''}
            words[eid] = bare
            _isolated(store, seen, eid, _settle_twins, store, bare, seen)
    for eid, row in (reads or {}).items():
        if eid not in latest and eid not in seen.retiring:
            words[eid] = row
            _isolated(store, seen, eid, _settle_read, store, row, seen)
    for eid in sorted(waiting):
        row = waiting[eid].get('row') if isinstance(waiting[eid], dict) else None
        if isinstance(row, dict) and eid not in words and eid not in seen.retiring:
            words[eid] = row   # nothing newer came from Google: its cancellation still holds
            _isolated(store, seen, eid, _settle_twins, store, row, seen)
    _remember_waiting(store, seen, key, waiting, words)


def _remember_waiting(store, seen, key, waiting, words):
    """Keep each instance this pass left waiting: a confirmed cancellation with its word, to settle again with no read,
    any other for an exact read (``exact_reads``, at most TWIN_RETRIES of them). Forget an instance this pass settled or
    Google spoke on anew, one read often enough, and one with no stored copy left."""
    covered = seen.fed.keys() | seen.retiring
    kept = {eid: entry for eid, entry in waiting.items()
            if eid not in words and eid not in seen.waiting and isinstance(entry, dict)
            and (entry.get('row') is not None or _tries(entry) < TWIN_RETRIES)
            and ('row' in entry or _same_read_blocker(store, seen.basis, seen.before.get(eid, ()), entry, covered))}
    for eid in seen.waiting:
        word, entry = words.get(eid) or {}, waiting.get(eid)
        if word.get('status') == 'cancelled' and (not word.get('master_external_id') or _exact_instance(word)):
            kept[eid] = {'row': {k: v for k, v in word.items() if not k.startswith('_')
                                 and isinstance(v, (str, int, float, bool, type(None)))}, 'tries': 0}
        else:
            tries = _tries(entry) if isinstance(entry, dict) and entry.get('row') is None else 0
            if tries < TWIN_RETRIES:
                kept[eid] = {'row': None, 'tries': tries}
    for eid, hint in seen.skips.items():
        if eid not in seen.waiting:
            kept[eid] = hint
    kept = {eid: entry for eid, entry in kept.items() if _instance_copies(store, seen.cal['id'], eid)}
    if kept != waiting:
        if kept:
            store.set_setting(key, kept)
        else:
            store.delete_setting(key)


def _tries(entry):
    tries = entry.get('tries') if isinstance(entry, dict) else 0
    return tries if isinstance(tries, int) else 0


def _series_mentioned(basis, copies, hint, covered):
    return hint.get('parent') in covered or any(
        (basis.get(_copy_home(c)) or {}).get('external_id') in covered or native_instance(c)[0] in covered for c in copies)


def _same_read_blocker(view, basis, copies, hint, covered):
    """A feed word on the instance or a related series, a changed row, or unlinking can make an exact read useful again."""
    if not isinstance(hint, dict) or 'row' in hint or _series_mentioned(basis, copies, hint, covered):
        return False
    current = hint.get('current')
    if current and any(c['id'] == current for c in copies):
        return all(_unmovable(view, c, basis.get(_copy_home(c))) for c in copies if c['id'] != current)
    if linked := hint.get('linked_record'):
        return any(c['id'] == linked and not c['master_id'] and _linked(view, c, None) for c in copies)
    return (all(not _received_copy(c) for c in copies)
            and any(c['id'] == hint.get('slot_owner') and c['updated_at'] == hint.get('stamp')
                    and (basis.get(_copy_home(c)) or {}).get('updated_at') == hint.get('series_stamp') for c in copies))


def exact_reads(store, adapter, cal, basis, covered, limit=TWIN_READS):
    """Exact reads of instances whose stored copies disagree about their series while this feed is silent about them,
    and of instances an earlier pass left waiting for one (``settle``).

    Network only, before the feed transaction; at most ``limit`` reads per pass, continuing after the instance the
    previous pass read last, answered or not. The instances are chosen on one read snapshot, closed before the first
    request, and the choice stops once ``limit`` are found. One ID's 404, 410 or unreadable answer proves nothing; an
    outage or a lost access ends the reads. Neither touches the sync token.
    """
    read = getattr(adapter, 'read_current', None)
    if not callable(read):
        return {}
    groups, series_by_ext = {}, {}
    for row in basis.values():
        if row['calendar_id'] != cal['id'] or row['deleted_at'] or not row['external_id']:
            continue
        if row['recurrence_id']:
            if row['external_id'] not in covered:
                groups.setdefault(row['external_id'], []).append(row)
        elif has_recurrence(row):
            series_by_ext[row['external_id']] = row
    if not groups:
        return {}
    mark, key = 'google_twin_reads:' + cal['id'], _WAITING + cal['id']
    wanted, due = [], set()
    with store.read_snapshot() as view:
        last = str(view.get_setting(mark) or '')
        waiting = view.get_setting(key) or {}
        if isinstance(waiting, dict):
            due = {eid for eid, entry in waiting.items()
                   if isinstance(entry, dict) and 'row' in entry and entry['row'] is None and _tries(entry) < TWIN_RETRIES}
        ordered = sorted(groups)
        for eid in [e for e in ordered if e > last] + [e for e in ordered if e <= last]:
            if len(wanted) == limit:
                break
            entry = waiting.get(eid) if isinstance(waiting, dict) else None
            if _same_read_blocker(view, basis, groups[eid], entry, covered):
                continue
            word = entry.get('row') if isinstance(entry, dict) else None
            if (isinstance(word, dict) and word.get('status') == 'cancelled'
                    and not _series_mentioned(basis, groups[eid], {'parent': word.get('master_external_id')}, covered)
                    and any(_drafted(view, copy) for copy in groups[eid])):
                continue   # the confirmed cancellation still waits on this card; a newer feed word is never skipped
            if ((eid in due and _free(view, basis, groups[eid]))
                    or _needs_read(view, basis, groups[eid], series_by_ext, covered)):
                wanted.append(eid)
    evidence, done, answered = {}, last, set()
    for eid in wanted:
        done = eid
        try:
            observed = _exact_observation(eid, read(cal, {'external_id': eid, 'tz': groups[eid][0].get('tz') or ''},
                                                     include_native=True))
        except ops.ProviderError as exc:
            if exc.kind in _OUTAGE:
                break
            answered.add(eid)
            continue
        except (ValueError, KeyError, AttributeError, TypeError, OverflowError):  # unreadable provider answer
            answered.add(eid)
            continue
        answered.add(eid)
        if observed is not None:
            evidence[eid] = observed
    if done != last:
        store.set_setting(mark, done)
    if answered & due:
        counted = store.get_setting(key) or {}
        for eid in answered & due:
            if isinstance(counted.get(eid), dict) and counted[eid].get('row') is None:
                counted[eid] = {**counted[eid], 'tries': _tries(counted[eid]) + 1}
        store.set_setting(key, counted)
    return evidence


def _free(view, basis, copies):
    """No owner work and no open card of the owner on the copies of one instance or their series: a read may settle it."""
    homes = [basis[h] for h in {_copy_home(c) for c in copies} if h in basis]
    return not view.unsettled_work_events([*copies, *homes]) and not any(_drafted(view, c) for c in copies)


def _needs_read(view, basis, copies, series_by_ext, covered):
    """Whether the stored copies of one instance call for an exact read; never while they hold owner work.

    Copies in several series, or a loose record beside an attached copy: while any is live and one could leave or
    move (``_unmovable``), even where an older series still generates the date; only Google can confirm cancellation. One
    attached or bound date whose native object names another series: only when its own series no longer generates the
    date and the named one does with no other row there, live or cancelled (a cancelled one keeps
    that date hidden there too); a series this read delivers or cancels (``covered``) may change both, so it does not
    hold the read back. The series are expanded only in that case.
    """
    homes = {_copy_home(c) for c in copies}
    if not _split_copies(copies):
        if len(copies) != 1 or not (home_id := _copy_home(copies[0])):
            return False
        record = copies[0]
        home, parent = basis.get(home_id), native_instance(record)[0]
        named = series_by_ext.get(parent) if parent else None
        if (home is None or not parent or parent == home['external_id'] or _unmovable(view, record, home)
                or (named is None and parent not in covered)
                or (home['external_id'] not in covered and not home['deleted_at']
                    and _generates(home, record['recurrence_id']) is not False)
                or (not _received_copy(record) and (record['status'] == 'cancelled' or _drafted(view, record)))):
            return False
        if named is not None and parent not in covered:
            slot = instance_slot(record, named)
            if _generates(named, slot) is not True or _claims(view, named, slot):
                return False
    elif all(c['status'] == 'cancelled' for c in copies):
        return False
    elif all(_unmovable(view, c, basis.get(_copy_home(c))) for c in copies):
        return False   # no copy here could leave or move: a read each pass would change nothing
    return not view.unsettled_work_events([*copies, *(basis[h] for h in homes if h in basis)])


def _unmovable(store, copy, home):
    """No exact read makes this copy leave or move: the owner's own or a projected copy, or one that has copies in other
    calendars, a received record joined to such a series included (a waiting one moves with copies of its own)."""
    if _received_copy(copy):
        return bool(copy['master_id']) and _linked(store, copy, home)
    return copy['origin'] != 'external' or _linked(store, copy, home)


def _exact_observation(eid, current):
    """One exact read as a feed row, only where Google's own answer names this very ID: a live instance naming its
    series and slot, or its cancellation, with them or bare. None for anything else."""
    native = current.get('native') if isinstance(current, dict) else None
    if (not isinstance(native, dict) or str(native.get('id') or '') != eid
            or native.get('status') not in ('confirmed', 'tentative', 'cancelled')):
        return None
    if native['status'] == 'cancelled' and not native.get('recurringEventId') and not native.get('originalStartTime'):
        return {'external_id': eid, 'status': 'cancelled', 'master_external_id': '', 'recurrence_id': '',
                'etag': str(current.get('etag') or '')}
    row = current.get('event')
    if not isinstance(row, dict) or row.get('external_id') != eid:
        return None
    if native['status'] == 'cancelled':
        row = {**row, 'status': 'cancelled'}
    elif row.get('status') == 'cancelled' or not row.get('etag'):
        return None
    return row if _exact_instance(row) else None


def _isolated(store, seen, eid, step, *args):
    """One instance settles on its own: an unexpected failure undoes only its changes (stored rows, this pass's basis
    and what it queued for linked copies) and leaves a gap; the feed goes on."""
    joined = len(seen.joined)
    seen._original.clear()
    queued = {root: len(commands) for root, commands in seen.copy_commands.items()}
    with store._conn() as c:
        c.execute('SAVEPOINT google_split')
        try:
            return step(*args)
        except Exception as exc:
            c.execute('ROLLBACK TO google_split')
            seen.basis.update(seen._original)
            del seen.joined[joined:]
            for root in list(seen.copy_commands):
                if root in queued:
                    del seen.copy_commands[root][queued[root]:]
                else:
                    del seen.copy_commands[root]
            seen.gap(eid, 'not settled (' + type(exc).__name__ + '); its copies stay as they were.')
            return None
        finally:
            c.execute('RELEASE google_split')


def _settle_read(store, row, seen):
    """Apply an exact observation locally before settling older copies. Nothing is sent."""
    eid, parent = row['external_id'], row.get('master_external_id') or ''
    if parent and row.get('status') != 'cancelled':
        if parent not in seen.retiring and _remember_plain_address(store, row, seen):
            return
        target = store.find_by_external(seen.cal['id'], external_id=parent)
        if target is not None and not target['deleted_at']:
            _rebind_received(store, row, target, seen, observed=True)
            copies = _instance_copies(store, seen.cal['id'], eid)
            if (copies and all(not _received_copy(c) for c in copies)
                    and not seen.leaving(target) and seen.as_read(target) and not _series_linked(store, target)
                    and not store.unsettled_work_events([target])):
                _observe_plain_slot(store, row, target, seen, copies)
        else:
            _observe_without_series(store, row, seen, allow_plain=target is None and parent not in seen.retiring)
    _settle_twins(store, row, seen)


def _remember_plain_address(store, row, seen):
    """Record the exact provider address of a lone plain override; apply its new content only with its new slot."""
    copies = _instance_copies(store, seen.cal['id'], row['external_id'])
    if len(copies) != 1 or _received_copy(copy := copies[0]) or copy['status'] == 'cancelled':
        return False
    home = store.get_event(copy['master_id'])
    if not home or seen.leaving(home) or _generates(home, copy['recurrence_id']) is False:
        return False
    parent = row['master_external_id']
    previous, _ = native_instance(copy)
    if (previous and previous != parent and not _unmovable(store, copy, home)
            and _clean(store, seen, copy, home) and not _drafted(store, copy)):
        store.apply_provider_snapshot(copy['id'], {'raw_payload': _native_parent(copy, row)}, observed=seen.basis[copy['id']])
    return home['external_id'] != parent   # wait, even if the destination series arrives first


def _observe_plain_slot(store, row, target, seen, copies):
    """Fill a new plain slot; an existing plain slot at another version needs the feed to update it."""
    eid, slot = row['external_id'], instance_slot(row, target)
    if _generates(target, slot) is not True:
        return
    claims = _claims(store, target, slot)
    if not claims and all(c['master_id'] != target['id'] for c in copies):
        if not _insert_slot(store, target, row, slot):
            seen.gap(eid, 'could not take its new slot yet.')
    elif len(claims) == 1:
        prior = next((c for c in copies if c['id'] in claims), None)
        if (prior and prior['etag'] != row['etag'] and _clean(store, seen, prior, target) and not _drafted(store, prior)):
            seen.skips[eid] = {'slot_owner': prior['id'], 'stamp': prior['updated_at'], 'parent': target['external_id'],
                               'series_stamp': target['updated_at']}


def _observe_without_series(store, row, seen, *, allow_plain):
    """Without the named series, keep the live version as the feed would, once the old plain slot has ended."""
    eid = row['external_id']
    copies = _instance_copies(store, seen.cal['id'], eid)
    records = [c for c in copies if _received_copy(c)]
    if any(c['master_id'] for c in records):
        held = _hold_received(store, row, seen)
        if held is True:
            held = store.find_by_external(seen.cal['id'], external_id=eid)
        if not isinstance(held, dict) or held['deleted_at']:
            return
        if _linked(store, held, store.get_event(_copy_home(held)) if _copy_home(held) else None):
            seen.gap(eid, 'record ' + held['id'] + ' has copies in other calendars; it takes its current version'
                     ' from the feed.', lasting=True)
            return
    elif allow_plain and copies and not records:
        for copy in copies:
            home = store.get_event(copy['master_id'])
            if (_unmovable(store, copy, home) or not _clean(store, seen, copy, home) or _drafted(store, copy)
                    or (not seen.leaving(home) and _generates(home, copy['recurrence_id']) is not False)):
                return  # still needed or protected: do not create a second date on the strength of that copy
        held = None
    else:
        return
    if seen.apply_held(store, seen.cal, row, held, seen.basis, {}) == 'protected':
        seen.gap(eid, 'could not take its current version while the named series is absent.')


# ── what a stored copy is ───────────────────────────────────────────

def _copy_home(row):
    """The stored series a copy of a Google instance stands in: its master, or the series a received date is bound to."""
    return row.get('master_id') or row.get('kept_master') or ''


def _split_copies(copies):
    """An attached row and a loose record compete even after the latter binds to the very same stored series."""
    return len({(_copy_home(c) or c['id'], bool(c['master_id'])) for c in copies}) > 1


def _received_copy(row):
    """A date received with its own identity (#355, #357): a held record, or one attached to the series it is bound to."""
    return not row.get('master_id') or row.get('kept_master') == row.get('master_id')


def _date_key(row):
    """Where a date's notices live: its series and slot, or its own record."""
    return (row['master_id'], row['recurrence_id']) if row['master_id'] else (row['id'], '')


def _drop_waiting(store, event_id, slot):
    """The waiting notices of a date (``_date_key``)."""
    if slot:
        store.drop_reminders_for_slot(event_id, slot)
    else:
        store.drop_reminders_for(event_id)


def _share_notices(store, copy, kept):
    """Two live copies of one instance share its delivered notices both ways, where they stand at the same hour (a new
    hour has notices of its own: ops.carry_date_notices), so a copy that stays for now does not deliver them again."""
    ops.carry_date_notices(store, *_date_key(copy), *_date_key(kept), kept)
    ops.carry_date_notices(store, *_date_key(kept), *_date_key(copy), copy)


def _generates(master, key):
    """Whether this stored series itself generates an occurrence at original slot ``key``; None when unknown."""
    slot = parse_stored(key)
    if not master or master.get('deleted_at') or not has_recurrence(master) or slot is None:
        return None
    try:   # one second around the slot also holds an occurrence without duration
        dates = ops._expand_master(master, slot - timedelta(seconds=1), slot + timedelta(seconds=1), [], strict=True)
    except Exception:
        return None
    return any(parse_stored(d.get('occurrence_start_utc')) == slot for d in dates)


def _instance_copies(store, calendar_id, external_id):
    """Every live stored copy of one Google instance in this calendar: overrides, held and bound records, oldest first."""
    with store._conn() as c:
        rows = c.execute("SELECT * FROM events WHERE calendar_id=? AND external_id=? AND recurrence_id!='' AND deleted_at IS NULL"
                         " ORDER BY created_at, rowid", (calendar_id, external_id)).fetchall()
    return [dict(row) for row in rows]


def _claims(store, series, slot):
    """The stored rows that take this slot of the series: its overrides there and the received dates bound to it."""
    return ({e['id'] for e in store.exceptions_for(series['id'], slots=(slot,))}
            | {k['id'] for k in store.kept_dates([series['id']]) if k['recurrence_id'] == slot})


def _linked(store, row, home):
    """The copy, or the series it stands in, has copies in other calendars: only a sent change keeps them in step."""
    own = {row['id'], row['master_id'], (home or {}).get('id')}
    groups = {row.get('link_group_id') or '', (home or {}).get('link_group_id') or ''} - {''}
    return any(m['id'] not in own for group in groups for m in store.group_masters(group))


def _series_linked(store, series):
    """The series itself has copies in other calendars."""
    group = series.get('link_group_id') or ''
    return bool(group) and any(m['id'] != series['id'] for m in store.group_masters(group))


def _drafted(store, row):
    """The widget keeps the owner's unsaved card for this very row (routes.py ``draft``): the row must not vanish."""
    draft = store.get_setting('widget_draft')
    event = draft.get('event') if isinstance(draft, dict) else None
    target = str(event.get('id') or '') if isinstance(event, dict) else ''
    return bool(target) and (target == row['id'] or bool(row.get('master_id'))
                             and target == row['master_id'] + '@' + (row.get('recurrence_id') or ''))


def _clean(store, seen, copy, home):
    """A copy and its series are as this pass read them, with no owner work (uncertain sends included) on them."""
    return (copy['id'] in seen.basis and store._same_observation(copy, seen.basis[copy['id']])
            and (home is None or seen.as_read(home)) and not store.unsettled_work_events([copy, *([home] if home else [])]))


def _absolute(value):
    """A native Google time that names its instant, or its civil date, by itself."""
    if not isinstance(value, dict):
        return False
    try:
        if value.get('date'):
            date.fromisoformat(str(value['date']))
            return True
        stamp = datetime.fromisoformat(str(value.get('dateTime') or '').replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return False
    return stamp.tzinfo is not None


def _exact_instance(row):
    """The native object names exactly this ID, its series and its original slot, and its times while it is live."""
    try:
        item = json.loads(row.get('raw_payload') or '{}')
    except (TypeError, ValueError):
        return False
    if (not isinstance(item, dict) or str(item.get('id') or '') != row.get('external_id') or not row.get('recurrence_id')
            or not item.get('recurringEventId') or str(item['recurringEventId']) != row.get('master_external_id')
            or not _absolute(item.get('originalStartTime'))):
        return False
    if item.get('status') == 'cancelled':
        return row.get('status') == 'cancelled'
    return (item.get('status') in ('confirmed', 'tentative') and row.get('status') != 'cancelled'
            and _absolute(item.get('start')) and _absolute(item.get('end')))


def _native_parent(record, row):
    """The record's own native object, naming the series and slot Google now gives it."""
    try:
        item, fresh = json.loads(record.get('raw_payload') or '{}'), json.loads(row.get('raw_payload') or '{}')
    except (TypeError, ValueError):
        return row.get('raw_payload') or ''
    if not isinstance(item, dict) or not isinstance(fresh, dict):
        return row.get('raw_payload') or ''
    item.update({key: fresh[key] for key in ('recurringEventId', 'originalStartTime') if key in fresh})
    return json.dumps(item, ensure_ascii=False)


# ── the current copy, and the others ────────────────────────────────

def _current_copy(store, row, seen):
    """The one stored copy standing for this live instance exactly as Google now gives it; None until proven.

    The row names this ID, its series and an absolute slot; that series is stored as this pass read it, holds no owner
    work and generates the slot, which no other row takes; the copy there is live, settled and holds this very version.
    """
    eid, parent = row.get('external_id') or '', row.get('master_external_id') or ''
    if not parent or not row.get('etag') or row.get('status') == 'cancelled' or not _exact_instance(row):
        return None
    target = store.find_by_external(seen.cal['id'], external_id=parent)
    copies = _instance_copies(store, seen.cal['id'], eid)
    slot = None
    if target is None:   # a series not stored here: the instance stands as its own record
        here = [c for c in copies if not c['master_id'] and not c['kept_master']]
    else:
        slot = instance_slot(row, target)
        if (target['deleted_at'] or not has_recurrence(target) or not seen.as_read(target)
                or store.unsettled_work_events([target]) or _generates(target, slot) is not True):
            return None
        here = [c for c in copies if _copy_home(c) == target['id']]
        if _claims(store, target, slot) != {c['id'] for c in here}:
            return None
    if len(here) != 1:
        return None
    kept = here[0]
    if (kept['status'] == 'cancelled' or kept['etag'] != row['etag'] or kept['sync_state'] != 'synced'
            or (slot is not None and kept['recurrence_id'] != slot) or native_instance(kept)[0] != parent
            or store.unsettled_work_events([kept])):
        return None
    return kept


def _settle_twins(store, row, seen):
    """Settle the other stored copies of one Google instance from Google's exact word on it.

    Live: only once its current copy stands proven (_current_copy). Each other live copy at the same hour shares the
    date's delivered notices with it. A plain copy whose own series no longer generates the date leaves, and the
    owner's settings go on (_carry_choices); one whose series still generates the date stays, so that series shows no
    phantom there. Cancelled, also together with its series or sparsely: no copy stays live. The series Google names
    first keeps the date cancelled (_suppress_slot); a plain copy whose series still generates the date is cancelled in
    place, a received record keeps its ID. A copy that changed, holds owner work or the owner's open card, stands in a
    series this pass did not see as it is, or has copies in other calendars stays, with a gap.
    """
    eid, parent = row['external_id'], row.get('master_external_id') or ''
    gone = row.get('status') == 'cancelled'
    if parent and (not _exact_instance(row) or (parent in seen.retiring and not gone)):
        return
    kept = None if gone else _current_copy(store, row, seen)
    if kept is None and not gone:
        # A lone date bound by a local following edit can legitimately name its former Google series.
        # Only report unconfirmed *competing copies* here. Import refusals set their own retry above.
        if eid not in seen.waiting and _split_copies(seen.before.get(eid, ())):
            seen.gap(eid, 'its current copy could not be confirmed; older copies stay.', lasting=eid in seen.skips)
        return
    if gone and parent and not _suppress_slot(store, row, seen):
        return
    handed = []   # plain copies leaving now, whose settings go on to the current copy
    for copy in _instance_copies(store, seen.cal['id'], eid):
        if kept is not None and copy['id'] == kept['id']:
            continue
        if kept is not None and copy['status'] != 'cancelled':
            _share_notices(store, copy, kept)
        home = store.get_event(_copy_home(copy)) if _copy_home(copy) else None
        if _received_copy(copy):
            if gone and copy['status'] != 'cancelled':
                _cancel_record(store, row, copy, home, seen)
            elif kept is not None and _unmovable(store, copy, home):
                seen.skips.setdefault(eid, {'current': kept['id']})
            continue   # otherwise a received record moves only through _rebind_received
        if home is None or home['deleted_at']:
            continue   # hidden with its series
        if home['external_id'] in seen.retiring:
            # That series' own retirement removes the copy. Its settings go on only from a plain copy as this pass read
            # it, with no owner work (an offline edit there is not the owner's confirmed choice) or open card.
            if (kept is not None and copy['status'] != 'cancelled' and copy['origin'] == 'external'
                    and not _linked(store, copy, home) and _clean(store, seen, copy, home) and not _drafted(store, copy)):
                handed.append(copy)
            continue
        if gone and copy['status'] == 'cancelled':
            continue
        if copy['origin'] != 'external' or _linked(store, copy, home):
            if kept is not None:
                seen.skips.setdefault(eid, {'current': kept['id']})
            seen.gap(eid, 'copy ' + copy['id'] + ' is local or linked; it stays.', lasting=True)
            continue
        if not _clean(store, seen, copy, home) or _drafted(store, copy):
            if copy['status'] != 'cancelled':
                seen.gap(eid, 'copy ' + copy['id'] + ' changed, holds owner work or an open card; it stays.')
            continue
        generates = _generates(home, copy['recurrence_id'])
        if generates is False:
            if not store.retire_synced_exception(copy['id'], observed=seen.basis[copy['id']]):
                seen.gap(eid, 'copy ' + copy['id'] + ' could not be retired; it stays.')
                continue
            if kept is not None and copy['status'] != 'cancelled':
                handed.append(copy)
            _drop_waiting(store, *_date_key(copy))
        elif copy['status'] == 'cancelled':
            continue   # it keeps that date of its series cancelled
        elif not gone:
            seen.gap(eid, 'keeps copy ' + copy['id'] + ' while its former series still generates that date or cannot be read.')
        elif store.apply_provider_snapshot(copy['id'], {'status': 'cancelled'}, observed=seen.basis[copy['id']]):
            _drop_waiting(store, *_date_key(copy))
        else:
            seen.gap(eid, 'is cancelled; copy ' + copy['id'] + ' could not take that yet.')
    if handed:
        _carry_choices(store, seen, handed, kept)


def _suppress_slot(store, row, seen):
    """A cancelled instance's series, as Google names it, keeps that date cancelled before the copies elsewhere leave.

    Where that series is stored and generates the date with no copy of the instance there, it takes a cancelled copy,
    as the feed imports one, with nothing sent. Where it is not stored yet, a record of the cancellation waits for it,
    as the feed keeps one (a received record of the instance already does). False, with a gap, when it cannot now
    (another row takes the slot, owner work, copies in other calendars, or a version this pass did not see): every copy
    of the instance then stays as is.
    """
    eid = row['external_id']
    series = store.find_by_external(seen.cal['id'], external_id=row['master_external_id'])
    copies = _instance_copies(store, seen.cal['id'], eid)
    if series is None:
        if any(not c['master_id'] for c in copies):
            return True   # that record takes the cancellation, and joins the series when it arrives
        if seen.apply_held(store, seen.cal, {**row, 'calendar_id': seen.cal['id']}, None, seen.basis, {}) == 'protected':
            seen.gap(eid, 'is cancelled in series ' + row['master_external_id'] + ', not stored yet, and no record of that'
                     ' could wait for it; its copies stay.')
            return False
        return True
    if not has_recurrence(series) or seen.leaving(series):
        return True
    slot = instance_slot(row, series)
    if any(_copy_home(c) == series['id'] and c['recurrence_id'] == slot for c in copies):
        return True
    generates = _generates(series, slot)
    if generates is False:
        return True
    linked = _series_linked(store, series)   # only a sent change would reach its copies: no later pass helps
    if (generates is None or _claims(store, series, slot) or not seen.as_read(series)
            or store.unsettled_work_events([series]) or linked):
        seen.gap(eid, 'is cancelled while series ' + series['id'] + ' still shows it; its copies stay until that series'
                 ' can take the cancellation.', lasting=linked)
        return False
    if not _insert_slot(store, series, row, slot):
        seen.gap(eid, 'is cancelled; series ' + series['id'] + ' could not take that yet; its copies stay.')
        return False
    return True


def _insert_slot(store, series, row, slot):
    payload = {k: v for k, v in civil_in_basis(row, series).items() if k != 'master_external_id'}
    payload.update({'master_id': series['id'], 'recurrence_id': slot, 'calendar_id': series['calendar_id'],
                    **{key: series.get(key) for key in ('link_group_id', 'is_primary', 'link_state')}})
    if series.get('visibility') == 'hidden':
        payload['visibility'] = 'hidden'
    return store.insert_provider_exception(series['id'], payload) is not None


def _cancel_record(store, row, record, home, seen):
    """A separately received record of a cancelled instance is cancelled in place, keeping its ID, when nothing else
    rides on it. A record bound to a series it does not name stays when the cancellation is only its old identity
    leaving: the owner's own split binds it so, and the series the cancellation names no longer generates the date."""
    eid = record['external_id']
    if home is not None and native_instance(record)[0] != home['external_id'] and not _cancels_meeting(store, seen, row, record):
        seen.gap(eid, 'record ' + record['id'] + ' is bound to a series it does not name; it stays.', lasting=True)
    elif _linked(store, record, home):
        seen.gap(eid, 'is cancelled; record ' + record['id'] + ' has copies in other calendars; it stays.', lasting=True)
    elif not _clean(store, seen, record, home) or _drafted(store, record):
        seen.gap(eid, 'is cancelled; record ' + record['id'] + ' changed, holds owner work or an open card; it stays.')
    elif seen.apply_held(store, seen.cal, row, record, seen.basis, {}) == 'protected':
        seen.gap(eid, 'is cancelled; record ' + record['id'] + ' could not take that yet.')
    else:
        _drop_waiting(store, *_date_key(record))


def _cancels_meeting(store, seen, row, record):
    """The cancellation ends the meeting: the series it names (the record's own native one for a bare cancellation)
    is not stored here, or still generates the date."""
    parent = row.get('master_external_id') or native_instance(record)[0]
    series = store.find_by_external(seen.cal['id'], external_id=parent) if parent else None
    if series is None or series['deleted_at']:
        return True
    return _generates(series, instance_slot(row if row.get('master_external_id') else record, series)) is True


# ── the owner's settings go with the date ───────────────────────────

def _owner_choices(store, calendar_id, external_id):
    """Setting → the copy of this Google instance on which the owner chose it last: the owner's own confirmed commands
    (projections from another calendar are not), in their order, over every copy stored here, retired ones included."""
    with store._conn() as c:
        rows = c.execute("SELECT i.event_id, i.payload_json FROM intents i JOIN events e ON e.id=i.event_id"
                         " WHERE e.calendar_id=? AND e.external_id=? AND e.recurrence_id!='' AND e.origin!='projection'"
                         " AND i.kind='update' AND i.state='done' ORDER BY i.rowid", (calendar_id, external_id)).fetchall()
    chosen = {}
    for event_id, payload in rows:
        try:
            changes = json.loads(payload or '{}').get('changes')
        except (AttributeError, TypeError, ValueError):
            continue
        for field, name in _CHOICES.items():
            if isinstance(changes, dict) and name in changes:
                chosen[field] = event_id
    return chosen


def _carry_choices(store, seen, leaving, kept):
    """The owner's own settings of a date go with it from the copies leaving now to the copy that stays (``kept``).

    Each setting comes from the copy on which the owner chose it last (``_owner_choices``); it stays as it is where that
    is ``kept`` or a copy staying for now, which hands it on when it leaves, and a choice made on a copy that left
    earlier went on with the date already. A setting the owner never chose comes from the oldest copy leaving, as
    Calendar stored it, where ``kept`` holds only what Google gave it: an hour that is soft and, while Ouroboros reminds
    for this calendar, reminders where Google's are the default or muted. A hidden copy stays hidden and an hour Google
    shows free stays free (soft goes out as busy); outside that mode the reminders are Google's. ``kept`` already holds
    the version this pass applies, so a newer Google word is not undone. An explicit later choice to show the date
    still wins over a hidden copy.
    """
    handed = {c['id']: c for c in leaving if c['id'] != kept['id']}
    if not handed:
        return
    eid, cid = kept['external_id'], seen.cal['id']
    staying = {c['id'] for c in _instance_copies(store, cid, eid)} - set(handed)
    oldest = next(iter(handed.values()))  # both callers preserve _instance_copies order, including timestamp ties
    mode = bool((store.get_setting(rem.MODE_KEY) or {}).get(cid))
    chosen = _owner_choices(store, cid, eid)
    fields = {}
    for field in _CHOICES:
        source = chosen.get(field)
        if source in staying or (field == 'reminders_json' and not mode):
            continue
        value, explicit = oldest[field], False
        if source in handed:
            value, explicit = handed[source][field], True
        elif source:
            earlier = (store.get_event(source) or {}).get(field)
            if earlier == kept[field]:
                continue
            if any(c[field] == earlier for c in handed.values()):
                value, explicit = earlier, True
        if value == kept[field] or (field == 'visibility' and kept[field] == 'hidden' and not explicit):
            continue
        if (field == 'availability' and (value != AVAIL_SOFT or kept[field] == AVAIL_FREE)
                and not (explicit and kept[field] == AVAIL_SOFT)):
            continue   # busy or free is Google's word; soft goes out as busy, so Google's free is newer than it
        if field == 'reminders_json' and not explicit:
            own, offered = own_reminders(kept[field]), own_reminders(value)
            if not (own == [] or (own is None and offered)):
                continue   # Google's own offsets for this date
        fields[field] = value
    if fields:
        store.update_event(kept['id'], fields)


# ── a received record moves ─────────────────────────────────────────

def _carry_join(store, seen, before, room, kept):
    """Use the applied version's effective hour, not the hour the record had when it changed address."""
    key = _date_key(kept)
    for old_key in {_date_key(c) for c in (before, *room)} - {key}:
        ops.carry_date_notices(store, *old_key, *key, kept)
        _drop_waiting(store, *old_key)
    _carry_choices(store, seen, room, kept)


def _rebind_received(store, row, target, seen, observed=False):
    """Move the separately received record of this instance to the series Google now names for it, in place.

    Where Calendar holds several such records, they become one: the oldest, or the one whose cancellation the owner
    confirmed, keeps its ID, settings and cal_work key; the other records and the plain copies under that series make
    room in the same savepoint (``_join_received``). Everything stays as it was when joining is refused. A record leaves
    its series only when that series leaves in this read or no longer generates the date (the owner's own split of that
    series binds it so), never while it or a copy making room holds owner work or the owner's open card or has copies
    of its own in other calendars, and never in place of a row that is not the instance. ``observed``: ``row`` is an
    exact read that the feed does not apply afterwards; then nothing reaches that series' copies in other calendars, so
    such a series takes the record only in place of a copy there that already carried this version to them, or that
    follows another calendar. Returns the rebound record on success, False otherwise.
    """
    eid, parent = row.get('external_id') or '', row.get('master_external_id') or ''
    if (not eid or not parent or parent in seen.retiring or target is None or target.get('deleted_at') or not has_recurrence(target)
            or target.get('external_id') != parent or not _exact_instance(row)):
        return False
    copies = _instance_copies(store, seen.cal['id'], eid)
    records = [c for c in copies if _received_copy(c)]
    if not records:
        return False
    record = next((c for c in records if store.owner_cancelled_received_date(c['id'])), records[0])
    room = [c for c in copies if c['id'] != record['id'] and (c['master_id'] == target['id'] or _received_copy(c))]
    if not room and (record['kept_master'] == target['id'] or (not observed and not record['kept_master'])):
        return False   # a feed word can update the loose row before the ordinary attach pass; a quiet read must join it here
    olds = {}
    for leaving in (record, *room):
        home_id = _copy_home(leaving)
        if not home_id or home_id == target['id']:
            continue
        old = olds[home_id] = store.get_event(home_id)
        if _unmovable(store, leaving, old):
            seen.gap(eid, 'record ' + leaving['id'] + ' or its series has copies in other calendars; it stays.', lasting=True)
            return False
        if old is not None and not old.get('deleted_at') and has_recurrence(old) and not seen.leaving(old):
            stays = _generates(old, leaving['recurrence_id'])
            if stays is None:
                seen.gap(eid, 'series ' + home_id + ' of record ' + leaving['id'] + ' cannot be read; it stays.')
            if stays is not False:
                return False
    slot = instance_slot(row, target)
    generated = _generates(target, slot)
    if not generated:
        if generated is None or row.get('status') != 'cancelled':
            seen.gap(eid, 'series ' + target['id'] + ' does not generate its date; record ' + record['id'] + ' stays.')
        return False
    moving = (record, *room)
    if linked := next((c for c in room if not c['master_id'] and _linked(store, c, None)), None):
        seen.skips[eid] = {'linked_record': linked['id'], 'parent': parent}
        seen.gap(eid, 'a separately received record of it has copies in other calendars; record ' + record['id']
                 + ' and it stay.', lasting=True)
        return False
    under = [c for c in room if c['master_id'] == target['id']]
    group = target.get('link_group_id') or ''
    # The series already held this very version at that slot: the record only takes its place.
    same_version = bool(row.get('etag') and any(c['master_id'] == target['id'] and c['recurrence_id'] == slot
                        and c['etag'] == row['etag'] and c['status'] == row['status'] and c['sync_state'] == 'synced'
                        for c in moving))
    # An exact read cannot publish the slot: it must already have reached the series' own followers, if any.
    follows = not links.source_is(store, target)
    if (_claims(store, target, slot) - {c['id'] for c in moving} or set(olds) & seen.protected
            or any(c['origin'] != 'external' or c['recurrence_id'] != slot or (c['link_group_id'] or '') not in ('', group)
                   for c in under)
            or (observed and not follows and not same_version and _series_linked(store, target))
            or any(_drafted(store, c) for c in moving)
            or not seen.as_read(target) or any(old is not None and not seen.as_read(old) for old in olds.values())
            or any(c['id'] not in seen.basis or not store._same_observation(c, seen.basis[c['id']]) for c in moving)
            or store.unsettled_work_events([*moving, target, *(old for old in olds.values() if old)])):
        seen.gap(eid, 'record ' + record['id'] + ' changed, holds owner work or an open card, or meets another date there;'
                 ' it stays with its series.')
        return False
    # An exact read that no feed applies afterwards: the record takes that version itself, as the feed would apply it
    # to a joining date (the series marks a date that is new to it), with nothing sent.
    fresh = observed and not (row.get('etag') and record['etag'] == row['etag'])
    with store._conn() as c:
        c.execute('SAVEPOINT rebind_received')
        try:
            joined, reason = _join_received(store, seen, row, record, target, slot, room)
            if joined is not None and observed:
                if reason and fresh:   # still waiting with copies of its own, which would not follow the new version
                    joined = None
                elif seen.apply_held(store, seen.cal, row, {**joined, '_same_slot_version': same_version},
                                     {joined['id']: joined}, {}, joined=True) == 'protected':
                    joined, reason = None, 'changed'
                else:
                    joined = store.get_event(record['id'])
                    _carry_join(store, seen, record, room, joined)
            if joined is None:
                c.execute('ROLLBACK TO rebind_received')
        except Exception:
            c.execute('ROLLBACK TO rebind_received')
            raise
        finally:
            c.execute('RELEASE rebind_received')
    if joined is None:
        # A record with copies of its own takes a newer version only from the feed, which reaches them too.
        if reason == 'linked':
            seen.skips[eid] = {'linked_record': record['id'], 'parent': parent}
        seen.gap(eid, 'record ' + record['id'] + ' could not join series ' + target['id'] + ' (' + str(reason) + '); its copies stay.',
                 lasting=reason == 'linked')
        return False
    if reason == 'linked':
        _withdraw_own_slots(store, seen, joined)
    if follows and not same_version and record['kept_master'] != target['id']:
        # A date new to a series that follows another calendar: the series and its date there stop following, as the
        # feed marks one, so no later change from the source rewrites or deletes it. A waiting record is no date of
        # that series and keeps its own links.
        links.diverge_date(store, target['id'], slot)
    if follows and target['id'] in seen.basis:   # apply_held can also mark the target while applying its version
        seen.refresh(store, target['id'])
    if not observed:
        seen.joined.append((record, room))
    seen.refresh(store, record['id'])
    return {**seen.basis[record['id']], '_same_slot_version': same_version}


def remember_slot(store, record, master_id):
    """Leave the same address as a retired override when a received date takes its ID with it.

    A watch of the old slot needs the Google ID to find the surviving meeting. Keep one tombstone for that
    association, without duplicating event content or links. This runs in the transaction that moves the date.
    """
    keys = (master_id, record['recurrence_id'], record['external_id'])
    with store._conn() as c:
        if c.execute('SELECT 1 FROM events WHERE master_id=? AND recurrence_id=? AND external_id=?'
                     ' AND deleted_at IS NOT NULL LIMIT 1', keys).fetchone():
            return
    store.insert_event({k: record[k] for k in ('calendar_id', 'recurrence_id', 'external_id', 'start_utc', 'end_utc')}
                       | {'master_id': master_id, 'origin': 'external', 'deleted_at': iso_utc(now_utc())})


def _join_received(store, seen, row, record, target, slot, room):
    """(record, reason): ``room`` retired and the record bound to ``target`` at ``slot``, joined ('') or waiting there
    ('linked'); None to undo. A record in ``room`` that stands in no series retires as a date of the series it waited
    for (else ``target``), as a retired override does, so no later lookup of its ID finds it instead of the record. The
    series the record leaves keeps a retired copy of the date, the evidence an old watch of that date reads
    (work_source._retired_instances). The owner's settings of the date go on once the record holds the version this pass
    applies to it (``_rebind_received``)."""
    stamp = iso_utc(now_utc())
    for copy in room:
        if not copy['master_id']:   # _rebind_received checked it as this pass read it, with no owner work or copies
            series = copy['kept_master'] or target['id']
            store.update_event(copy['id'], {'master_id': series, 'kept_master': series, 'deleted_at': stamp})
        elif not store.retire_synced_exception(copy['id'], observed=seen.basis[copy['id']]):
            return None, 'unsettled'
    home = store.get_event(_copy_home(record)) if _copy_home(record) else None
    reason = ''
    if record['master_id'] != target['id']:
        if record['master_id'] and not store.detach_instance(record['id']):
            return None, 'changed'
        store.update_event(record['id'], {'kept_master': target['id'], 'recurrence_id': slot,
                                          'raw_payload': _native_parent(record, row)})
        loose = store.get_event(record['id'])
        reason = store.attach_instance(record['id'], target['id'], fields={**civil_in_basis(loose, target), 'recurrence_id': slot})
        if reason not in ('', 'linked'):
            return None, reason
    if home is not None and home['id'] != target['id']:
        remember_slot(store, record, home['id'])
    return store.get_event(record['id']), reason


def _withdraw_own_slots(store, seen, record):
    """A date waiting with copies of its own: in each calendar where it has one, the copy of its new series stops
    showing that date, as for the owner's own copy (ops._withdraw_series_slot). Only a copy in Calendar's local calendar
    that follows the series changes, through this feed's commands for that copy (``Read.copy_commands``): they check
    the copy as this pass read it and come after its series' own change from this feed. Nothing is sent from here, so
    the source copy and a copy in another account keep the date, with a gap."""
    series = ops.kept_series_of(store, record)
    group = (series or {}).get('link_group_id') or ''
    if not group:
        return
    there = {m['calendar_id'] for m in store.group_masters(group) if m['id'] != series['id']} & ops.kept_copy_calendars(store, record)
    source = links.source(store, series)
    following = [m for m in links.followers(store, source) if m['id'] != series['id']] if source else []
    local = {m['calendar_id'] for m in following if m['calendar_id'] in there
             and (store.get_calendar(m['calendar_id']) or {}).get('provider') == PROVIDER_LOCAL}
    for cid in sorted(there - local):
        seen.gap(record['external_id'], 'record ' + record['id'] + ' has its own copy in calendar ' + cid + ', where the copy'
                 ' of series ' + series['id'] + ' still shows that date; nothing is sent from here.', lasting=True)
    key = ops.kept_slot(record, series)
    for member in following:
        if member['calendar_id'] not in local or key in ops.excluded_slots(member):
            continue
        if any(e['status'] == 'cancelled' for e in store.exceptions_for(member['id'], slots=(key,))):
            continue
        commands = seen.copy_commands.setdefault(member['id'], [])
        command = ('delete', member['id'] + '@' + key, {}, 'this')
        if command not in commands:
            commands.append(command)
