"""Agent-facing tools (8) and the shared request context used by tools and widget routes."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import ops
import links
import conflicts as conflict_ops
import reminders as rem
import google_host
from model import (
    AVAIL_BUSY, AVAIL_FREE, AVAIL_SOFT, MAX_EVENTS, MAX_WINDOW_DAYS, PROVIDER_GOOGLE,
    PROVIDER_LOCAL, REMINDERS_DEFAULT, SCOPES, SECRET_KEYS, SCOPE_ALL, SCOPE_FOLLOWING, SCOPE_THIS, VISIBILITY_HIDDEN, VISIBILITY_SHOWN,
    TOOL_RESULT_LIMIT, WEEKDAY_LABELS,
    bounded_result, calendar_time, day_bounds, event_public, event_time_kind, get_tz, iso_local, iso_utc, json_dumps, label, new_id, now_utc, parse_input,
    parse_stored, parse_working_hours, tz_name, has_recurrence,
)
from providers import Providers
from providers_google import google_meet_outcome
from accounts import connect_google, reload_google, reload_yandex, withdraw_account, _public_base
from store import Store

CONFIRM_MESSAGE = "Это предварительный просмотр. Если действие входит в разовое или постоянное поручение, примени его с confirm=true; при неясности уточни у владельца."


class Context:
    """Everything a tool or route needs: store, tz, providers built from granted secrets."""

    def __init__(self, api):
        self.api = api
        self.state_dir = api.get_state_dir()
        self.store = Store(self.state_dir)
        self.tz = get_tz(self.store.get_setting("timezone") or "")
        try:
            self.secrets = api.get_settings(list(SECRET_KEYS)) or {}
        except Exception:
            self.secrets = {}
        self.providers = Providers(self.secrets, self.state_dir)

    # ── helpers ─────────────────────────────────────────────────────

    def now(self) -> datetime:
        return now_utc().astimezone(self.tz)

    def occurrences(self, start: datetime, end: datetime, calendar_ids: Optional[Sequence[str]] = None,
                    include_hidden: bool = True, strict: bool = False, failed=None) -> List[Dict[str, Any]]:
        return ops.expand_window(self.store, start, end, calendar_ids, include_hidden, self.tz, strict, failed)

    def resolve_calendars(self, spec: Any) -> Tuple[List[str], str]:
        """Names, aliases, ids, provider words, 'all', 'busy_set', 'default' → ordered calendar ids."""
        cals = self.store.list_calendars()
        default = self.store.default_calendar()
        no_default = 'Календарь по умолчанию удалён или отключён; выбери календарь явно или задай новый default.'
        if spec in (None, "", [], "default"):
            return ([default["id"]], "") if default else ([], no_default)
        items = spec if isinstance(spec, list) else [p.strip() for p in str(spec).replace(";", ",").split(",") if p.strip()]
        out: List[str] = []
        for item in items:
            key = str(item).strip()
            low = key.lower()
            if low in ('all', 'busy_set', 'занятость', 'publish', 'default') and default is None:
                return [], no_default
            if low == "all":
                # 5 A: «во все календари» = календарь по умолчанию + набор публикации занятости, не все с правом записи
                out.append(default["id"])
                out.extend(c["id"] for c in cals if c["role_publish"] and c["writable"])
                continue
            if low in ("busy_set", "занятость", "publish"):
                # same meaning as 'all' (5 A): the default calendar plus the saved busy-publication set
                out.append(default["id"])
                out.extend(c["id"] for c in cals if c["role_publish"] and c["writable"])
                continue
            if low == "default":
                out.append(default["id"])
                continue
            exact = [c for c in cals if c["id"] == key]
            if exact:
                out.append(exact[0]["id"])
                continue
            by_name = [c for c in cals if c["name"].lower() == low]
            if len(by_name) == 1:
                out.append(by_name[0]["id"])
                continue
            accounts = {a["id"]: a for a in self.store.list_accounts()}
            by_alias = [c for c in cals if (accounts.get(c["account_id"], {}).get("alias") or "").lower() == low]
            by_provider = [c for c in cals if c["provider"] == low]
            pool = by_alias or by_provider or [c for c in cals if low in c["name"].lower()]
            if len(pool) == 1:
                out.append(pool[0]["id"])
            elif len(pool) > 1:
                defaults = [c for c in pool if c["is_default"]] or pool
                if len(defaults) == 1:
                    out.append(defaults[0]["id"])
                else:
                    return [], (f"«{key}» подходит к нескольким календарям: " + ", ".join(f"{c['name']} ({c['id']})" for c in pool[:6])
                                + ". Уточни, какой нужен")
            else:
                return [], f"календарь «{key}» не найден; см. cal_status → calendars"
        seen, ordered = set(), []
        for cid in out:
            if cid not in seen:
                seen.add(cid)
                ordered.append(cid)
        return ordered, ""

    def parse_range(self, start: Any, end: Any, default_days: int = 1) -> Tuple[datetime, datetime]:
        today_start, _ = day_bounds(self.now().date(), self.tz)
        s, _ = parse_input(start, self.tz, today_start)
        e, _ = parse_input(end, self.tz, None)
        if e is not None and e <= s:
            raise ValueError('The range end must be after its start')
        if e is None:
            e = s + timedelta(days=default_days)
        if (e - s).days > MAX_WINDOW_DAYS:
            e = s + timedelta(days=MAX_WINDOW_DAYS)
        return s, e

    def companion_health(self) -> Dict[str, Any]:
        path = os.path.join(self.state_dir, "companion_health.json")
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return {"state": "unknown", "message": "companion ещё не отчитывался"}
        seen = parse_stored(data.get("ts"))
        age = (now_utc() - seen).total_seconds() if seen else None
        data["age_sec"] = int(age) if age is not None else None
        data["state"] = "alive" if age is not None and age < 300 else "stale"
        return data


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "да", "on")


def _int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _list(value: Any) -> List[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            pass
        return [p.strip() for p in value.replace(";", ",").split(",") if p.strip()]
    return [value]


# ── tools ───────────────────────────────────────────────────────────

def cal_status(ctx: Context, **kwargs) -> str:
    st = ctx.store
    now = ctx.now()
    accounts = st.list_accounts()
    cals = st.list_calendars()
    day_s, day_e = day_bounds(now.date(), ctx.tz)
    today_failed = {}
    today = ctx.occurrences(day_s, day_e, strict=True, failed=today_failed)
    counts = st.intent_counts(active_only=True)
    channel = st.get_setting("notify_channel_state") or {"state": "unknown"}
    next_steps: List[str] = []
    account_details = {}
    if today_failed:
        next_steps.append('Some recurring events could not be expanded; inspect unexpanded_series before relying on today counts')
    if ctx.providers.yandex_error:
        next_steps.append(ctx.providers.yandex_error)
    import providers_google as gp
    sign_in = google_host.sign_in_kind(ctx.providers)   # ouroboros | skill | unreachable: who holds Google sign-ins
    refused = (st.get_setting(google_host.REFUSED) or {}) if sign_in != 'skill' else {}
    for a in accounts:
        if a["provider"] == PROVIDER_LOCAL:
            account_details[a['id']] = {'capabilities': {'create': True, 'update': True, 'delete': True, 'sharing': False}}
            continue
        adapter = ctx.providers.adapter_for(a["id"])   # fills providers.errors with the concrete reason when there is none
        not_moved = (refused.get(a['id'].split(':', 1)[-1]) or {}).get('reason') if a['provider'] == PROVIDER_GOOGLE else None
        if not_moved in (google_host.UNCONFIRMED, 'account_disconnected') or isinstance(adapter, google_host.HostGoogleAdapter):
            not_moved = None  # the adapter error describes the hold; it is not a working legacy sign-in
        account_details[a['id']] = {'capabilities': adapter.calendar_capabilities() if adapter and hasattr(adapter, 'calendar_capabilities') else None,
                                    'server_url': getattr(adapter, 'server_url', '') if adapter else '',
                                    **({'sign_in': 'ouroboros'} if google_host.held_by_host(ctx.providers, a['id']) else {}),
                                    **({'handover_refused': not_moved} if not_moved else {})}
        reason = ctx.providers.errors.get(a["id"])
        if reason:
            next_steps.append(f"{a['alias'] or a['id']}: адаптер недоступен — {reason}")
        elif a["status"] != "ok":
            next_steps.append(f"{a['alias'] or a['id']}: {a['status']} — {a.get('last_error') or ''}".strip())
        if a["provider"] == PROVIDER_GOOGLE and a["status"] == "auth_failed" and google_host.held_by_host(ctx.providers, a["id"]):
            next_steps.append(f"{a['alias'] or a['id']}: записи, не ушедшие из-за входа, сохранены в очереди; "
                              'после повторного входа на карточке они уходят сами')
        if not_moved:
            next_steps.append(f"{a['alias'] or a['id']}: Calendar could not move this Google account to Ouroboros's sign-in "
                              f"({not_moved}); it keeps its own sign-in and is offered again at the next start")
    sync_warnings = {c['id']: st.get_sync_state(c['id']).get('last_error') or '' for c in cals}
    next_steps.extend(f"{c['name']}: {sync_warnings[c['id']]}" for c in cals if sync_warnings[c['id']])
    if counts.get("conflict"):
        next_steps.append(f"{counts['conflict']} операций в конфликте с внешней версией: см. cal_events(id=…) и реши, что оставить")
    if channel.get("state") in ("no_route", "unknown"):
        next_steps.append("Доставка напоминаний без модели ждёт маршрут /notify в ядре: напоминания хранятся и видны в виджете")
    elif channel.get("state") == "no_grant":
        next_steps.append("Маршрут /notify есть, но гранта нет: владелец выдаёт разрешение notify_owner скиллу calendar в Skills")
    elif channel.get("state") == "token_rejected":
        next_steps.append("Хост отверг токен скилла для фонового процесса: выключи и включи скилл (toggle), при устаревшем ревью — обнови аттестацию")
    unknown_reminders = st.unknown_reminder_count()
    if unknown_reminders:
        next_steps.append(f"У {unknown_reminders} напоминаний исход отправки неизвестен; автоматического повтора нет во избежание дублей")
    return bounded_result({
        "status": "ok",
        "timezone": tz_name(ctx.tz), "now_local": now.replace(microsecond=0).isoformat(), "today": now.date().isoformat(),
        "weekday": WEEKDAY_LABELS[now.weekday()],
        "accounts": [{"id": a["id"], "provider": a["provider"], "alias": a["alias"], "status": a["status"], "last_sync": a.get("last_sync"),
                      'login': a.get('login') or '', **account_details.get(a['id'], {}),
                      "last_error": (a.get("last_error") or "")[:1200],   # the host's sign-in sentence and Calendar's note fit whole
                      **({"adapter_error": ctx.providers.errors[a["id"]][:160], 'status': 'unavailable',
                          'last_error': ctx.providers.errors[a['id']][:160]} if ctx.providers.errors.get(a["id"]) else {})} for a in accounts],
        "calendars": [{"id": c["id"], "name": c["name"], "account_id": c["account_id"], "provider": c["provider"], "writable": bool(c["writable"]),
                       "visible": bool(c["role_visible"]), "busy_source": bool(c["role_busy"]), "publish_busy": bool(c["role_publish"]),
                       "publish_mode": c["publish_mode"], "default": bool(c["is_default"]), 'sync_warning': sync_warnings[c['id']]} for c in cals],
        "events_complete": not today_failed, "unexpanded_series": today_failed,
        "events_today": len([o for o in today if o.get("visibility") != VISIBILITY_HIDDEN]),
        "hidden_today": len([o for o in today if o.get("visibility") == VISIBILITY_HIDDEN]),
        "pending_writes": counts.get("pending", 0), "conflicts": counts.get("conflict", 0), "failed_writes": counts.get("failed", 0),
        'uncertain_writes': counts.get('uncertain', 0),
        'calendar_operations': [{'request_id': row['id'], 'state': row['state'], 'account_id': row['account_id'],
                                 'calendar_id': row['calendar_id'], 'result': json.loads(row['result_json'])}
                                for row in st.calendar_operations()],
        "reminders": {"rules": rem.get_rules(st), 'modes': st.get_setting(rem.MODE_KEY) or {}, "channel": channel, "upcoming": rem.upcoming(st, ctx.tz, limit=5),
                      "unknown_count": unknown_reminders},
        "settings": {"working_hours": st.get_setting("working_hours") or "09:00-19:00", "preferences": st.get_setting("preferences") or "",
                     'public_base_url': st.get_setting('public_base_url') or '', 'full_preferences': 'cal_settings(action=get)',
                     "busy_publish_set": [c["id"] for c in cals if c["role_publish"]]},
        'connection_options': {'google_client_configured': bool(gp.client_credentials(ctx.secrets)[0]), 'caldav_form': True,
                               'google_sign_in': sign_in},
        "companion": ctx.companion_health(),
        "link_issues": st.link_issues(),
        "next_step": next_steps + _companion_secret_gap(ctx),
        "hint": "Времена — ISO 8601 с offset владельца; «сегодня/завтра» считай от now_local. Скрытые (служебные) события — распорядок владельца, их видно тебе, а в виджете по переключателю.",
    })


def _companion_secret_gap(ctx: Context) -> List[str]:
    """The companion inherits granted secrets at spawn; a newly added key needs a skill restart (toggle off/on)."""
    health = ctx.companion_health()
    seen = health.get("secrets_present") or {}
    missing = [k for k in ('YANDEX_CALDAV_ACCOUNTS', 'CALENDAR_TOKEN_KEY') if ctx.secrets.get(k) and seen and not seen.get(k)]
    if missing:
        return [f"Фоновый процесс ещё не видит секреты {', '.join(missing)}: выключи и включи скилл calendar в Skills (toggle), чтобы он перезапустился"]
    return []


def cal_events(ctx: Context, start: str = "", end: str = "", calendars: Any = None, query: str = "", id: str = "",
               include_hidden: bool = True, limit: int = MAX_EVENTS, offset: int = 0, **kwargs) -> str:
    st = ctx.store
    if id:
        base, occ = ops._series_id(str(id))
        row = st.get_event(base)
        if row is None or (row.get('deleted_at') and row.get('sync_state') != 'conflict' and row.get('link_state') != links.MISSING):
            return json_dumps({"status": "not_found", "message": f"событие {id} не найдено"})
        overrides = ops.series_overrides(st, row['calendar_id'])
        try:
            master, occ = ops.resolve_occurrence(st, row, occ, read_cancelled=True)
            if not occ and master['id'] != row['id'] and not row.get('master_id'):
                row, base = master, master['id']   # one date of a series that is still its own kept record: that record
        except ValueError:
            parent = st.get_event(row['master_id']) if not occ and row.get('master_id') else None
            if parent and not parent.get('deleted_at') and any(
                    exc['id'] == base and exc.get('_crossed_google_date') and not ops._withdrawn(exc)
                    for exc in overrides(parent['id'])):
                master, occ = parent, row['recurrence_id']  # read the exact retained record, never redirect a write
            elif not occ and row.get('master_id') and row.get('sync_state') in ('conflict', 'failed'):
                # A failed structural command may leave an old occurrence key.
                # Its stable stored ID still names the comparison the owner needs.
                master, occ = row, ''
            else:
                return json_dumps({"status": "not_found", "message": f"событие {id} не найдено"})
        out = event_public(row, ctx.tz, compact=False)
        if row.get('link_group_id'):
            out['link'] = links.inspect(st, master)
        if occ:
            exception = next((e for e in overrides(master["id"]) if e.get("recurrence_id") == occ), None)
            if exception and exception.get('_projected_suppression'):
                return json_dumps({'status': 'not_found', 'message': 'Этот адрес больше не обозначает отдельную дату. '
                                   'Открой актуальную запись из списка событий за нужный день.'})
            effective_row = {**master, **exception} if exception else master
            effective = (calendar_time(effective_row, exception['start_utc'], ctx.tz)
                         if exception and exception.get('start_utc') else ops.series_slot_time(master, occ, ctx.tz))
            if effective is not None:
                effective = effective.astimezone(timezone.utc)
            failed = {}
            live = [o for o in ops.expand([master], effective - timedelta(minutes=1), effective + timedelta(days=2),
                                          overrides, owner_tz=ctx.tz, strict=True, failed=failed)
                    if o.get("occurrence_start_utc") == occ] if effective else []
            if failed:
                return json_dumps({'status': 'error', 'events_complete': False, 'unexpanded_series': failed, 'event': out})
            if live:
                address = base if exception and exception.get('_crossed_google_date') else f"{master['id']}@{occ}"
                out.update(event_public({**master, **live[0], 'id': address}, ctx.tz, compact=False))
            elif exception and exception.get('status') == 'cancelled':
                out.update(event_public({**effective_row, 'id': f"{master['id']}@{occ}"}, ctx.tz, compact=False))
            else:
                return json_dumps({'status': 'not_found', 'message': 'вхождение отсутствует в расписании'})
            out['series_id'] = master['id']
            out['occurrence_start'] = out['start']
        google: Dict[str, Any] = {}
        if row.get('provider') == PROVIDER_GOOGLE:
            shown = (exception or master) if occ else row
            google = {key: value for key, value in _google_links(st, shown, _creation(st, master['id'])).items() if value}
            if ops.google_calendar_deleted(st, row['calendar_id']):
                out['calendar_deleted'] = True
        out["assignments"] = [{"calendar_id": m["calendar_id"], "calendar_name": m.get("calendar_name"), "event_id": m["id"],
                               "sync_state": m.get("sync_state"), **({"calendar_deleted": True} if ops.google_calendar_deleted(st, m["calendar_id"]) else {})} for m in st.group_masters(row.get("link_group_id") or "")] if row.get("link_group_id") else []
        out["intents"] = [{"kind": i["kind"], "state": i["state"], "attempts": i["attempts"], "result": i.get("result_json")} for i in st.intents_for_event(base)[-5:]]
        inspection = conflict_ops.inspect(ctx, str(id) if occ else base)
        if inspection.get('status') != 'not_conflicted':
            out['conflict'] = inspection
        if inspection.get('provider_gone'):   # read from Google just now
            google = {'google_meet': GONE} if google.get('google_meet') else {}
        out.update(google)
        result = {'status': 'ok', 'event': out}
        if len(json_dumps(result)) > 14000 and out.get('conflict'):
            # A shortened comparison must not carry an approval token.
            out['conflict'].pop('resolution_token', None)
            out['conflict']['comparison_incomplete'] = True
        return bounded_result(result) if out.get('conflict') else json_dumps(result)
    try:
        s, e = ctx.parse_range(start, end)
    except ValueError as exc:
        return json_dumps({'status': 'error', 'message': str(exc)})
    cal_ids: Optional[List[str]] = None
    if calendars:
        cal_ids, err = ctx.resolve_calendars(calendars)
        if err:
            return json_dumps({"status": "error", "message": err})
    failed = {}
    occs = ctx.occurrences(s, e, cal_ids, include_hidden=_bool(include_hidden, True), strict=True, failed=failed)
    if query:
        q = str(query).lower()
        occs = [o for o in occs if q in (o.get("title") or "").lower() or q in (o.get("description") or "").lower() or q in (o.get("location") or "").lower()]
    total = len(occs)
    offset = max(0, _int(offset, 0))
    limit = max(1, min(_int(limit, MAX_EVENTS), MAX_EVENTS))
    page = occs[offset:offset + limit]
    result = {
        "status": "ok", "timezone": tz_name(ctx.tz), "range": {"start": iso_local(s, ctx.tz), "end": iso_local(e, ctx.tz)},
        "events": [event_public(o, ctx.tz) for o in page], "conflicts": _conflicts(page), "total": total,
        "events_complete": not failed, "unexpanded_series": failed,
        "next_offset": offset + len(page) if offset + len(page) < total else None,
    }
    while True:
        text = json_dumps(result)
        if len(text) <= TOOL_RESULT_LIMIT:
            return text
        if len(page) <= 1:
            return json_dumps({'status': 'error', 'message': 'Событие не помещается в страницу; прочитай его отдельно через cal_events(id=event_id).',
                               'event_id': page[0]['id'] if page else '', 'total': total, 'next_offset': offset})
        # Fit the complete envelope and only real row prefixes: generic nested
        # shrinking can replace an event with a marker and advance past it.
        result.setdefault('total_events', len(page))
        page = page[:-1]
        result['events'].pop()
        result.update(truncated=True, truncated_key='events')
        result['conflicts'] = _conflicts(page)
        result['next_offset'] = offset + len(page) if offset + len(page) < total else None



def _conflicts(occs: Sequence[Dict[str, Any]]) -> List[List[str]]:
    hard = [o for o in occs if (o.get("availability") or AVAIL_BUSY) == AVAIL_BUSY and str(o.get("status") or "") != "cancelled"]
    out: List[List[str]] = []
    for i, a in enumerate(hard):
        for b in hard[i + 1:]:
            if a.get("link_group_id") and a.get("link_group_id") == b.get("link_group_id"):
                continue
            sa, ea, sb, eb = parse_stored(a["start_utc"]), parse_stored(a["end_utc"]), parse_stored(b["start_utc"]), parse_stored(b["end_utc"])
            if sa and ea and sb and eb and sa < eb and sb < ea:
                out.append([a["id"], b["id"]])
    return out[:20]


def _spec_from_args(ctx: Context, start: Any, end: Any, duration_min: Any, all_day: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    try:
        s, is_date = parse_input(start, ctx.tz)
        e, _ = parse_input(end, ctx.tz)
    except ValueError as exc:
        return None, str(exc)
    if s is None:
        return None, "нужно время начала в ISO 8601, например 2026-09-26T16:00 (без offset = местное время владельца)"
    all_day = _bool(all_day, is_date)
    if all_day:
        s = s.astimezone(ctx.tz).replace(hour=0, minute=0, second=0, microsecond=0)
        if e is None or e <= s:
            e = s + timedelta(days=1)
        else:
            e = e.astimezone(ctx.tz).replace(hour=0, minute=0, second=0, microsecond=0)
            if e <= s:
                e = s + timedelta(days=1)
    elif e is None or e <= s:
        e = s + timedelta(minutes=max(5, _int(duration_min, 60)))
    return {"start_utc": iso_utc(s), "end_utc": iso_utc(e), "all_day": all_day, "tz": tz_name(ctx.tz)}, ""


def _update_times(ctx, row, occurrence, *, start='', end='', duration=None, all_day=None, scope=SCOPE_THIS):
    """Project edit fields and retain any computed wall duration separately from UTC."""
    if row.get('master_id'):
        exception, occurrence = row, row['recurrence_id']
        row = ctx.store.get_event(row['master_id'])
    else:
        exception = next(iter(ctx.store.exceptions_for(row['id'], slots=(occurrence,))), None) if occurrence else None
    effective = exception or row
    original = effective['start_utc'] if exception else occurrence or row['start_utc']
    new_start, is_date = parse_input(start, ctx.tz)
    civil = bool(effective.get('all_day')) and all_day is not False or all_day is True or all_day is None and is_date
    floating = not civil and event_time_kind(effective) == 'floating'
    old_start = parse_stored(original) if civil else ops.routine_time(effective, original, ctx.tz)
    if scope == SCOPE_ALL and floating and occurrence and exception is None:
        old_start = ops.series_slot_time(row, occurrence, ctx.tz)
    new_start = new_start or old_start
    new_end, _ = parse_input(end, ctx.tz, None)
    if not civil and new_end is not None and ops.nonexistent_wall(new_end):
        raise ValueError(f'Calendar end {new_end:%Y-%m-%d %H:%M} does not exist in {new_end.tzinfo}. Choose another end.')
    if civil:
        zone = get_tz(effective.get('tz') or row.get('tz') or '')
        if start:
            new_start = datetime.combine(new_start.astimezone(ctx.tz).date(), datetime.min.time(), tzinfo=zone)
        if end:
            new_end = datetime.combine(new_end.astimezone(ctx.tz).date(), datetime.min.time(), tzinfo=zone)
    changes = {}
    if start or scope != SCOPE_FOLLOWING:
        changes['start_utc'] = iso_utc(new_start)
    series_start_only = (scope in (SCOPE_ALL, SCOPE_FOLLOWING) and start and new_end is None and duration is None
                         and has_recurrence(row) and civil == bool(effective.get('all_day'))
                         and (all_day is None or _bool(all_day, is_date) == bool(row.get('all_day'))))
    if all_day is not None or is_date and not series_start_only:
        changes['all_day'] = _bool(all_day, is_date)
    if series_start_only:
        # A start-only move does not inherit the addressed exception's span or clock kind.
        return changes, None
    if duration is not None and new_end is None:
        new_end = ops._end_at(new_start, duration, 'floating', ctx.tz) if floating else new_start + duration
    if floating:
        if new_end is None or new_end.astimezone(timezone.utc) <= new_start.astimezone(timezone.utc):
            new_end = ops._occurrence_end(effective, new_start, ctx.tz)
            if duration is None and start and scope in (SCOPE_ALL, SCOPE_FOLLOWING):
                zone = get_tz(effective.get('tz') or '')
                duration = ops._event_duration(parse_stored(effective['start_utc']), parse_stored(effective['end_utc']),
                                               'floating', zone)
    elif new_end is None or new_end <= new_start:
        new_end = ops._occurrence_end(effective, new_start) if civil else new_start + (
            parse_stored(effective['end_utc']) - parse_stored(effective['start_utc']))
    changes['end_utc'] = iso_utc(new_end)
    return changes, duration


LET_GO = {'status': 'unknown', 'message': 'Событие убрано здесь по выбору provider, пока Google его не показывал (404); отмена в Google не подтверждена. '
                                          'Прежде чем создавать встречу заново, проверь её в Google.'}
GONE = {'status': 'cancelled', 'message': 'Событие удалено, отменено или удаляется; его ссылка больше не предлагается.'}


def _deletion(store, row) -> Tuple[str, str]:
    """The owner's last command for this event when that is its deletion: ``going``, ``refused`` (the event stays) or
    ``disputed`` (it may still be there), and why."""
    last = next((i for i in reversed(store.intents_for_event(row['id'])) if i['state'] != 'resolved'), None) if row else None
    if last is None or last['kind'] != 'delete':
        return '', ''
    why = json.loads(last['result_json'] or '{}').get('error') or 'причина не указана'
    if last['state'] == 'failed' and not store.unknown_delivery(last):
        return 'refused', 'удаление отклонено, событие осталось: ' + why
    if last['state'] in ('failed', 'conflict', 'uncertain'):
        return 'disputed', 'удаление не подтверждено, событие может оставаться в Google: ' + why + '; сравни версии через cal_events по id'
    return 'going', ''


def _leaving(store, row) -> str:
    """``deleted`` or ``pending_delete`` for an event that is gone or going, '' for one that stays or may stay."""
    if row is None or row.get('deleted_at') or row.get('status') == 'cancelled' or ops.google_calendar_deleted(store, row['calendar_id']):
        return 'deleted'
    deletion, _ = _deletion(store, row)
    if deletion in ('refused', 'disputed'):
        return ''
    if row.get('sync_state') == 'pending_delete' or deletion:
        return 'pending_delete'
    return _leaving(store, store.get_event(row['master_id'])) if row.get('master_id') else ''


def _let_go(store, event_id) -> bool:
    """Whether the owner last closed this event as absent on a 404, which is not Google's word that it is cancelled."""
    last = store.intents_for_event(event_id)[-1:]
    return bool(last) and last[0]['state'] == 'resolved' and json.loads(last[0]['result_json'] or '{}').get('absence') == 'unconfirmed'


def _in_conflict(store, row) -> bool:
    return row['sync_state'] == 'conflict' or any(store.needs_reconciliation(i) for i in store.intents_for_event(row['id'])) or any(
        _deletion(store, store.get_event(owner))[0] == 'disputed' for owner in (row['id'], row.get('master_id')) if owner)


def _creation(store, event_id) -> Optional[Dict[str, Any]]:
    """The creation that answers for an event: a conflict resolution or an edited draft continues it under a new intent."""
    births = [i for i in store.intents_for_event(event_id) if i['kind'] == 'create']
    return next((i for i in reversed(births) if i['state'] != 'resolved'), births[-1] if births else None)


def _unanswered_meet(store, birth) -> Dict[str, str]:
    """The Meet of a creation whose Google object this store does not hold, by what is known about its last attempt."""
    state, result = birth['state'], json.loads(birth['result_json'] or '{}')
    if result.get('reason') == 'cancelled':
        return {'status': 'cancelled', 'message': 'Событие с этим Meet уже отменено в Google; заново оно не создано.'}
    if result.get('reason') == 'edited_dates':
        return {'status': 'failed', 'message': 'Событие ' + result['error'] + '.'}
    if result.get('outcome') == 'hold_for_review':
        return {'status': 'pending', 'message': 'Событие не отправлено: вход в аккаунт не подтверждён, создание ждёт решения (cal_events по id).'}
    if state in ('conflict', 'uncertain'):
        return {'status': 'unknown', 'message': 'Не подтверждено, что стало с событием в Google; сравни версии через cal_events по id.'}
    if store.unknown_delivery(birth) or birth['lease_owner']:   # a leased attempt may be on the wire
        return {'status': 'unknown', 'message': 'Ответ Google о событии и Meet не получен; отправка повторится по тому же адресу события, итог покажет этот же вызов.'}
    if state == 'pending':
        return {'status': 'pending', 'message': 'Событие ещё не отправлено в Google; Meet запрошен вместе с ним.'}
    if result.get('outcome') == 'withdrawn':
        return {'status': 'failed', 'message': 'Событие не отправлено: аккаунт отключили раньше; Meet не создан.'}
    if state == 'failed':
        return {'status': 'failed', 'message': 'Создать событие в Google не удалось, Meet не создан.'}
    return {'status': 'unknown', 'message': 'Последний ответ Google о событии ещё не прочитан; ссылка появится после синхронизации.'}


def _google_links(store, row, birth) -> Dict[str, Any]:
    """An event's Google page and Meet as this store last accepted them; reading them asks Google nothing.

    ``birth`` is its creation here, if any. An event that asked for no Meet shows only a ready one added elsewhere. An
    event that is gone or being deleted offers no link at all, and one in conflict with Google no Meet link: what was
    accepted last is exactly what is in doubt."""
    own = birth is not None and bool(json.loads(birth['payload_json']).get('google_meet'))
    if _leaving(store, row):
        url, meet = '', LET_GO if row and _let_go(store, row['id']) else GONE
    else:
        source = store.native_cache_source(row)
        native = json.loads(source['raw_payload']) if source else {}
        meet = google_meet_outcome(native, own) or (_unanswered_meet(store, birth) if own else {})
        if native and meet.get('status') != 'cancelled' and _in_conflict(store, row):
            meet = {'status': 'unknown', 'message': 'Событие расходится с Google, прежняя ссылка не подтверждена; сравни версии через cal_events по id.'}
        url = '' if meet.get('status') == 'cancelled' else str(native.get('htmlLink') or '')
    return {'event_url': url, 'google_meet': meet if own or meet.get('status') == 'ready' else None}


def _created_status(statuses) -> str:
    """One word for a creation in several calendars; ``assignments`` beside it name each of them."""
    status = "created" if statuses <= {"done"} else ("pending" if "pending" in statuses else ("conflict" if "conflict" in statuses else "created_partially" if 'done' in statuses else "failed"))
    if 'uncertain' in statuses:
        status = 'created_partially' if 'done' in statuses else 'uncertain'
    return status


def _destination_state(store, item) -> Dict[str, Any]:
    """What one calendar of a stored Meet command holds now; a calendar that never took the event keeps its refusal."""
    if not item.get('event_id'):
        return item
    row = store.get_event(item['event_id'])
    status, birth, message = _leaving(store, row), _creation(store, item['event_id']), ''
    if birth and not status and birth['state'] != 'done':
        result = json.loads(birth['result_json'] or '{}')
        status = birth['state']
        message = (result.get('error') or (result.get('previous') or {}).get('error') or result.get('message') or result.get('note') or '')
        if result.get('outcome') == 'withdrawn':
            status, message = 'failed', 'не отправлено: аккаунт отключили раньше'
        elif result.get('outcome') == 'hold_for_review':
            message = 'не отправлено: вход в аккаунт не подтверждён, ждёт решения'
        elif status == 'resolved':   # the owner kept the provider's version of it
            status, message = 'done', ''
    if status in ('', 'done') and _in_conflict(store, row):
        status, message = 'conflict', _deletion(store, row)[1] or 'создано, но позднее разошлось с Google; сравни версии через cal_events по id'
    message = message or _deletion(store, row)[1]
    return {**item, 'status': status or 'done', **({'message': message} if message else {})}


def _meet_receipt(ctx, prior) -> Dict[str, Any]:
    """The state of a stored Meet creation; its first answer and every repeat are read here, from one snapshot."""
    with ctx.store.read_snapshot() as store:
        assignments = [_destination_state(store, item) for item in json.loads(prior['payload_json'])['assignments']]
        row = store.get_event(prior['event_id'])
        google = _google_links(store, row, _creation(store, prior['event_id']))
    status = assignments[0]['status']   # the primary, the event that carries the Meet
    if status == 'deleted':
        message = LET_GO['message'] if google['google_meet'] == LET_GO else 'События по этому request_id больше нет: оно удалено или отменено; заново оно не создано.'
    elif status == 'pending_delete':
        message = 'Событие по этому request_id удаляется, Google удаление ещё не подтвердил; заново оно не создано.'
    else:   # a copy the owner removed later says nothing about the creation
        status = _created_status({item['status'] for item in assignments} - {'deleted', 'pending_delete'})
        message = _assignment_message("Не создано" if status == 'failed' else "Создано", row, assignments, ctx.tz)
        kept = [f"{item.get('calendar_name') or item['calendar_id']} (event_id {item['event_id']}" + (', исход не подтверждён)' if item['status'] in ('conflict', 'uncertain') else ')')
                for item in assignments[1:] if item['status'] in ('done', 'pending', 'conflict', 'uncertain')]
        if assignments[0]['status'] == 'failed' and kept:
            message = 'Встреча с Meet не создана: ' + (assignments[0].get('message') or 'отказ Google') + '. Есть только копии без ссылки: ' + \
                      ', '.join(kept) + '. Удали их через cal_delete или повтори создание правкой основного события.'
    return {'status': status, 'message': message, 'request_id': prior['id'], 'event_id': prior['event_id'], 'calendar_id': prior['calendar_id'],
            'event': None if status == 'deleted' else event_public(row, ctx.tz, compact=False), **google, 'assignments': assignments}


def _meet_replay(ctx, prior, request) -> str:
    """Answer a repeated Meet request from its stored creation. Nothing is resolved, staged or sent again."""
    asked = json.loads(prior['payload_json']).get('request')
    if prior['kind'] != 'create' or 'assignments' not in json.loads(prior['payload_json']):   # cal_manage takes any request_id
        return json_dumps({'status': 'request_id_conflict', 'request_id': prior['id'],
                           'message': 'Этот request_id занят другой операцией, не созданием события; здесь ничего не создано. Сделай новый предпросмотр без request_id.'})
    receipt = _meet_receipt(ctx, prior)
    if asked == request:
        return bounded_result({**receipt, 'replayed': True, 'message': receipt['message'] if receipt['status'] in ('deleted', 'pending_delete') else
                               'Повтор прежнего запроса, второе событие не создано. ' + receipt['message']})
    return bounded_result({'status': 'request_id_conflict', 'request_id': prior['id'], 'existing': receipt,
                           'changed_arguments': ['google_meet'] if request is None else [k for k in asked if asked[k] != request[k]],
                           'message': 'По этому request_id уже записано событие с другими аргументами: его состояние в existing, второе не создано. '
                                      'Чтобы изменить его, вызови cal_update с его event_id; новый предпросмотр без request_id нужен, только если просят ещё одно событие.'})


def cal_create(ctx: Context, title: str = "", start: str = "", end: str = "", duration_min: int = 60, all_day: bool = False,
               calendars: Any = None, hidden: bool = False, availability: str = "", description: str = "", location: str = "",
               attendees: Any = None, send_invites: bool = False, reminders: Any = None, rrule: str = "", confirm: bool = False,
               google_meet: bool = False, request_id: str = "", **kwargs) -> str:
    meet, given = _bool(google_meet), str(request_id or "").strip()
    request_id = given if ops.MEET_KEY.fullmatch(given) else ""   # any other word is never looked up, repeated or accepted
    # The caller's own words, before any date or calendar is resolved: a later repeat is compared with exactly these.
    request = json.loads(json_dumps({
        "title": title, "start": start, "end": end, "duration_min": duration_min, "all_day": all_day, "calendars": calendars, "hidden": hidden,
        "availability": availability, "description": description, "location": location, "attendees": attendees, "send_invites": send_invites,
        "reminders": reminders, "rrule": rrule})) if meet else None
    prior = ctx.store.get_intent(request_id) if request_id else None
    if prior:
        return _meet_replay(ctx, prior, request)
    if given and not meet:
        return json_dumps({"status": "error", "message": "request_id работает только вместе с google_meet=true; ничего не создано"})
    if not str(title or "").strip():
        return json_dumps({"status": "error", "message": "нужно название события"})
    spec, err = _spec_from_args(ctx, start, end, duration_min, all_day)
    if err:
        return json_dumps({"status": "error", "message": err})
    try:
        rrule = ops.validate_rrule(rrule, spec["start_utc"], spec["tz"])
    except ValueError as exc:
        return json_dumps({"status": "error", "message": str(exc)})
    cal_ids, err = ctx.resolve_calendars(calendars)
    if err:
        return json_dumps({"status": "error", "message": err})
    if meet and not cal_ids:
        return json_dumps({"status": "error", "message": "Выбери календарь Google для события с Meet. Ничего не создано."})
    refusal = ops.meet_calendar_error(ctx.store, cal_ids[0]) if meet else ""
    if refusal:
        return json_dumps({"status": "error", "message": refusal})
    avail = str(availability or "").lower() or (AVAIL_SOFT if _bool(hidden) and "обычно" in str(title).lower() else AVAIL_BUSY)
    if avail not in (AVAIL_BUSY, AVAIL_FREE, AVAIL_SOFT):
        avail = AVAIL_BUSY
    spec.update({"title": str(title).strip(), "calendar_ids": cal_ids, "visibility": VISIBILITY_HIDDEN if _bool(hidden) else VISIBILITY_SHOWN,
                 "availability": avail, "description": str(description or ""), "location": str(location or ""),
                 "attendees": [{"email": str(a).strip()} if not isinstance(a, dict) else a for a in _list(attendees)],
                 "send_invites": _bool(send_invites), "reminders": None if reminders is None else [_int(x, 0) for x in _list(reminders)], "rrule": str(rrule or "").strip()})
    places = ops.meet_destinations(ctx.store, cal_ids) if meet else []
    names = [place["calendar_name"] for place in places] if meet else [ctx.store.get_calendar(c)["name"] for c in cal_ids]
    unkeyed = meet and _bool(confirm) and not request_id
    if unkeyed or not _bool(confirm):
        asks = {"status": "argument_required", "argument": "request_id",
                "message": ("Ничего не создано: такой request_id предпросмотр не выдавал, он отброшен. " if given else "Ничего не создано: для Google Meet нужен request_id предпросмотра. ")
                + "Проверь preview и destinations и повтори те же аргументы с request_id из этого ответа."
                } if unkeyed else {"status": "needs_confirm", "message": CONFIRM_MESSAGE}
        shown = {"title": str(title)[:300], "start": iso_local(spec["start_utc"], ctx.tz), "end": iso_local(spec["end_utc"], ctx.tz)}
        if meet:   # request_id is bound to all of this
            shown.update({"timezone": spec["tz"], "availability": avail, **{k: spec[k][:300] if isinstance(spec[k], str) else spec[k] for k in
                          ("visibility", "all_day", "description", "location", "attendees", "send_invites", "reminders", "rrule") if spec[k] or spec[k] == [] and k == "reminders"}})
        return bounded_result({**asks, "target_calendars": names,
                               **({"google_meet": {"calendar_id": cal_ids[0]}, "destinations": places, "request_id": ops.meet_request_id(places, spec, request_id)} if meet else {}),
                               "preview": shown})
    if meet:
        spec["google_meet"] = {"request_id": request_id, "request": request}
    result = ops.create_event(ctx.store, ctx.providers, spec)
    if result.get("prior_intent"):   # another process staged this request_id after the check above
        return _meet_replay(ctx, result["prior_intent"], request)
    if result.get("refusal"):
        return json_dumps({"status": "error", "message": result["refusal"]})
    if result.get("unbound"):   # the preview of this request_id showed something else: show what would be created now
        shown = json.loads(cal_create(ctx, **request, google_meet=True))
        if shown["status"] == "needs_confirm":
            shown["message"] = "Ничего не создано: с этим request_id показывали другое — отличаются время, содержание, гости или календари. Проверь preview и destinations и подтверди их с новым request_id."
        return bounded_result(shown)
    ev = result["event"]
    if ev is None:
        return bounded_result({"status": "error", "message": "ни один календарь не принял событие", "assignments": result["assignments"]})
    s, e = parse_stored(ev["start_utc"]), parse_stored(ev["end_utc"])
    overlap_failed = {}
    overlaps = [event_public(o, ctx.tz) for o in ctx.occurrences(s, e, strict=True, failed=overlap_failed) if o.get("id") != ev["id"] and (o.get("availability") or AVAIL_BUSY) == AVAIL_BUSY
                and o.get("link_group_id", "") != (ev.get("link_group_id") or "x")][:5]
    warning = _plan_reminders(ctx)
    status = _created_status({a["status"] for a in result["assignments"]})
    page = _google_links(ctx.store, ev, None)['event_url'] if ev.get('provider') == PROVIDER_GOOGLE else ''   # from Google's own answer to the write
    return bounded_result({"status": status, "message": _assignment_message("Не создано" if status == 'failed' else "Создано", ev, result["assignments"], ctx.tz),
                           "event": event_public(ev, ctx.tz, compact=False), "assignments": result["assignments"], **({"event_url": page} if page else {}),
                           **(_meet_receipt(ctx, ctx.store.get_intent(request_id)) if meet else {}),
                           "overlaps": overlaps, 'overlaps_complete': not overlap_failed, 'unexpanded_series': overlap_failed,
                           **({"warning": warning} if warning else {})})


def _meet_left_behind(store, row, scope) -> str:
    """«From this date on» becomes a new Google series, and no conference is carried over to it."""
    if scope != SCOPE_FOLLOWING:
        return ''
    row = store.get_event(row.get('master_id') or row['id']) or row   # an edited date is addressed by its own ID too
    copies = links.followers(store, row)
    kept = ops._read_only_preflight(store, copies, []) | {copy['id'] for copy in copies if store.delete_requested(copy['id'])}
    for series in (row, *(copy for copy in copies if copy['id'] not in kept)):   # the copies that follow this series are split with it
        meet = _google_links(store, series, _creation(store, series['id']))['google_meet'] if series.get('provider') == PROVIDER_GOOGLE else None
        if meet and meet['status'] not in ('failed', 'cancelled'):
            where = f" в календаре «{series.get('calendar_name') or series['calendar_id']}»" if series['id'] != row['id'] else ''
            return f'даты начиная с выбранной станут отдельной серией Google{where} без ссылки Meet; прежняя ссылка действует только для дат до неё, если они есть'
    return ''


def _series_binding(store, row, scope: str = SCOPE_ALL) -> Dict[str, str]:
    """A waiting Google date can also change the slot in its series' following copies."""
    if scope in (SCOPE_ALL, SCOPE_FOLLOWING) or (not row.get('master_id') and (row.get('kept_master') or ops.held_series(row))):
        return {'expected_series_id': ops.series_command_binding(store, row)}
    return {}


def _series_refusal(given: str, applied: bool = False) -> Dict[str, str]:
    """The answer to a confirmation whose series name is missing or stale: nothing (after an applied edit, nothing more) changed."""
    head = 'Назначение календарей не изменилось. Первое изменение уже обработано. ' if applied else 'Ничего не изменено. '
    if given:
        return {'status': 'error', 'message': head + 'Серия этой даты изменилась и не совпадает с expected_series_id: '
                                                     'повтори предпросмотр и подтверди с его expected_series_id.'}
    return {'status': 'argument_required', 'argument': 'expected_series_id',
            'message': head + 'Синхронизация может сменить серию этой полученной даты Google: сделай предпросмотр '
                              '(confirm=false) и передай его expected_series_id вместе с confirm=true.'}


def cal_update(ctx: Context, id: str = "", start: str = "", end: str = "", duration_min: Any = None, all_day: Any = None, title: str = "",
               description: Any = None, location: Any = None, hidden: Any = None, availability: str = "", calendars: Any = None,
               attendees: Any = None, reminders: Any = None, rrule: Any = None, response: str = "", scope: str = SCOPE_THIS,
               send_updates: bool = False, confirm: bool = False, resolution: str = '', resolution_token: str = '', link_action: str = '',
               expected_series_id: Any = None, **kwargs) -> str:
    if link_action:
        base = ops._series_id(str(id))[0]
        row = ctx.store.get_event(base)
        if row is None:
            return json_dumps({'status': 'not_found'})
        if any((start, end, title, calendars, response, resolution, resolution_token)) or any(
                value is not None for value in (duration_min, all_day, description, location, hidden, attendees, reminders, rrule)):
            return json_dumps({'status': 'error', 'message': 'link_action применяется отдельно от изменения содержания'})
        if not _bool(confirm):
            return bounded_result({'status': 'needs_confirm', 'message': CONFIRM_MESSAGE, 'event': event_public(row, ctx.tz),
                                   'link_action': link_action, 'scope': scope, 'link': links.inspect(ctx.store, row),
                                   **_series_binding(ctx.store, row)})
        # Every link action, also a one-date Follow, names the series its preview showed: a sync that attached the date
        # to a series, moved it or released it would make the same command reach another series or none.
        binding = '' if expected_series_id is None else str(expected_series_id)
        try:
            result = ops.link_event(ctx.store, ctx.providers, str(id), str(link_action), scope=scope, expected_series_id=binding)
        except ops.StaleSeriesBinding:
            if expected_series_id is not None:
                raise   # a stale name: the widget's command answers 409, the registered tool an error
            return json_dumps(_series_refusal(''))
        warning = _plan_reminders(ctx) if result.get('status') in ('ok', 'partial') else ''
        return bounded_result({**result, **({'warning': warning} if warning else {})})
    if resolution or resolution_token:
        if not id:
            return json_dumps({'status':'error', 'message':'нужен id выбранной копии'})
        if any((start, end, title, availability, calendars, response, send_updates, scope != SCOPE_THIS)) or any(
                v is not None for v in (duration_min, all_day, description, location, hidden, attendees, reminders, rrule)) \
                or expected_series_id is not None or kwargs:
            return json_dumps({'status':'error', 'message':'resolution применяется отдельно, без новых изменений'})
        if not _bool(confirm):
            return json_dumps({'status':'needs_confirm', 'message':CONFIRM_MESSAGE})
        result = conflict_ops.resolve(ctx, str(id), str(resolution), str(resolution_token))
        warning = _plan_reminders(ctx) if result.get('status') in ('resolved','pending') else ''
        return bounded_result({**result, **({'warning':warning} if warning else {})})
    if not id:
        return json_dumps({"status": "error", "message": "нужен id события (из cal_events)"})
    base, occ = ops._series_id(str(id))
    row = ctx.store.get_event(base)
    if row is None or row.get("deleted_at"):
        return json_dumps({"status": "not_found", "message": f"событие {id} не найдено"})
    scope = str(scope or SCOPE_THIS).lower()
    if scope not in SCOPES:
        return json_dumps({"status": "error", "message": "scope: this | following | all"})
    addressed_row = row
    try:
        row, occ = ops.addressed(ctx.store, row, occ, scope)   # times, checks and previews of the date that is addressed
    except ValueError as exc:
        return json_dumps({"status": "error", "message": str(exc)})
    if has_recurrence(row) and not occ and scope == SCOPE_THIS:
        return json_dumps({"status": "ambiguous", "message": "это повторяющееся событие: укажи id конкретного вхождения (…@дата) для одной даты, "
                                                                "scope='all' для всей серии или scope='following' с id вхождения — «начиная с этой даты»"})
    if scope == SCOPE_FOLLOWING and not occ and not row.get("master_id"):
        return json_dumps({"status": "error", "message": "scope='following' требует id вхождения (…@дата): с какой даты менять"})
    if ops.edit_refusal(ctx.store, row, occ, scope):
        return json_dumps({"status": "error", "message": ops.edit_refusal(ctx.store, row, occ, scope)})
    changes: Dict[str, Any] = {}
    duration = timedelta(minutes=max(5, _int(duration_min, 60))) if duration_min is not None and not str(end or '').strip() else None
    if start or end or duration_min is not None or all_day is not None:
        try:
            times, duration = _update_times(ctx, row, occ, start=start, end=end, duration=duration, all_day=all_day, scope=scope)
            changes.update(times)
        except ValueError as exc:
            return json_dumps({'status': 'error', 'message': str(exc)})
    if title not in (None, ""):
        changes["title"] = str(title)
    for key, value in (("description", description), ("location", location)):
        if value is not None:
            changes[key] = str(value)   # "" is an explicit «clear it»
    if hidden is not None:
        changes["visibility"] = VISIBILITY_HIDDEN if _bool(hidden) else VISIBILITY_SHOWN
    if availability:
        changes["availability"] = str(availability).lower()
    if attendees is not None:
        changes["attendees"] = [{"email": str(a).strip()} if not isinstance(a, dict) else a for a in _list(attendees)]
    if reminders is not None and not (isinstance(reminders, str) and not reminders.strip()):   # a blank string is «not given»
        # [] is an explicit «no reminders for this event»; 'default' returns it to the calendar/default rule
        is_default = isinstance(reminders, str) and reminders.strip().lower() == REMINDERS_DEFAULT
        changes["reminders"] = REMINDERS_DEFAULT if is_default else [_int(x, 0) for x in _list(reminders)]
    if rrule is not None:
        try:
            changes["rrule"] = ops.validate_rrule(rrule, changes.get("start_utc") or row["start_utc"], row.get("tz") or "")
        except ValueError as exc:
            return json_dumps({"status": "error", "message": str(exc)})
    if response:
        resp = str(response).lower()
        if resp not in ("accepted", "declined", "tentative"):
            return json_dumps({"status": "error", "message": "response: accepted | declined | tentative"})
        changes["my_response"] = resp
    if not changes and not calendars:
        return json_dumps({"status": "error", "message": "нечего менять"})
    cal_ids = None
    if calendars:
        cal_ids, err = ctx.resolve_calendars(calendars)
        if err:
            return json_dumps({"status": "error", "message": err})
    parting = _meet_left_behind(ctx.store, row, scope) if changes else ''   # calendars alone split no series
    if not _bool(confirm):
        return bounded_result({"status": "needs_confirm", "message": CONFIRM_MESSAGE, "event": event_public(row, ctx.tz), "changes": changes, "scope": scope,
                               **_series_binding(ctx.store, addressed_row, scope), **({"warning": parting} if parting else {})})
    binding = '' if expected_series_id is None else str(expected_series_id)
    result = {"status": "ok", "event": None, "assignments": []}
    if changes:
        try:
            result = ops.update_event(ctx.store, ctx.providers, str(id), changes, scope=scope, send_updates=_bool(send_updates),
                                      owner_tz=ctx.tz, nominal_duration=duration, expected_series_id=binding)
        except ops.StaleSeriesBinding:
            return json_dumps(_series_refusal(binding))
        if result.get('status') == 'argument_required':
            return json_dumps({key: result[key] for key in ('status', 'argument', 'message')})
    if cal_ids is not None:
        split = result.get("split_master_id") or ''
        try:
            target_row = ops.reassign_target(ctx.store, str(id), scope, split) or row
        except ValueError as exc:
            return json_dumps({"status": "error", "message": str(exc), "assignments": result["assignments"]})
        try:
            # A segment this command split off has a fixed ID; otherwise the second transaction checks the name again.
            result["reassign"] = ops.reassign_event(ctx.store, ctx.providers, target_row, cal_ids, scope=scope,
                                                    address='' if split else str(id), expected_series_id=None if split else binding)
        except ops.StaleSeriesBinding:
            return json_dumps({**_series_refusal(binding, applied=bool(changes)), "assignments": result["assignments"]})
        result["assignments"] = list(result["assignments"]) + list(result["reassign"]["added"]) \
            + [{**a, "action": "removed"} for r in result["reassign"]["removed"] for a in r["assignments"]] \
            + list(result["reassign"].get("assignments") or [])
    warning = "; ".join(filter(None, (parting if result.get("split_master_id") else "", _plan_reminders(ctx))))
    # The date the command addressed (a received date, also once its calendars made it its own event), not the series.
    shown = target_row if cal_ids is not None else row
    ev = result.get("event") or ctx.store.get_event(shown["id"]) or ctx.store.get_event(base)
    statuses = {a["status"] for a in result["assignments"]}
    if (result.get('reassign') or {}).get('failed'):
        statuses.add('failed')
    status = "updated" if statuses <= {"done"} else ("pending" if "pending" in statuses else "conflict" if "conflict" in statuses else "updated_partially" if 'done' in statuses else 'failed')
    if 'uncertain' in statuses:
        status = 'updated_partially' if 'done' in statuses else 'uncertain'
    return bounded_result({"status": status, "message": _assignment_message("Не изменено" if status == 'failed' else "Обновлено", ev, result["assignments"], ctx.tz),
                           "event": event_public(ev, ctx.tz, compact=False) if ev else None, "assignments": result["assignments"],
                           "reassign": result.get("reassign"), 'link': result.get('link'), **({"warning": warning} if warning else {})})


def cal_delete(ctx: Context, id: str = "", scope: str = SCOPE_THIS, send_updates: bool = False, confirm: bool = False,
               expected_series_id: Any = None, **kwargs) -> str:
    if not id:
        return json_dumps({"status": "error", "message": "нужен id события"})
    base, occ = ops._series_id(str(id))
    row = ctx.store.get_event(base)
    if row is None or row.get("deleted_at"):
        return json_dumps({"status": "not_found", "message": f"событие {id} не найдено"})
    scope = str(scope or SCOPE_THIS).lower()
    if scope not in SCOPES:
        return json_dumps({"status": "error", "message": "scope: this | following | all"})
    addressed_row = row
    try:
        row, occ = ops.addressed(ctx.store, row, occ, scope)   # times, checks and previews of the date that is addressed
    except ValueError as exc:
        return json_dumps({"status": "error", "message": str(exc)})
    if has_recurrence(row) and not occ and scope == SCOPE_THIS:
        return json_dumps({"status": "ambiguous", "message": "повторяющееся событие: уточни у владельца — удалить только эту дату (id вхождения), "
                                                                "всё расписание (scope='all') или начиная с даты (scope='following')"})
    if scope == SCOPE_FOLLOWING and not occ and not row.get("master_id"):
        return json_dumps({"status": "error", "message": "scope='following' требует id вхождения (…@дата): с какой даты удалять"})
    if not _bool(confirm):
        named = _series_binding(ctx.store, addressed_row, scope)   # bind the original address, not the row it may resolve to
        affected = ops.deletion_preview(ctx.store, row, occ, scope)
        return bounded_result({"status": "needs_confirm", "message": CONFIRM_MESSAGE, "event": event_public(row, ctx.tz),
                               "scope": scope, "affected": affected, **named})
    binding = '' if expected_series_id is None else str(expected_series_id)
    try:
        result = ops.delete_event(ctx.store, ctx.providers, str(id), scope=scope, send_updates=_bool(send_updates),
                                  expected_series_id=binding)
    except ops.StaleSeriesBinding:
        return json_dumps(_series_refusal(binding))
    statuses = {a["status"] for a in result["assignments"]}
    status = "deleted" if statuses <= {"done"} else ("pending" if "pending" in statuses else "conflict" if "conflict" in statuses else "deleted_partially" if 'done' in statuses else 'failed')
    if 'uncertain' in statuses:
        status = 'deleted_partially' if 'done' in statuses else 'uncertain'
    return bounded_result({"status": status, "message": _assignment_message("Не удалено" if status == 'failed' else "Удалено", row, result["assignments"], ctx.tz), "assignments": result["assignments"]})


def cal_free(ctx: Context, start: str = "", end: str = "", duration_min: int = 60, sources: Any = None, working_hours: str = "", max_slots: int = 6, **kwargs) -> str:
    now = ctx.now()
    try:
        s, e = ctx.parse_range(start or now.replace(microsecond=0).isoformat(), end, default_days=3)
    except ValueError as exc:
        return json_dumps({'status': 'error', 'message': str(exc)})
    if s < now and not start:
        s = now
    cal_ids: Optional[List[str]]
    if sources:
        cal_ids, err = ctx.resolve_calendars(sources)
        if err:
            return json_dumps({"status": "error", "message": err})
    else:
        cal_ids = [c["id"] for c in ctx.store.list_calendars() if c["role_busy"]]
    failed = {}
    occs = ctx.occurrences(s, e, cal_ids, strict=True, failed=failed) if cal_ids else []
    disputed = ctx.store.disputed_events(cal_ids)   # conflicts and writes whose outcome is not yet known
    incomplete = bool(failed or disputed)
    hard, soft = ops.busy_intervals(occs)
    wh = parse_working_hours(working_hours or ctx.store.get_setting("working_hours") or "")
    slots = ops.free_windows(hard, s, e, timedelta(minutes=max(5, _int(duration_min, 60))), wh, ctx.tz, max_slots=max(1, min(_int(kwargs.get("max", max_slots), 6), 10)))
    soft_hits = []
    for slot_s, slot_e in slots:
        for ss, se, title in soft:
            if ss < slot_e and slot_s < se:
                soft_hits.append({"slot_start": iso_local(slot_s, ctx.tz), "usually": title, "usually_start": iso_local(ss, ctx.tz), "usually_end": iso_local(se, ctx.tz)})
    return bounded_result({
        "status": "ok", "timezone": tz_name(ctx.tz), "range": {"start": iso_local(s, ctx.tz), "end": iso_local(e, ctx.tz)},
        "duration_min": _int(duration_min, 60), "working_hours": f"{wh[0]:%H:%M}-{wh[1]:%H:%M}",
        'availability_complete': not incomplete, 'conflict_event_ids': disputed, 'unexpanded_series': failed,
        "sources": cal_ids, "slots": [{"start": iso_local(a, ctx.tz), "end": iso_local(b, ctx.tz)} for a, b in slots],
        "soft_overlaps": soft_hits[:10],
        'next_step': ('Окна предварительные: сначала проверь через cal_events(id) события с конфликтом или неизвестным исходом записи и ошибки повторений; '
                      'не считай эти окна подтверждённо свободными' if incomplete else
                      'Выбирай окно в рамках разового или постоянного поручения; предложи варианты, когда выбор нужен владельцу. Затем cal_create с confirm=true'),
    })


def cal_reminders(ctx: Context, action: str = "list", offsets: Any = None, calendar_id: str = "", confirm: bool = False,
                  restore_provider: bool = True, **kwargs) -> str:
    st = ctx.store
    action = str(action or "list").lower()
    if action == "list":
        return bounded_result({"status": "ok", "rules": rem.get_rules(st), "modes": st.get_setting(rem.MODE_KEY) or {},
                               "channel": st.get_setting("notify_channel_state") or {"state": "unknown"},
                               "upcoming": rem.upcoming(st, ctx.tz, limit=20),
                               "hint": "Внешний календарь получает напоминания Уробороса только после enable_calendar (20 A). "
                                       "Напоминания конкретного события — cal_update(reminders=[…]); 0 = в момент начала, "
                                       "[] = у этого события без напоминаний, 'default' = снова по правилам"})
    if not _bool(confirm):
        return json_dumps({"status": "needs_confirm", "message": "Изменение правил напоминаний — по команде владельца: повтори с confirm=true"})
    if action in ('set_calendar', 'clear_calendar', 'enable_calendar', 'disable_calendar') and not str(calendar_id or '').strip():
        return json_dumps({'status': 'error', 'message': 'Choose an explicit calendar_id'})
    mins = [_int(x, 0) for x in _list(offsets)] if offsets is not None else None
    if action == "set_default":
        rules = rem.set_rules(st, default=mins or [])
    elif action == "set_hidden":
        rules = rem.set_rules(st, hidden=mins or [])
    elif action == "set_calendar":
        cal_ids, err = ctx.resolve_calendars(calendar_id)
        if err or not cal_ids:
            return json_dumps({"status": "error", "message": err or "нужен calendar_id"})
        rules = rem.set_rules(st, calendar_id=cal_ids[0], calendar_offsets=mins or [])
    elif action == "clear_calendar":
        cal_ids, err = ctx.resolve_calendars(calendar_id)
        if err or not cal_ids:
            return json_dumps({"status": "error", "message": err or "нужен calendar_id"})
        rules = rem.set_rules(st, calendar_id=cal_ids[0], calendar_offsets=None)
    elif action in ("enable_calendar", "disable_calendar"):
        cal_ids, err = ctx.resolve_calendars(calendar_id)
        if err or not cal_ids:
            return json_dumps({"status": "error", "message": err or "нужен calendar_id"})
        report = set_reminder_mode(ctx, cal_ids[0], action == "enable_calendar", restore_provider=_bool(restore_provider, True))
        _plan_reminders(ctx)
        return bounded_result({"status": "updated", **report, "rules": rem.get_rules(st), "upcoming": rem.upcoming(st, ctx.tz, limit=10)})
    else:
        return json_dumps({"status": "error", "message": "action: list | set_default | set_hidden | set_calendar | clear_calendar | enable_calendar | disable_calendar"})
    _plan_reminders(ctx)
    return bounded_result({"status": "updated", "rules": rules, "upcoming": rem.upcoming(st, ctx.tz, limit=10)})


def set_reminder_mode(ctx: Context, calendar_id: str, on: bool, *, restore_provider: bool = True) -> Dict[str, Any]:
    """20 A for one external calendar: import the provider's default reminders as the calendar rule, keep per-event
    alerts as Ouroboros reminders, then silence the provider (calendar defaults now, per-event overrides on next write)."""
    st = ctx.store
    cal = st.get_calendar(calendar_id)
    if cal is None:
        return {"error": "календарь не найден"}
    if cal["provider"] == PROVIDER_LOCAL:
        return {"calendar_id": calendar_id, "note": "локальный календарь и так напоминает через Уроборос"}
    report: Dict[str, Any] = {"calendar_id": calendar_id, "mode": "on" if on else "off", "provider_muted": False, "manual_steps": []}
    backup_key = f"google_pre_mute_reminders:{calendar_id}"
    backup = st.get_setting(backup_key)
    adapter = ctx.providers.adapter_for(cal["account_id"])
    if not on:
        if cal['provider'] == PROVIDER_GOOGLE and restore_provider and (backup is None or adapter is None):
            return {**report, 'mode': 'on', 'status': 'failed',
                    'message': 'Исходные напоминания или аккаунт недоступны. Режим оставлен включённым; '
                               'restore_provider=false выключает только местные уведомления, не обещая восстановление Google.'}
        if restore_provider and backup is not None and adapter is not None and hasattr(adapter, "set_default_reminders"):
            try:
                adapter.set_default_reminders(cal, backup)
                st.set_setting(f"google_default_reminders:{calendar_id}", backup)
                report["provider_restored"] = backup
                st.delete_setting(backup_key)
            except ops.ProviderError as exc:
                # neither side would remind: keep Ouroboros on and say so
                report.update({"mode": "on", "status": "failed",
                               "message": f"режим оставлен включённым: не удалось вернуть напоминания провайдера — {exc.message}"})
                return report
        elif restore_provider:
            report["manual_steps"].append("напоминания провайдера, снятые при включении режима, восстанови в его настройках вручную")
        rem.set_mode(st, calendar_id, False)
        return report
    was_on = bool((st.get_setting(rem.MODE_KEY) or {}).get(calendar_id))
    defaults = st.get_setting(f"google_default_reminders:{calendar_id}")
    if cal['provider'] == PROVIDER_GOOGLE and backup is None and not was_on:
        if defaults is None:
            if adapter is None:
                return {**report, 'mode': 'off', 'status': 'failed', 'message': 'Google не подключён; напоминания не изменены'}
            try:
                current = next(c for c in adapter.list_calendars() if c['id'] == calendar_id)
                defaults = current.get('default_reminders') or []
            except (StopIteration, ops.ProviderError) as exc:
                return {**report, 'mode': 'off', 'status': 'failed', 'message': f'Не удалось прочитать исходные напоминания: {exc}'}
        st.set_setting(backup_key, defaults)
        backup = defaults
    rem.set_mode(st, calendar_id, True)
    defaults = backup if backup is not None else (defaults or [])
    minutes = sorted({int(d.get("minutes")) for d in defaults if isinstance(d, dict) and d.get("minutes") is not None})
    if minutes and not was_on:
        rem.set_rules(st, calendar_id=calendar_id, calendar_offsets=minutes)
        report["imported_default"] = minutes
    if adapter is not None and hasattr(adapter, "set_default_reminders"):
        try:
            adapter.set_default_reminders(cal, [])
            report["provider_muted"] = True
        except ops.ProviderError as exc:
            report["manual_steps"].append(f"не удалось отключить напоминания по умолчанию у провайдера: {exc.message}")
    else:
        report["manual_steps"].append("Яндекс: напоминания по умолчанию календаря отключаются в настройках Яндекс.Календаря вручную; напоминания событий снимутся при следующей записи")
    report["manual_steps"].append("Apple Calendar / другие приложения на устройствах имеют свои настройки уведомлений — их Уроборос не меняет")
    return report


def cal_settings(ctx: Context, action: str = "get", calendar_id: str = "", visible: Any = None, busy_source: Any = None, publish_busy: Any = None,
                 publish_mode: str = "", default: Any = None, name: str = "", working_hours: str = "", timezone: str = "", preferences: Any = None,
                 confirm: bool = False, public_base_url: str = "", **kwargs) -> str:
    st = ctx.store
    action = str(action or "get").lower()
    if action == "get":
        return json_dumps({"status": "ok", "timezone": tz_name(ctx.tz), "working_hours": st.get_setting("working_hours") or "09:00-19:00",
                               "preferences": st.get_setting("preferences") or "", 'public_base_url': st.get_setting('public_base_url') or '',
                               "calendars": [{"id": c["id"], "name": c["name"], "provider": c["provider"], "visible": bool(c["role_visible"]),
                                              "busy_source": bool(c["role_busy"]), "publish_busy": bool(c["role_publish"]), "publish_mode": c["publish_mode"],
                                              "default": bool(c["is_default"]), "writable": bool(c["writable"])} for c in st.list_calendars()],
                               "accounts": st.list_accounts(), "secrets_present": {k: bool(ctx.secrets.get(k)) for k in SECRET_KEYS},
                               "actions": ["set", "set_calendar", "new_local_calendar", "reload_yandex", "connect_google", "reload_google", "disconnect", "sync_now"]})
    if not _bool(confirm):
        return json_dumps({"status": "needs_confirm", "message": CONFIRM_MESSAGE, "action": action})
    if action == "set":
        fields = {}
        if working_hours:
            try:
                first, last = str(working_hours).split('-', 1)
                beginning, finish = datetime.strptime(first, '%H:%M').time(), datetime.strptime(last, '%H:%M').time()
                if beginning >= finish:
                    raise ValueError('end before start')
                fields['working_hours'] = beginning.strftime('%H:%M') + '-' + finish.strftime('%H:%M')
            except ValueError:
                return json_dumps({'status': 'error', 'message': 'working_hours: HH:MM-HH:MM в пределах одного дня'})
        if timezone:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError):
                return json_dumps({'status': 'error', 'message': 'Нужна существующая временная зона IANA, например Europe/Moscow'})
            fields['timezone'] = str(timezone)
        if public_base_url:
            try:
                fields['public_base_url'] = _public_base(public_base_url)
            except ValueError as exc:
                return json_dumps({'status': 'error', 'message': str(exc)})
        if preferences is not None:
            fields['preferences'] = str(preferences)
        with st.transaction() as view:
            for key, value in fields.items():
                view.set_setting(key, value)
        ctx.tz = get_tz(st.get_setting('timezone') or '')
        return json_dumps({"status": "updated", "working_hours": st.get_setting("working_hours"), "timezone": st.get_setting("timezone") or tz_name(ctx.tz),
                           "preferences": st.get_setting("preferences") or ""})
    if action == "set_calendar":
        if not str(calendar_id or '').strip():
            return json_dumps({'status': 'error', 'message': 'Choose an explicit calendar_id'})
        cal_ids, err = ctx.resolve_calendars(calendar_id)
        if err or not cal_ids:
            return json_dumps({"status": "error", "message": err or "нужен calendar_id"})
        fields: Dict[str, Any] = {}
        if visible is not None:
            fields["role_visible"] = 1 if _bool(visible) else 0
        if busy_source is not None:
            fields["role_busy"] = 1 if _bool(busy_source) else 0
        if publish_busy is not None:
            fields["role_publish"] = 1 if _bool(publish_busy) else 0
        if publish_mode in ("full", "busy"):
            fields["publish_mode"] = publish_mode
        if len(cal_ids) != 1:
            return json_dumps({'status': 'error', 'message': 'Choose one explicit calendar_id'})
        if name:
            calendar = st.get_calendar(cal_ids[0])
            if calendar['provider'] == PROVIDER_LOCAL:
                fields['name'] = str(name)
            else:
                from management import cal_manage
                renamed = json.loads(cal_manage(ctx, action='update', calendar_id=calendar['id'], changes={'name': str(name)}, confirm=True))
                if renamed.get('status') != 'done':
                    return json_dumps(renamed)
        if default is not None and _bool(default):
            for c in st.list_calendars(include_deleted=True):
                if c["is_default"]:
                    st.update_calendar(c["id"], {"is_default": 0})
            fields["is_default"] = 1
        st.update_calendar(cal_ids[0], fields)
        return json_dumps({"status": "updated", "calendar": st.get_calendar(cal_ids[0])})
    if action == "new_local_calendar":
        if not name:
            return json_dumps({"status": "error", "message": "нужно name"})
        slug = "".join(ch for ch in name.lower().replace(" ", "_") if ch.isalnum() or ch == "_")[:24] or "cal"
        cid = f"local:{slug}"
        if st.get_calendar(cid) is not None:
            cid = 'local:' + new_id(slug)
        st.upsert_calendar({"id": cid, "account_id": "local", "provider": PROVIDER_LOCAL, "external_id": slug, "name": name, "writable": True})
        return json_dumps({"status": "created", "calendar": st.get_calendar(cid)})
    if action == "reload_yandex":
        return bounded_result(reload_yandex(ctx))
    if action == "connect_google":
        return bounded_result(connect_google(ctx, public_base_url=public_base_url))
    if action == "reload_google":
        return bounded_result(reload_google(ctx))
    if action == "disconnect":
        accounts = [a for a in st.list_accounts() if a["id"] == calendar_id]
        if not accounts:
            accounts = [a for a in st.list_accounts() if a["alias"] == calendar_id and calendar_id]
        if len(accounts) > 1:
            return json_dumps({'status': 'error', 'message': 'Account alias is ambiguous; use its canonical account_id'})
        if not accounts:
            return json_dumps({"status": "not_found", "message": "укажи id аккаунта (см. cal_status → accounts)"})
        acc = accounts[0]
        if acc['provider'] == PROVIDER_LOCAL:
            return json_dumps({'status': 'error', 'message': 'Локальный календарь не является внешним подключением; события и настройки сохранены'})
        if google_host.held_by_host(ctx.providers, acc['id']):
            return json_dumps(google_host.on_card(acc))   # «Disconnect here» on the card; Calendar follows it
        done = withdraw_account(st, ctx.state_dir, str(ctx.secrets.get('CALENDAR_TOKEN_KEY') or ''), acc)
        ctx.providers = Providers(ctx.secrets, ctx.state_dir, host=(getattr(ctx.providers, 'google_host', None) or {}).get('host'))
        return json_dumps({"status": "updated", **done,
                           "message": f"аккаунт {acc['id']} отключён; ожидавшие команды отозваны: {done['cancelled_intents']}; сохранены черновики и последние подтверждённые снимки; неизвестных результатов: {done['uncertain_intents']};"
                                      + (" сохранённые токены Google удалены" if done['tokens_dropped'] else " секрет удаляет владелец")})
    if action == "sync_now":
        st.set_setting("sync_requested_at", iso_utc(now_utc()))
        return json_dumps({"status": "accepted", "message": "фоновая синхронизация запрошена; результат — в cal_status через минуту"})
    return json_dumps({"status": "error", "message": "неизвестное action"})


def _plan_reminders(ctx: Context) -> str:
    """Reconcile waiting reminders through the planner; do not clear them before reading occurrences."""
    held: Dict[str, str] = {}
    try:
        rem.plan(ctx.store, lambda s, e: ctx.occurrences(s, e, strict=True, failed=held), held=held)
    except Exception as exc:
        return f"очередь напоминаний не обновлена: {type(exc).__name__}: {exc}"
    return ("очередь напоминаний не обновлена для серий: " + "; ".join(f"{key}: {value}" for key, value in held.items())) if held else ""


def _assignment_message(verb: str, ev: Dict[str, Any], assignments: List[Dict[str, Any]], tz) -> str:
    when = label(ev, tz) if ev else ""
    ok = [a.get("calendar_name") or a.get("calendar_id") for a in assignments if a.get("status") == "done"]
    pending = [a.get("calendar_name") or a.get("calendar_id") for a in assignments if a.get("status") == "pending"]
    bad = [f"{a.get('calendar_name') or a.get('calendar_id')}: {a.get('message') or a.get('status')}" for a in assignments if a.get("status") in ("failed", "conflict")]
    unknown = [a.get('calendar_name') or a.get('calendar_id') for a in assignments if a.get('status') == 'uncertain']
    if unknown:
        verb = 'Изменение не полностью подтверждено'
    parts = [f"{verb}: {when}"]
    if ok:
        parts.append("в: " + ", ".join(str(x) for x in ok))
    if pending:
        parts.append("ожидает синхронизации: " + ", ".join(str(x) for x in pending))
    if bad:
        parts.append("не удалось: " + "; ".join(bad))
    if unknown:
        parts.append('результат требует сверки: ' + ', '.join(str(item) for item in unknown))
    return " · ".join(parts)
