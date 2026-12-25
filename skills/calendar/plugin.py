"""Ouroboros calendar skill — extension entry point (PluginAPI 2.0).

Runs as a short-lived child per call because the manifest declares isolated
dependencies; the long-lived work (sync, retries, reminders) lives in the
``calendar_worker`` companion (``scripts/worker.py``). ``register()`` is cheap
and idempotent: schema migration is guarded by ``schema_version``.
"""

from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import tools  # noqa: E402
import management  # noqa: E402
import work_source  # noqa: E402
from routes import register_routes  # noqa: E402

TOOL_DESCRIPTIONS = {
    "cal_status": (
        "Состояние календаря: now_local/today/timezone (считай «сегодня/завтра» от них), аккаунты и календари с ролями "
        "(показывать / источник занятости / публикация «Занят»), число событий сегодня, ожидающие и конфликтные записи, "
        "правила напоминаний и канал доставки, состояние фонового процесса, next_step. Вызывай первым."
    ),
    "cal_events": (
        "События за период (по умолчанию сегодня), уже развёрнутые повторения (≤50, есть next_offset). start/end — ISO 8601 "
        "(без offset = местное время владельца). calendars — явные id/имена; алиас или имя провайдера работает только при однозначном выборе. 'all' — default плюс набор публикации, не весь аккаунт. Без calendars читаются все. query — поиск. "
        "include_hidden=true (по умолчанию) показывает и служебные события-распорядок. id — одно событие с назначениями, у события Google также event_url (его страница) и google_meet; при конфликте читает текущую версию провайдера и возвращает local/provider и resolution_token."
    ),
    "cal_create": (
        "Создать событие владельца. calendars: '' — календарь по умолчанию; 'all'/'busy_set' — календарь по умолчанию плюс сохранённый набор "
        "публикации занятости (не все календари подряд); список id/имён — конкретные (первый получает полное содержание, остальные — копии по правилу календаря, "
        "обычно «Занят»). hidden=true — служебное событие (распорядок/заметка планировщика, в виджете по переключателю); "
        "availability: busy | free | soft (soft = «обычно», гибкое предпочтение). reminders — минуты до начала. rrule — RFC 5545 "
        "(FREQ=WEEKLY;BYDAY=MO). Разовое или постоянное поручение задаёт основание действия; confirm=true применяет предварительно выбранное действие. Приглашения участникам — send_invites. "
        "google_meet=true — добавить ссылку Google Meet, когда о ней просят; первым должен быть календарь Google с правом записи. "
        "Предпросмотр вернёт событие, destinations (куда оно ляжет) и request_id, выданный именно для них: передай его с confirm=true и теми же аргументами. "
        "Без него или если событие либо календари с тех пор изменились, ничего не создаётся — придёт новый предпросмотр. "
        "После обрыва повтори этот же вызов — он вернёт то же событие и состояние каждого календаря. "
        "Ответ: event_url (у Google) и google_meet.status = ready (есть url) | pending | failed | cancelled | unknown."
    ),
    "cal_update": (
        "Изменить событие: перенос (start/end/duration_min), название, описание, место, скрытость, availability, "
        "напоминания (reminders: минуты до начала; [] — у этого события без напоминаний; 'default' — снова по общим правилам), участники, "
        "ответ на приглашение (response: accepted|declined|tentative), набор календарей (calendars — явная смена назначений). "
        "link_action=source|detach|follow — отдельно выбрать источник связи, отделить выбранную запись или явно вернуть копию к источнику. "
        "Правка копии не изменяет источник; источник обновляет только following-копии. Для повторяющихся: id вхождения (…@дата) + scope=this — только эта дата; scope=all — всё расписание; scope=following — начиная "
        "с этой даты. Определи охват по поручению; при неясности уточни. Предпросмотр scope=all|following и любого link_action возвращает expected_series_id — "
        "привязку показанной записи. Передай значение без изменений с confirm=true. Для полученной даты Google оно обязательно при scope=all|following "
        "и любом link_action, даже follow со scope=this: без него ответ argument_required; при смене привязки — error, повтори предпросмотр. "
        "Ожидающая дата остаётся отдельным событием; передай её привязку и для scope=this, если она есть в предпросмотре. Если правка прошла, а назначение календарей в том же вызове отклонено, error несёт assignments первой правки. При конфликте сначала cal_events(id), затем обоснованный поручением/ответом владельца выбор resolution=local|provider и resolution_token из снимка без других правок. confirm=true применяет действие."
    ),
    "cal_delete": (
        "Удалить выбранное событие: только источник удаляет его following-копии; удаление копии не затрагивает источник. Для повторяющихся — scope и expected_series_id как у cal_update; при сомнении спроси "
        "владельца: удалить одну дату или всё расписание. confirm=true обязателен."
    ),
    "cal_free": (
        "Свободные окна не короче duration_min в рабочие часы по календарям-источникам занятости (sources — иначе все с ролью «источник»). "
        "Возвращает slots и soft_overlaps (пересечения с «обычно», это предпочтение, не бронь). Выбирай окно в рамках разового или постоянного поручения; предложи варианты, когда выбор нужен владельцу."
    ),
    "cal_reminders": (
        "Правила напоминаний Уробороса (без модели): list; set_default/set_hidden/set_calendar/clear_calendar с offsets (минуты); "
        "enable_calendar/disable_calendar — режим «напоминает Уроборос» для внешнего календаря (переносит времена провайдера, глушит его дубли). "
        "Изменения — confirm=true. disable_calendar по умолчанию восстанавливает Google defaults; restore_provider=false выключает только местные уведомления. Напоминания конкретного события — через cal_update(reminders=…)."
    ),
    "cal_settings": (
        "Настройки и источники: get; set (working_hours '09:00-19:00', timezone IANA, preferences — текстовые пожелания владельца); "
        "set_calendar (visible / busy_source / publish_busy / publish_mode full|busy / default / name); new_local_calendar; reload_yandex "
        "(прежний YANDEX_CALDAV_ACCOUNTS); connect_google (ссылка для входа в браузере, public_base_url для удалённой установки/префикса; "
        "где вход хранит сам Ouroboros — status=sign_in_on_card: вход и отключение на карточке Календаря); reload_google; disconnect; sync_now. "
        "Обычная форма аккаунтов находится в виджете. Изменения — confirm=true; для чтения в Advises доступны cal_status/cal_calendars."
    ),
    'cal_calendars': ('Читать подключённые календари и возможности аккаунтов; account_id/calendar_id — точные ID. refresh=true обновляет список у провайдера. '
                      'include_acl=true читает права выбранного календаря. request_id читает сохранённый результат cal_manage, не повторяя действие.'),
    'cal_manage': ('Управлять календарями целиком: create/update/delete/share/unshare. changes: name/description/timezone; sharing: type(user/group/domain/default), '
                   'role,send_notifications; grantee and rule_id are top-level destinations (required for share/unshare). Результат preview без confirm; confirm=true применяет действие в рамках разового/постоянного поручения. '
                   'request_id повторяет только receipt, не запрос. uncertain требует сверки через cal_calendars/провайдера, не слепого повтора. '
                   'Доступ CalDAV настраивается на сайте сервера, если API не поддерживает операцию.'),
    'cal_work': ('Читать сроки из Calendar. Preview для точного event_id одной встречи/вхождения или series_ids выбранных серий; '
                 'minutes_before либо days_before + at (HH:MM) + timezone (IANA). Для расписания с watch.mode=windows '
                 'передай возвращённые arguments целиком, включая anchors для повторов, без action. Lookup с теми же '
                 'аргументами и key сверяет текущую встречу и возвращает id вхождения. При not_found/unavailable сначала выясни её состояние.'),
}

_ATTENDEE = {'type': 'object', 'properties': {'email': {'type': 'string'}}, 'required': ['email']}
_ATTENDEES = {'anyOf': [
    {'type': 'array', 'items': {'anyOf': [{'type': 'string'}, _ATTENDEE]}},
    {'type': 'string'}, _ATTENDEE]}
_ATTENDEE_ADDRESSES = {
    'type': 'array', 'items': {'type': 'string'},
    'description': 'Exact email addresses for rich/encoded attendees; use retry_arguments when preparation is needed.'}

_WORK_SELECTION = {
    'event_id': {'type': 'string', 'maxLength': 200, 'description': 'Exact cal_events ID for one event or occurrence, including its slot if virtual.'},
    'series_ids': {'type': 'array', 'items': {'type': 'string', 'maxLength': 200},
                   'minItems': 1, 'maxItems': work_source.MAX_SERIES, 'uniqueItems': True},
    'minutes_before': {'type': 'integer', 'minimum': 1, 'maximum': work_source.MAX_LEAD_DAYS * 1440},
    'days_before': {'type': 'integer', 'minimum': 0, 'maximum': work_source.MAX_LEAD_DAYS},
    'at': {'type': 'string'}, 'timezone': {'type': 'string'},
    'anchors': {'type': 'array', 'maxItems': work_source.MAX_SERIES,
                'description': 'For a series or virtual occurrence, copy the exact immutable anchors returned by preview.',
                'items': {'type': 'object', 'properties': {
                    **{key: {'type': 'string'} for key in sorted(work_source.CLOCK_FIELDS - {'all_day'})},
                    'all_day': {'type': 'boolean'}}, 'required': sorted(work_source.CLOCK_FIELDS),
                    'additionalProperties': False}},
}

_EXPECTED_SERIES = {'type': 'string', 'description': 'Copy expected_series_id unchanged from the preview when confirming. '
                    'Required for a received Google date with scope=all|following or any link_action, including follow with scope=this. '
                    'A waiting date can also return a binding for scope=this: pass it back so a move or attachment since preview is refused.'}

SCHEMAS = {
    "cal_status": {"type": "object", "properties": {}},
    'cal_work': {'type': 'object', 'properties': {
        **_WORK_SELECTION, 'action': {'type': 'string', 'enum': ['preview', 'windows', 'lookup'], 'default': 'windows'},
        'key': {'type': 'string', 'pattern': '^[a-f0-9]{32}$'}},
        'additionalProperties': False},
    "cal_events": {"type": "object", "properties": {
        "start": {"type": "string"}, "end": {"type": "string"}, "calendars": {"type": "string"}, "query": {"type": "string"},
        "id": {"type": "string"}, "include_hidden": {"type": "boolean", "default": True},
        "limit": {"type": "integer", "default": 50}, "offset": {"type": "integer", "default": 0}}},
    "cal_create": {"type": "object", "properties": {
        "title": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"}, "duration_min": {"type": "integer", "default": 60},
        "all_day": {"type": "boolean", "default": False}, "calendars": {"type": "string"}, "hidden": {"type": "boolean", "default": False},
        "availability": {"type": "string", "enum": ["busy", "free", "soft"]}, "description": {"type": "string"}, "location": {"type": "string"},
        "attendees": _ATTENDEES, "attendee_addresses": _ATTENDEE_ADDRESSES, "send_invites": {"type": "boolean", "default": False},
        "reminders": {"type": "array", "items": {"type": "integer"}}, "rrule": {"type": "string"},
        "google_meet": {"type": "boolean", "default": False},
        "request_id": {"type": "string", "pattern": "^(meet_[0-9a-f]{12}_[0-9a-f]{16})?$",
                       "description": "Only with google_meet=true: copy it unchanged from the preview, never make one up; a repeat returns the same event."},
        "confirm": {"type": "boolean", "default": False}}, "required": ["title", "start", "confirm"]},
    "cal_update": {"type": "object", "properties": {
        "id": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"}, "duration_min": {"type": "integer"},
        "all_day": {"type": "boolean"}, "title": {"type": "string"}, "description": {"type": "string"}, "location": {"type": "string"},
        "hidden": {"type": "boolean"}, "availability": {"type": "string", "enum": ["busy", "free", "soft"]}, "calendars": {"type": "string"},
        "attendees": _ATTENDEES, "attendee_addresses": _ATTENDEE_ADDRESSES,
        "reminders": {"anyOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "string", "enum": ["default"]}]},
        "resolution": {"type": "string", "enum": ["local", "provider"]}, "resolution_token": {"type": "string"},
        'link_action': {'type': 'string', 'enum': ['source', 'detach', 'follow']},
        "rrule": {"type": "string"}, "response": {"type": "string", "enum": ["accepted", "declined", "tentative"]},
        "scope": {"type": "string", "enum": ["this", "following", "all"], "default": "this"},
        "expected_series_id": _EXPECTED_SERIES,
        "send_updates": {"type": "boolean", "default": False}, "confirm": {"type": "boolean", "default": False}}, "required": ["id", "confirm"]},
    "cal_delete": {"type": "object", "properties": {
        "id": {"type": "string"}, "scope": {"type": "string", "enum": ["this", "following", "all"], "default": "this"},
        "expected_series_id": _EXPECTED_SERIES,
        "send_updates": {"type": "boolean", "default": False}, "confirm": {"type": "boolean", "default": False}}, "required": ["id", "confirm"]},
    "cal_free": {"type": "object", "properties": {
        "start": {"type": "string"}, "end": {"type": "string"}, "duration_min": {"type": "integer", "default": 60},
        "sources": {"type": "string"}, "working_hours": {"type": "string"}, "max_slots": {"type": "integer", "default": 6}}},
    "cal_reminders": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["list", "set_default", "set_hidden", "set_calendar", "clear_calendar", "enable_calendar", "disable_calendar"], "default": "list"},
        "offsets": {"type": "array", "items": {"type": "integer"}}, "calendar_id": {"type": "string"},
        'restore_provider': {'type': 'boolean', 'default': True},
        "confirm": {"type": "boolean", "default": False}}},
    "cal_settings": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["get", "set", "set_calendar", "new_local_calendar", "reload_yandex", "connect_google", "reload_google", "disconnect", "sync_now"], "default": "get"},
        "calendar_id": {"type": "string"}, "visible": {"type": "boolean"}, "busy_source": {"type": "boolean"}, "publish_busy": {"type": "boolean"},
        "publish_mode": {"type": "string", "enum": ["full", "busy"]}, "default": {"type": "boolean"}, "name": {"type": "string"},
        "working_hours": {"type": "string"}, "timezone": {"type": "string"}, "preferences": {"type": "string"},
        'public_base_url': {'type': 'string'},
        "confirm": {"type": "boolean", "default": False}}},
    'cal_calendars': {'type': 'object', 'properties': {
        'account_id': {'type': 'string'}, 'calendar_id': {'type': 'string'}, 'include_acl': {'type': 'boolean', 'default': False},
        'refresh': {'type': 'boolean', 'default': False}, 'request_id': {'type': 'string'}}},
    'cal_manage': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['create', 'update', 'delete', 'share', 'unshare']},
        'account_id': {'type': 'string'}, 'calendar_id': {'type': 'string'}, 'request_id': {'type': 'string'},
        'grantee': {'type': 'string', 'description': 'Share destination: email or domain. Use this top-level field for the recipient.'},
        'rule_id': {'type': 'string', 'description': 'ACL rule to remove, from cal_calendars(include_acl=true).'},
        'changes': {'type': 'object', 'properties': {'name': {'type': 'string'}, 'description': {'type': 'string'}, 'timezone': {'type': 'string'}}, 'additionalProperties': False},
        'sharing': {'type': 'object', 'properties': {
            'type': {'type': 'string', 'enum': ['user', 'group', 'domain', 'default']}, 'value': {'type': 'string', 'description': 'Legacy mirrored value; top-level grantee is required for a named recipient. Conflicting values are rejected.'},
            'role': {'type': 'string', 'enum': ['none', 'freeBusyReader', 'reader', 'writer', 'owner']},
            'rule_id': {'type': 'string', 'description': 'Legacy mirrored value; top-level rule_id is required for unshare.'}, 'send_notifications': {'type': 'boolean', 'default': False}}, 'additionalProperties': False},
        'confirm': {'type': 'boolean', 'default': False}}, 'required': ['action']},
}

WIDGET_RENDER = {"kind": "module", "entry": "widget.js", "start": "auto", "appearance": "host", "span": 2}


def _attendee_arguments(arguments):
    """Expose rich guest destinations on the caller's next Host-checked invocation.

    Plain address arrays already carry the target. Preserve provider metadata
    and legacy encoded lists instead of dropping them during preparation.
    """
    value = arguments.get('attendees')
    if value is None:
        return None
    people = tools._list(value)
    addresses = [str(person.get('email') or '').strip() if isinstance(person, dict)
                 else str(person).strip() for person in people]
    addresses = [address for address in addresses if address]
    plain = isinstance(value, list) and all(isinstance(person, str) for person in value)
    supplied = arguments.get('attendee_addresses')
    if (plain and supplied is None) or supplied == addresses:
        return None
    return {'status': 'needs_arguments', 'code': 'canonical_attendee_addresses_required',
            'message': 'Retry with the exact attendee_addresses below; no event was changed or invitation sent.',
            'retry_arguments': {**arguments, 'attendee_addresses': addresses}}


def register(api):
    def make_ctx():
        return tools.Context(api)

    def bind(fn):
        def handler(**kwargs):
            try:
                if fn in (tools.cal_create, tools.cal_update):
                    preparation = _attendee_arguments(kwargs)
                    if preparation:
                        return tools.json_dumps(preparation)
                if fn is work_source.cal_work:
                    from work_provider import confirm
                    return fn(api.get_state_dir(), **kwargs, confirm=lambda checks, timing: confirm(api, checks, timing))
                return fn(make_ctx(), **kwargs)
            except Exception as exc:  # never raise into the agent; disclose
                return tools.json_dumps({"status": "error", "message": f"{type(exc).__name__}: {exc}"})
        handler.__name__ = fn.__name__
        return handler

    for name in TOOL_DESCRIPTIONS:
        module = (management if name in ('cal_calendars', 'cal_manage') else
                  work_source if name == 'cal_work' else tools)
        api.register_tool(name=name, description=TOOL_DESCRIPTIONS[name], schema=SCHEMAS[name], handler=bind(getattr(module, name)))

    register_routes(api, make_ctx)
    api.register_ui_tab("calendar", "Календарь", icon="📅", render=WIDGET_RENDER)
    api.register_companion_process("calendar_worker")
