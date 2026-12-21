"""HTTP routes for the module widget. Same ``ops``/``tools`` code as the agent, JSON in and out."""

from __future__ import annotations

import html
import json
from datetime import timedelta
from typing import Any, Dict

from starlette.responses import JSONResponse

import ops
import tools
import accounts
from model import (
    AVAIL_BUSY, AVAIL_SOFT, SCOPES, VISIBILITY_HIDDEN, VISIBILITY_SHOWN, WEEKDAY_LABELS, day_bounds, event_public, iso_local, iso_utc,
    parse_input, tz_name, week_bounds, has_recurrence,
)


async def _body(request) -> Dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _err(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"status": "error", "message": message}, status_code=status)


def _aggregate(assignments) -> str:
    statuses = {a.get("status") for a in assignments or []}
    if not statuses or statuses <= {"done"}:
        return "ok"
    if "uncertain" in statuses:
        return "uncertain"
    if "conflict" in statuses:
        return "conflict"
    if "pending" in statuses:
        return "pending"
    return "partial" if "done" in statuses else "failed"


def agenda_payload(ctx: tools.Context, view: str, anchor: str, calendar_ids: Any, show_hidden: bool) -> Dict[str, Any]:
    """One payload for Day/Week: events, calendars with roles, hidden-busy hatching, «обычно» bands, sync state."""
    now = ctx.now()
    day, _ = parse_input(anchor, ctx.tz, now)
    day = day.astimezone(ctx.tz).date()
    if view == "week":
        start, end = week_bounds(day, ctx.tz)
    else:
        start, end = day_bounds(day, ctx.tz)
    cals = ctx.store.list_calendars()
    visible_ids = [c["id"] for c in cals if c["role_visible"]]
    if calendar_ids:
        visible_ids = [c for c in visible_ids if c in calendar_ids]   # ["-"] (every chip unticked) leaves nothing
    failed = {}
    occs = ctx.occurrences(start, end, visible_ids, include_hidden=True, strict=True, failed=failed) if visible_ids else []
    events, hatches, usual = [], [], []
    for occ in occs:
        if str(occ.get("status") or "") == "cancelled":
            continue
        avail = occ.get("availability") or AVAIL_BUSY
        pub = event_public(occ, ctx.tz)
        if not pub.get('series_id'):
            pub.update(tools._series_binding(ctx.store, occ, 'this'))
        pub["provider"] = occ.get("provider")
        if occ.get("visibility") == VISIBILITY_HIDDEN and not show_hidden:
            if avail == AVAIL_BUSY:
                hatches.append({"start": pub["start"], "end": pub["end"], "all_day": pub["all_day"]})
            continue
        if avail == AVAIL_SOFT:
            usual.append({**pub, "usual": True})
            continue
        events.append(pub)
    pending = ctx.store.intent_counts(active_only=True)
    accounts = []
    for account in ctx.store.list_accounts():
        adapter_error = ''
        if account['provider'] != 'local' and ctx.providers.adapter_for(account['id']) is None:
            adapter_error = getattr(ctx.providers, 'errors', {}).get(account['id']) or 'Account adapter unavailable'
        accounts.append({'id': account['id'], 'alias': account['alias'], 'provider': account['provider'],
                         'status': 'unavailable' if adapter_error else account['status'],
                         'adapter_error': adapter_error, 'last_sync': account.get('last_sync')})
    return {
        "status": "ok", "view": view, "anchor": day.isoformat(), "timezone": tz_name(ctx.tz), "now": now.replace(microsecond=0).isoformat(),
        "range": {"start": iso_local(start, ctx.tz), "end": iso_local(end, ctx.tz)},
        "days": [{"date": (start.astimezone(ctx.tz).date() + timedelta(days=i)).isoformat(),
                  "weekday": WEEKDAY_LABELS[(start.astimezone(ctx.tz).date() + timedelta(days=i)).weekday()]}
                 for i in range((end.astimezone(ctx.tz).date() - start.astimezone(ctx.tz).date()).days)],
        "calendars": [{"id": c["id"], "name": c["name"], "provider": c["provider"], "writable": bool(c["writable"]), "visible": bool(c["role_visible"]),
                       "default": bool(c["is_default"]), 'sync_warning': ctx.store.get_sync_state(c['id']).get('last_error') or ''} for c in cals],
        "events": events, "hidden_busy": hatches, "usual": usual if show_hidden else [],
        'events_complete': not failed, 'unexpanded_series': failed,
        "show_hidden": show_hidden, "working_hours": ctx.store.get_setting("working_hours") or "09:00-19:00",
        "sync": {"pending": pending.get("pending", 0), "conflict": pending.get("conflict", 0), "failed": pending.get("failed", 0),
                 'uncertain': pending.get('uncertain', 0), "companion": ctx.companion_health().get("state")},
        "link_issues": ctx.store.link_issues(),
        "accounts": accounts,
    }


def register_routes(api, make_ctx) -> None:
    async def agenda(request):
        ctx = make_ctx()
        q = request.query_params
        raw_cals = str(q.get("calendars") or "")
        cal_ids = ["-"] if raw_cals == "-" else [c for c in raw_cals.split(",") if c]   # "-" = the owner unticked every calendar
        show_hidden = str(q.get("show_hidden") or "").lower() in ("1", "true")
        view = "week" if str(q.get("view") or "day") == "week" else "day"
        try:
            return JSONResponse(agenda_payload(ctx, view, str(q.get("date") or ""), cal_ids, show_hidden))
        except ValueError as exc:
            return _err(str(exc))

    async def draft(request):
        ctx = make_ctx()
        if request.method == 'POST':
            body = await _body(request)
            value = body.get('draft')
            if value is not None:
                if not isinstance(value, dict) or not isinstance(value.get('event'), dict) or not isinstance(value.get('inputs'), dict):
                    return _err('draft needs event and inputs objects, or null to clear it')
                # Only card data, never an account form, credentials or a whole widget snapshot.
                event_fields = ('id', 'title', 'start', 'end', 'all_day', 'calendars', 'primary_calendar', 'hidden',
                                'availability', 'location', 'description', 'reminders', 'attendees', 'rrule', 'series', 'series_id',
                                'expected_series_id', 'grouped', 'linkState', 'readonly')
                input_fields = ('title', 'start', 'end', 'all_day', 'calendars', 'hidden', 'availability', 'location',
                                'description', 'reminders', 'attendees', 'rrule', 'scope', 'send_updates')
                value = {'event': {k: value['event'][k] for k in event_fields if k in value['event']},
                         'inputs': {k: value['inputs'][k] for k in input_fields if k in value['inputs']}}
            ctx.store.set_setting('widget_draft', value)
        return JSONResponse({'status': 'ok', 'draft': ctx.store.get_setting('widget_draft')})

    async def status(request):
        ctx = make_ctx()
        return JSONResponse(json.loads(tools.cal_status(ctx)))

    async def event_create(request):
        ctx = make_ctx()
        body = await _body(request)
        title = str(body.get("title") or "").strip()
        if not title:
            return _err("Введите название")
        try:
            spec, err = tools._spec_from_args(ctx, body.get("start"), body.get("end"), body.get("duration_min") or 60, body.get("all_day"))
        except ValueError as exc:
            return _err(str(exc))
        if err:
            return _err(err)
        try:
            body["rrule"] = ops.validate_rrule(body.get("rrule"), spec["start_utc"], spec["tz"])
        except ValueError as exc:
            return _err(str(exc))
        cal_ids, err = ctx.resolve_calendars(body.get("calendars") or body.get("calendar_id"))
        if err:
            return _err(err)
        spec.update({"title": title, "calendar_ids": cal_ids, "visibility": VISIBILITY_HIDDEN if body.get("hidden") else VISIBILITY_SHOWN,
                     "availability": body.get("availability") or AVAIL_BUSY, "description": str(body.get("description") or ""),
                     "location": str(body.get("location") or ""),
                     "attendees": [{"email": str(a).strip()} if not isinstance(a, dict) else a for a in (body.get("attendees") or []) if str(a).strip()],
                     "send_invites": bool(body.get("send_updates")),
                     "reminders": [int(x) for x in (body.get("reminders") or []) if str(x).strip() != ""] or None, "rrule": str(body.get("rrule") or "")})
        result = ops.create_event(ctx.store, ctx.providers, spec)
        warning = tools._plan_reminders(ctx)
        if result["event"] is None:
            return _err("ни один календарь не принял событие: " + "; ".join(a.get("message") or a.get("status") for a in result["assignments"]))
        return JSONResponse({"status": _aggregate(result["assignments"]), "event": event_public(result["event"], ctx.tz, compact=False),
                             "assignments": result["assignments"], **({"warning": warning} if warning else {})})

    async def event_update(request):
        ctx = make_ctx()
        body = await _body(request)
        event_id = str(body.get("id") or "")
        if not event_id:
            return _err("нет id")
        scope = str(body.get("scope") or "this").lower()
        if scope not in SCOPES:
            return _err("scope: this | following | all")
        base_id, occurrence = ops._series_id(event_id)
        current = ctx.store.get_event(base_id)
        if current is None or current.get("deleted_at"):
            return _err("событие не найдено", 404)
        try:
            expected_series_id = body.get('expected_series_id')
            ops.require_series_binding(ctx.store, current, scope, expected_series_id)
            current, occurrence = ops.addressed(ctx.store, current, occurrence, scope)
        except ops.StaleSeriesBinding as exc:
            return _err(str(exc), 409)
        except ValueError as exc:
            return _err(str(exc))
        if has_recurrence(current) and not occurrence and scope == "this":
            return _err("для одной даты нужен id вхождения (…@дата); для серии выбери all или following")
        if scope == "following" and not occurrence and not current.get("master_id"):
            return _err("для following нужен id вхождения (…@дата)")
        if ops.edit_refusal(ctx.store, current, occurrence, scope):
            return _err(ops.edit_refusal(ctx.store, current, occurrence, scope))
        if body.get("calendars"):
            _, err = ctx.resolve_calendars(body.get("calendars"))
            if err:
                return _err(err)
        changes: Dict[str, Any] = {}
        duration = None
        if body.get("start") or body.get("end"):
            try:
                times, duration = tools._update_times(ctx, current, occurrence, start=body.get('start'), end=body.get('end'),
                                                      all_day=body.get('all_day'), scope=scope)
                changes.update(times)
            except ValueError as exc:
                return _err(str(exc))
        if "all_day" in body and body.get("all_day") != bool(current.get("all_day")):
            changes["all_day"] = bool(body.get("all_day"))
        for key in ("title", "description", "location", "availability", "rrule"):
            if key in body and body[key] is not None:
                changes[key] = str(body[key])
        if "rrule" in changes:
            try:
                changes["rrule"] = ops.validate_rrule(changes["rrule"], changes.get("start_utc") or current["start_utc"], current.get("tz") or "")
            except ValueError as exc:
                return _err(str(exc))
        if "hidden" in body:
            changes["visibility"] = VISIBILITY_HIDDEN if body.get("hidden") else VISIBILITY_SHOWN
        if body.get("reminders") is not None and body.get("reminders_edited", True):
            # the widget field shows only an event's own minutes, so a cleared field keeps meaning «by the rules»
            changes["reminders"] = [int(x) for x in (body.get("reminders") or []) if str(x).strip() != ""] or "default"
        if "attendees" in body and body.get("attendees") is not None:
            changes["attendees"] = [{"email": str(a).strip()} if not isinstance(a, dict) else a for a in body.get("attendees") or [] if str(a).strip()]
        result = {"status": "ok", "event": None, "assignments": []}
        if changes:
            try:
                result = ops.update_event(ctx.store, ctx.providers, event_id, changes, scope=scope,
                                          send_updates=bool(body.get("send_updates")), owner_tz=ctx.tz,
                                          nominal_duration=duration, expected_series_id=expected_series_id)
            except ops.StaleSeriesBinding as exc:
                return _err(str(exc), 409)
            if result.get('status') == 'argument_required':
                return JSONResponse({key: result[key] for key in ('status', 'argument', 'message')}, status_code=400)
            if result.get("status") == "not_found":
                return _err("событие не найдено", 404)
        shown = current   # the date the command addressed, not the series
        if body.get("calendars"):
            cal_ids, err = ctx.resolve_calendars(body.get("calendars"))
            if err:
                return _err(err)
            split = result.get('split_master_id') or ''
            try:
                row = shown = ops.reassign_target(ctx.store, event_id, scope, split)
            except ValueError as exc:
                return _err(str(exc))
            if row is None:
                return _err("событие не найдено", 404)
            try:
                # A segment created by this command has a fixed ID. Otherwise the second transaction must
                # recheck the original card, even after the event's content was successfully updated.
                result['reassign'] = ops.reassign_event(ctx.store, ctx.providers, row, cal_ids, scope=scope,
                                                       address='' if split else event_id,
                                                       expected_series_id=None if split else expected_series_id)
            except ops.StaleSeriesBinding as exc:
                message = ('Назначение календарей не изменилось. Первое изменение уже обработано. '
                           if result['assignments'] else '') + str(exc)
                return JSONResponse({'status': 'error', 'message': message, 'assignments': result['assignments']}, status_code=409)
            if result['reassign'].get('failed') and not any(a.get('status') in ('failed', 'conflict') and a.get('message') for a in result['reassign']['added']):
                result['assignments'].append({'calendar_id': row['calendar_id'], 'calendar_name': row.get('calendar_name') or row['calendar_id'], 'event_id': row['id'],
                                              'action': 'reassign', 'status': 'failed', 'message': result['reassign']['failed']})
            result["assignments"] = list(result["assignments"]) + list(result["reassign"]["added"]) \
                + [{**a, "action": "removed"} for r in result["reassign"]["removed"] for a in r["assignments"]] \
                + list(result["reassign"].get("assignments") or [])
        warning = tools._plan_reminders(ctx)
        base, _ = ops._series_id(event_id)
        ev = result.get("event") or ctx.store.get_event(shown["id"]) or ctx.store.get_event(base)
        return JSONResponse({"status": _aggregate(result["assignments"]), "event": event_public(ev, ctx.tz, compact=False) if ev else None,
                             "assignments": result["assignments"], "reassign": result.get("reassign"), **({"warning": warning} if warning else {})})

    async def event_delete(request):
        ctx = make_ctx()
        body = await _body(request)
        event_id = str(body.get("id") or "")
        if not event_id:
            return _err("нет id")
        scope = str(body.get("scope") or "this").lower()
        if scope not in SCOPES:
            return _err("scope: this | following | all")
        base_id, occurrence = ops._series_id(event_id)
        current = ctx.store.get_event(base_id)
        if current is None or current.get("deleted_at"):
            return _err("событие не найдено", 404)
        try:
            expected_series_id = body.get('expected_series_id')
            ops.require_series_binding(ctx.store, current, scope, expected_series_id)
            current, occurrence = ops.addressed(ctx.store, current, occurrence, scope)
        except ops.StaleSeriesBinding as exc:
            return _err(str(exc), 409)
        except ValueError as exc:
            return _err(str(exc))
        if has_recurrence(current) and not occurrence and scope == "this":
            return _err("для одной даты нужен id вхождения (…@дата); для серии выбери all или following")
        if scope == "following" and not occurrence and not current.get("master_id"):
            return _err("для following нужен id вхождения (…@дата)")
        try:
            result = ops.delete_event(ctx.store, ctx.providers, event_id, scope=scope, send_updates=bool(body.get("send_updates")),
                                      expected_series_id=expected_series_id)
        except ops.StaleSeriesBinding as exc:
            return _err(str(exc), 409)
        if result.get("status") == "not_found":
            return _err("событие не найдено", 404)
        return JSONResponse({"status": _aggregate(result["assignments"]), "assignments": result["assignments"]})

    async def event_get(request):
        ctx = make_ctx()
        event_id = str(request.query_params.get("id") or "")
        if not event_id:
            return _err("нет id")
        data = json.loads(tools.cal_events(ctx, id=event_id))
        if data.get("status") != "ok":
            return JSONResponse(data, status_code=404)
        return JSONResponse(data)

    async def event_link(request):
        body = await _body(request)
        try:
            result = json.loads(tools.cal_update(make_ctx(), id=str(body.get('id') or ''),
                                                link_action=str(body.get('action') or ''), scope=str(body.get('scope') or 'all'),
                                                expected_series_id=body.get('expected_series_id'), confirm=True))
        except ops.StaleSeriesBinding as exc:
            return _err(str(exc), 409)
        except ValueError as exc:
            return _err(str(exc))
        return JSONResponse(result, status_code=400 if result.get('status') in ('error', 'not_found') else 200)

    async def reminders_get(request):
        ctx = make_ctx()
        return JSONResponse(json.loads(tools.cal_reminders(ctx, action="list")))

    async def reminders_save(request):
        ctx = make_ctx()
        body = await _body(request)
        body["confirm"] = True
        return JSONResponse(json.loads(tools.cal_reminders(ctx, **body)))

    async def oauth_callback(request):
        """Google redirects the owner's browser here (loopback passes without a session)."""
        from starlette.responses import HTMLResponse
        ctx = make_ctx()
        q = request.query_params
        code, state, error = str(q.get("code") or ""), str(q.get("state") or ""), str(q.get("error") or "")
        try:
            done = accounts.complete_google(ctx, code=code, state=state, error=error)
        except Exception as exc:  # a malformed token response must still end as a page, not a bare 500
            return HTMLResponse(f"<h3>Ошибка подключения Google</h3><p>{html.escape(f'{type(exc).__name__}: {exc}')}</p>", status_code=502)
        message = done.get('message') if done.get('ok') else done.get('error')
        return HTMLResponse('<h3>' + html.escape(str(message or 'OAuth завершён')) + '</h3><p>'
                            + html.escape(str(done.get('email') or '')) + '</p>', status_code=200 if done.get('ok') else 400)

    async def oauth_begin(request):
        ctx, body = make_ctx(), await _body(request)
        origin = str((getattr(request, 'headers', {}) or {}).get('origin') or '')
        base = body.get('public_base_url') or ctx.store.get_setting('public_base_url') or (origin if origin != 'null' else '')
        result = accounts.connect_google(ctx, public_base_url=base)
        return JSONResponse(result, status_code=200 if result.get('status') == 'ok' else 400)

    async def oauth_complete(request):
        body = await _body(request)
        result = accounts.complete_google(make_ctx(), **{key: str(body.get(key) or '') for key in ('code', 'state', 'error', 'error_description')})
        return JSONResponse(result, status_code=200 if result.get('ok') else 400)

    async def connect_account(request):
        body = await _body(request)
        try:
            result = accounts.connect_caldav(make_ctx(), **{key: str(body.get(key) or '') for key in ('login', 'password', 'server_url', 'alias')},
                                             preset=str(body.get('preset') or 'caldav'))
        except (ops.ProviderError, ValueError) as exc:
            return _err(str(exc))
        return JSONResponse(result, status_code=200 if result.get('status') == 'connected' else 400)

    async def disconnect_account(request):
        body = await _body(request)
        return JSONResponse(json.loads(tools.cal_settings(make_ctx(), action='disconnect', calendar_id=str(body.get('account_id') or ''), confirm=True)))

    async def sync_now(request):
        ctx = make_ctx()
        ctx.store.set_setting("sync_requested_at", iso_utc(ctx.now()))
        return JSONResponse({"status": "accepted"})

    api.register_route("agenda", agenda, methods=("GET",))
    api.register_route("status", status, methods=("GET",))
    api.register_route('draft', draft, methods=('GET', 'POST'))
    api.register_route("event", event_create, methods=("POST",))
    api.register_route("event/get", event_get, methods=("GET",))
    api.register_route('event/link', event_link, methods=('POST',))
    api.register_route("event/update", event_update, methods=("POST",))
    api.register_route("event/delete", event_delete, methods=("POST",))
    api.register_route("reminders", reminders_get, methods=("GET",))
    api.register_route("reminders/save", reminders_save, methods=("POST",))
    api.register_route("sync", sync_now, methods=("POST",))
    api.register_route("oauth/callback", oauth_callback, methods=("GET",))
    api.register_route('oauth/begin', oauth_begin, methods=('POST',))
    api.register_route('oauth/complete', oauth_complete, methods=('POST',))
    api.register_route('accounts/connect', connect_account, methods=('POST',))
    api.register_route('accounts/disconnect', disconnect_account, methods=('POST',))
