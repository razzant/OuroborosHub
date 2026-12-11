"""telephony: phone calls for Ouroboros through a pluggable provider line.

The ``phone_line`` companion holds the line (a SIP account by default) and joins
live calls as a meeting peer; these tools only talk to it over its private
control channel in the skill's state directory. The conversation itself is the
host's Live Conversation on whichever voice engine the owner selected.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any, Dict

from .phone import config as line_config
from .phone.control import ControlUnavailable, request

COMPANION = "phone_line"
DIAL_TIMEOUT_SEC = 75
CONTROL_TIMEOUT_SEC = 20

_STATE_DIR: pathlib.Path = pathlib.Path(".")
_API: Any = None


def _reply(payload: Dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False)
    if payload.get("ok") is False:
        return f"⚠️ {payload.get('code') or 'PHONE_REFUSED'}: {payload.get('message') or ''}\n{body}"
    return body


def _ask(op: str, args: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    try:
        return request(_STATE_DIR, op, args, timeout_sec=timeout)
    except ControlUnavailable as exc:
        return {"ok": False, "code": "PHONE_COMPANION_UNAVAILABLE", "reason": exc.reason, "message": str(exc)}


def _metadata(ctx: Any) -> Dict[str, Any]:
    metadata = getattr(ctx, "task_metadata", None)
    return metadata if isinstance(metadata, dict) else {}


def voice_call_id(ctx: Any) -> str:
    """The live call whose voice turn this tool runs in (the owner's call or a Presence call), else ``""``.

    Read from the host's own task record (``execution_transport``, kind ``live_conversation``), never from the
    tool's arguments."""
    transport = _metadata(ctx).get("execution_transport")
    if isinstance(transport, dict) and transport.get("kind") == "live_conversation":
        return str(transport.get("call_id") or "").strip()[:200]
    return ""


def owner_live_call_id(ctx: Any) -> str:
    """The owner's own live call this turn runs in, else ``""``.

    A Presence voice call carries the same transport kind, so the kind alone proves nothing. Only the owner's call
    opened at the host's call door is stamped ``host_fact = {kind: call_open, call_id: <the same call>}``
    (Ouroboros 7.10 and newer); a turn admitted through a Presence place carries ``presence`` metadata and is never
    the owner's call. The older ``live_call`` key is not read: no host stamps it, and nothing may stand in for the
    host's own stamp."""
    metadata = _metadata(ctx)
    call_id = voice_call_id(ctx)
    fact = metadata.get("host_fact")
    if not call_id or metadata.get("presence") or not isinstance(fact, dict):
        return ""
    if fact.get("kind") != "call_open" or str(fact.get("call_id") or "").strip() != call_id:
        return ""
    return call_id


def live_call_id(ctx: Any) -> str:  # the name earlier versions exported
    return owner_live_call_id(ctx)


def proof(ctx: Any) -> Dict[str, str]:
    """What the line may check a tool call against: facts of the host's task record, never tool inputs."""
    return {"task_id": str(getattr(ctx, "task_id", "") or "")[:200], "owner_call_id": owner_live_call_id(ctx),
            "voice_call_id": voice_call_id(ctx)}


def phone_call(ctx: Any = None, *, number: str = "", purpose: str = "", brief: str = "",
               owner_approved: bool = False) -> str:
    args = {"number": number, "purpose": purpose, "brief": brief, "owner_approved": owner_approved is True,
            "proof": proof(ctx)}
    return _reply(_ask("dial", args, DIAL_TIMEOUT_SEC))


def _handle(account_id: Any, conversation_id: Any, call_ref: Any) -> Dict[str, str]:
    return {"account_id": str(account_id or ""), "conversation_id": str(conversation_id or ""),
            "call_ref": str(call_ref or "")}


def phone_hangup(ctx: Any = None, *, account_id: str = "", conversation_id: str = "", call_ref: str = "") -> str:
    args = {**_handle(account_id, conversation_id, call_ref), "proof": proof(ctx), "reason": "agent_hangup"}
    return _reply(_ask("hangup", args, CONTROL_TIMEOUT_SEC))


def phone_send_dtmf(ctx: Any = None, *, account_id: str = "", conversation_id: str = "", call_ref: str = "",
                    digits: str = "") -> str:
    args = {**_handle(account_id, conversation_id, call_ref), "proof": proof(ctx), "digits": digits}
    return _reply(_ask("dtmf", args, CONTROL_TIMEOUT_SEC))


def phone_status(ctx: Any = None) -> str:
    return _reply({**_ask("status", {"proof": proof(ctx)}, CONTROL_TIMEOUT_SEC),
                   "in_owner_live_call": bool(owner_live_call_id(ctx))})


# -- routes -----------------------------------------------------------------------------------------


def _json(payload: Dict[str, Any], status: int = 200):
    from starlette.responses import JSONResponse
    return JSONResponse(payload, status_code=status)


def _account(config: Dict[str, Any]) -> str:
    sip = config.get("sip") or {}
    user = str(sip.get("username") or "").strip()
    domain = str(sip.get("domain") or "").strip() or str(sip.get("registrar") or "").strip()
    return f"{user}@{domain}" if user and domain else ""


def _requested_account(request: Any) -> str:
    try:
        value = request.query_params.get("account_id")
    except Exception:
        value = None
    return str(value or "").strip()


async def _status_route(request: Any):
    """The line for a Place sheet, Connect and the skill card.

    With ``?account_id=``, only that account: the line's real state when it is the account the line is
    registered as now; "restarting" when it is the saved account the line has not yet taken up between calls;
    otherwise "not this line" with no facts of the line. The reply names exactly the asked account, never a
    neighbour or a Connect candidate. Settings that cannot be read do not hide the running line. Without the query
    (Connect, the card), the line as it is, and the saved account to connect when settings are available."""
    asked = _requested_account(request)
    await asyncio.to_thread(apply_saved_password, _API)
    settings_error = None
    try:
        config = await asyncio.to_thread(line_config.load, _STATE_DIR)
    except line_config.ConfigUnavailable as exc:
        config = {}
        settings_error = {"code": exc.code, "message": str(exc)}
    live = await asyncio.to_thread(_ask, "status", {}, 5)
    settings_error = settings_error or live.get("settings_error")
    line = (live.get("line") or {}) if live.get("ok") else {}
    actual = str(line.get("account") or "")         # the identity the running line has, registered or trying
    saved = _account(config) if not settings_error else ""   # the account the settings name (maybe not yet taken)
    state = line.get("registration") or ("companion not running" if not live.get("ok") else "unknown")
    busy = bool(live.get("on_call") or live.get("line_busy")) if live.get("ok") else False
    labels = {"direct_message": "A phone call to this line",
              "signal.outgoing": "Outgoing call requests from your work"}
    if asked and asked != actual:
        pending = asked == saved
        payload: Dict[str, Any] = {
            "account_id": asked, "title": "Phone line", "labels": labels, "on_call": False, "line": {},
            "text": ("Restarting with new settings" if pending and live.get("ok") else
                     "Line not running" if pending else
                     "Settings unavailable" if settings_error else "Not this line's account"),
            "tone": "warn", "connect": [],
        }
        if settings_error:
            payload["settings_error"] = settings_error
        return _json(payload)
    text = ("On a call" if busy else
            "Registered" if state == "registered" else
            "Settings unavailable" if settings_error else
            "Not configured" if not (actual or saved) else f"Line {state}")
    tone = "ok" if state == "registered" and not settings_error and not live.get("usage_error") else "warn"
    payload = {"title": "Phone line", "text": text, "tone": tone, "line": line, "on_call": busy, "labels": labels}
    if asked:
        payload["account_id"] = asked
    if settings_error:
        payload["settings_error"] = settings_error
    if live.get("usage_error"):
        payload["usage_error"] = live["usage_error"]
    account = saved if not asked else ""
    payload["connect"] = [{"account_id": account, "conversation_id": "", "label": f"Line {account}"}] if account else []
    return _json(payload)


async def _settings_route(request: Any):
    if request.method == "GET":
        try:
            config = await asyncio.to_thread(line_config.load, _STATE_DIR)
        except line_config.ConfigUnavailable as exc:
            return _json({"ok": False, "error": str(exc), "code": exc.code}, 503)
        return _json(line_config.to_form(config))
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return _json({"ok": False, "error": "Expected the phone line settings"}, 400)
    try:
        updated = await asyncio.to_thread(line_config.update_from_form, _STATE_DIR, body)
    except line_config.ConfigUnavailable as exc:
        return _json({"ok": False, "error": str(exc), "code": exc.code}, 503)
    except ValueError as exc:
        return _json({"ok": False, "error": str(exc)}, 400)
    await asyncio.to_thread(apply_saved_password, _API)
    return _json({"ok": True, "message": "Saved. The line restarts with these settings between calls.",
                  **line_config.to_form(updated)})


REFRESH_SECONDS = 45
TERMINAL_REFRESH_RESULTS = ("access_closed", "not_server", "unsupported")


def apply_saved_password(api: Any, ask=None) -> str:
    """Give the companion the SIP password saved in Settings, between calls only.

    ``refresh_companion_process`` without ``expected`` compares the companion's settings environment with
    Settings itself (PluginAPI 2.4) and restarts it only when they differ, so this skill never reads the
    password. A restart is never requested during a call, while one is still being closed (``line_busy``), or
    when the companion's call state is unknown (for example, when a ``status`` check timed out). Because the
    plugin never sees the password, a narrow race remains if the password was just changed and a call starts in
    the milliseconds between an idle ``status`` reply and the supervisor's ``SIGTERM``; in that case ``Daemon``
    catches ``SIGTERM`` and hangs up cleanly within the supervisor's stop grace. Older hosts apply a new
    password when the skill restarts.
    """
    if api is None or not hasattr(api, "refresh_companion_process"):
        return "unsupported"
    try:
        status = (ask or _ask)("status", {}, 5)
    except ControlUnavailable as exc:
        if exc.reason != "not_running":
            return "deferred_status_unknown"
        status = {"ok": False, "reason": "not_running"}
    except Exception:
        return "deferred_status_unknown"
    if not isinstance(status, dict):
        return "deferred_status_unknown"
    if status.get("ok") is True:
        if status.get("on_call") or status.get("line_busy") or status.get("active_call"):  # a call, or one closing
            return "deferred_call_active"
    elif status.get("reason") != "not_running":
        return "deferred_status_unknown"
    try:
        return str(api.refresh_companion_process(COMPANION))
    except Exception as exc:  # report, never raise into the host loop
        return f"error: {type(exc).__name__}"


def _password_watch(api: Any):
    async def watch() -> None:
        while True:
            outcome = await asyncio.to_thread(apply_saved_password, api)  # it blocks: off the host extension loop
            if outcome in TERMINAL_REFRESH_RESULTS:
                return
            await asyncio.sleep(REFRESH_SECONDS)
    return watch


SETTINGS_FIELDS = [
    {"name": "profile", "label": "Provider profile", "type": "select",
     "options": [{"value": "generic", "label": "Generic SIP (registrar or cloud PBX over UDP, IPv4, G.711)"},
                 {"value": "twilio", "label": "Twilio SIP Domain (registration)"}]},
    {"name": "registrar", "label": "Registrar host", "type": "text",
     "placeholder": "sip.example.com or mydomain.sip.twilio.com"},
    {"name": "port", "label": "Registrar port (UDP)", "type": "number", "placeholder": "5060"},
    {"name": "domain", "label": "SIP domain (if not the registrar)", "type": "text"},
    {"name": "username", "label": "SIP username", "type": "text"},
    {"name": "auth_username", "label": "Auth username (if different)", "type": "text"},
    {"name": "display_name", "label": "Display name", "type": "text"},
    {"name": "caller_id", "label": "Caller ID user part for outgoing calls (optional)", "type": "text"},
    {"name": "outbound_proxy", "label": "Outbound proxy host[:port] (optional)", "type": "text"},
    {"name": "expires", "label": "Registration interval, seconds", "type": "number", "placeholder": "300 (Twilio: 600-3600)"},
    {"name": "register", "label": "Register with the registrar (off for an IP-authenticated trunk)", "type": "checkbox"},
    {"name": "trusted_sources", "label": ("Extra hosts allowed to send calls: host names, IPv4 addresses or IPv4 "
                                          "ranges up to /8 such as 203.0.113.0/28, one per line (no IPv6)"),
     "type": "textarea"},
    {"name": "allowed_prefixes", "label": "Outgoing calls allowed to (one prefix per line, e.g. +7). Empty: no outgoing calls",
     "type": "textarea"},
    {"name": "extra_blocked_prefixes", "label": "Also never call (prefixes, one per line)", "type": "textarea"},
    {"name": "inbound_policy", "label": "Incoming calls", "type": "select",
     "options": [{"value": "off", "label": "Off: decline every call"},
                 {"value": "allowlist", "label": "Only from the numbers below"},
                 {"value": "all", "label": "From anyone (the Phone place still decides)"}]},
    {"name": "inbound_allowlist", "label": "Numbers allowed to call in (E.164, one per line)", "type": "textarea"},
    {"name": "max_call_seconds", "label": "Longest call, seconds (60-1800)", "type": "number", "placeholder": "600"},
    {"name": "calls_per_day", "label": "Calls per day (both directions)", "type": "number", "placeholder": "20"},
    {"name": "dial_cooldown_seconds", "label": "Pause between outgoing calls, seconds", "type": "number",
     "placeholder": "30"},
]


def register(api: Any) -> None:
    global _STATE_DIR, _API
    _STATE_DIR = pathlib.Path(api.get_state_dir())
    _API = api
    handle_props = {
        "account_id": {"type": "string", "description": "The call handle's account_id (from phone_call or a phone "
                                                        "line notice on the call)."},
        "conversation_id": {"type": "string", "description": "The call handle's conversation_id."},
        "call_ref": {"type": "string", "description": "The call handle's call_ref: this one physical call."},
    }
    api.register_tool(
        "phone_call", phone_call,
        description=(
            "Place a phone call through the owner's phone line. Call only a number your owner named or confirmed "
            "for this purpose (owner_approved=true); otherwise ask them first. From the owner's live call, the "
            "person called joins that call and you talk to them there. From other work, the line asks the Phone "
            "place to open a Presence call (Ouroboros 7.11+, and only if the owner let that place take outgoing "
            "call requests) and dials only once it opened; the purpose and brief reach that call as a note "
            "attributed to your work, not as the owner's words. Returns while it rings, with the call's handle "
            "(account_id, conversation_id, call_ref) for phone_hangup and phone_send_dtmf. The line refuses "
            "numbers outside the allowed prefixes, premium or satellite ranges, a second simultaneous call, and "
            "calls beyond the daily limit."),
        schema={"type": "object", "properties": {
            "number": {"type": "string", "description": "E.164 number, e.g. +74951234567."},
            "purpose": {"type": "string", "description": "Why you call, in one or two sentences (said to no one; "
                                                        "the call sees it as your work's note)."},
            "brief": {"type": "string", "description": "What you may say and agree to, facts you may share, and "
                                                      "what needs the owner's confirmation first."},
            "owner_approved": {"type": "boolean", "description": "True only if your owner named this number or "
                                                                "confirmed calling it."},
        }, "required": ["number", "purpose", "owner_approved"], "additionalProperties": False},
        timeout_sec=DIAL_TIMEOUT_SEC + 15,
    )
    api.register_tool(
        "phone_hangup", phone_hangup,
        description=("Hang up one phone call (or stop it ringing), named by its handle. Say goodbye first. Only the "
                     "work that placed the call, or the live call it runs in, may hang it up. Success confirms "
                     "local closure, not receipt by the other side."),
        schema={"type": "object", "properties": dict(handle_props),
                "required": ["account_id", "conversation_id", "call_ref"], "additionalProperties": False},
        timeout_sec=CONTROL_TIMEOUT_SEC + 5,
    )
    api.register_tool(
        "phone_send_dtmf", phone_send_dtmf,
        description=("Press keys on one answered phone call, named by its handle (voice menus, extensions): 0-9, "
                     "*, #, A-D. Success means the line accepted the keys; it does not confirm the callee received them."),
        schema={"type": "object", "properties": {
            **handle_props, "digits": {"type": "string", "description": "Keys in order, e.g. 1 or 2#."}},
                "required": ["account_id", "conversation_id", "call_ref", "digits"], "additionalProperties": False},
        timeout_sec=CONTROL_TIMEOUT_SEC + 5,
    )
    api.register_tool(
        "phone_status", phone_status,
        description=("The phone line: registration, whether it is busy, limits and settings errors. Also the calls "
                     "this work placed or runs on, with their handles, state, duration and outcome; never other "
                     "work's calls. The call's words are in the call's own room, not here."),
        schema={"type": "object", "properties": {}, "additionalProperties": False}, timeout_sec=CONTROL_TIMEOUT_SEC + 5,
    )
    api.register_route("status", _status_route, methods=("GET",))
    api.register_route("settings/save", _settings_route, methods=("GET", "POST"))
    api.register_settings_section("connection", "Phone line", schema={"components": [
        {"type": "markdown", "text": (
            "The SIP password is a Settings secret (`TELEPHONY_SIP_PASSWORD`): ask Ouroboros to request it, "
            "and grant it to this skill; the line picks it up by itself between calls. Other settings are saved "
            "here; the line restarts with them between calls. "
            "Calls need Calls (beta) and a voice engine (Gemini Live, Grok or OpenAI Realtime) with its key.")},
        {"type": "form", "route": "settings/save", "method": "POST", "submit_label": "Save phone line settings",
         "fields": SETTINGS_FIELDS},
    ]})
    api.register_companion_process(COMPANION)
    if hasattr(api, "refresh_companion_process"):
        api.register_supervised_task("password_watch", _password_watch(api), restart_policy="on_failure",
                                     max_restarts=10)
