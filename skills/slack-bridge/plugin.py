from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from starlette.responses import JSONResponse

from .lib.host_adapter import HostContractError, bind_place, normalize_binding_id
from .lib.local_settings import (
    NEW_ROOT_CHANNELS, LocalSettingsError, load_local_settings, normalize_channel_ids, settings_path,
)
from .lib.slack_api import (
    SlackApiError,
    SlackClient,
    SlackConfigurationError,
    TEXT_FORMATS,
    chunk_message,
    is_member_id,
    normalize_text_format,
    refuse_reserved_method,
)
from .lib.redaction import redact, redact_status
from .lib.status_summary import summarize as summarize_status
from .lib.store import BridgeStore, derive_link_state
from .lib.read_tools import register_read_tools
from .lib.tool_results import register_json_tool


def _state_dir(api: Any) -> pathlib.Path:
    return pathlib.Path(api.get_state_dir())


def _settings_path(api: Any) -> pathlib.Path:
    return settings_path(_state_dir(api))


def _load_local_settings(api: Any) -> dict[str, Any]:
    """Absent settings are ``{}``; unreadable settings raise LocalSettingsError."""

    return load_local_settings(_state_dir(api))


def _save_local_settings(api: Any, value: dict[str, Any]) -> None:
    path = _settings_path(api)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp.{time.time_ns()}")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _validate_target(target: str) -> str:
    clean = str(target or "").strip()
    if not clean:
        raise SlackConfigurationError("channel_or_user is required")
    if clean.startswith(("#", "@")):
        raise SlackConfigurationError(
            "Use a stable Slack channel ID or member ID instead of a display name"
        )
    return clean


def _request_id(given: Any) -> str:
    """The caller's own ID as it is; a blank one is none: Ouroboros takes no report under it."""
    return str(given) if str(given or "").strip() else uuid.uuid4().hex


# slack_send answers with what became of its message when that is known this soon.
OUTCOME_WAIT_SECONDS = 10.0
_ENDS = ("delivered", "failed", "uncertain")
COMES_BACK = ("Queued; its outcome is not known yet. If it fails, or nobody can tell, that comes back here while this "
              "work runs, later to its room or its result.")


def _with_outcome(facts: dict[str, Any], store: BridgeStore, *, queued: bool, live: bool, comes_back: bool) -> dict[str, Any]:
    """slack_send's answer (``facts`` name the message): what became of its saved parts, looked up in this skill's store
    five times a second. They go one after another, so the first that has not arrived speaks for the message. The last
    look marks a message that is still open, so its bad end goes back to who sent it (BridgeStore.delivery_receipt);
    COMES_BACK says so where that is certain (``comes_back``). ``saved``: the last look failed, so nothing more is known.
    No wait in a ``live`` call, where a person listens, or for a request ID used before (not ``queued``)."""
    until = time.monotonic() + (OUTCOME_WAIT_SECONDS if queued and not live else 0)
    while True:
        parts, part, last = [], {"state": "saved"}, time.monotonic() >= until
        try:
            saved = store.delivery_receipt(facts["request_id"], owe_bad_end=queued and last)
            parts = saved.get("parts", [])
            part = min(parts, key=lambda one: one["state"] == "delivered")
        except (OSError, sqlite3.Error, ValueError):
            if not queued:
                return {"ok": False, "code": "receipt_source_unavailable",
                        "error": "Could not verify the saved request. No new send was queued."}
            # The message is saved, whatever the store says now: never an error that reads as a failed send.
        if last or part["state"] in _ENDS:
            break
        time.sleep(0.2)
    if not queued:
        first = parts[0]
        if (saved["kind"] != "text" or facts["target"] not in (first["target"], first["resolved_channel"])
                or facts["thread_ts"] != first["thread_ts"]):  # another conversation's, or no message at all
            return {"ok": False, "code": "request_id_conflict", "request_id": facts["request_id"],
                    "error": "This request ID belongs to a different saved request. No new send was queued."}
        facts = {**facts, "chunks_queued": len(parts)}
    state, sent = part["state"], [one for one in parts if one["provider_message_ts"]]
    lookup = f"slack_receipt(request_id={facts['request_id']!r}) reads what Slack did."
    bad = state in ("failed", "uncertain")
    several = bad and len(parts) > 1
    which = f"Part {int(part['part_id']) + 1} of {len(parts)}" if several else "It"
    notes = [] if queued else ["Nothing new was queued; this is about the message saved before under this request_id."]
    if 0 < len(sent) < len(parts):
        notes.append(f"Slack confirmed {len(sent)} of its {len(parts)} parts.")
    if state == "failed":
        notes.append(f"{which} is not tried again" + ("." if several else ": a corrected message needs a new request_id."))
    elif state == "uncertain":
        notes.append(f"{which} may already have reached the person. Read that conversation before repeating it.")
    elif state == "saved":
        notes.append(f"The message is saved, but its state could not be read now: {lookup}")
    elif state != "delivered":
        notes.append(COMES_BACK if comes_back else f"Queued is not sent: {lookup}")
    if several:
        notes.append(f"The other parts are tried all the same: {lookup} Send again only what is missing, under a new "
                     "request_id.")
    return {
        "ok": not bad,
        "state": {"pending": "queued", "leased": "queued"}.get(state, state),
        **({"note": " ".join(notes)} if notes else {}), **facts,
        **({"channel": sent[0]["resolved_channel"] or facts["target"],
            "confirmed_message_ts": [one["provider_message_ts"] for one in sent]} if sent else {}),
        **({"error": part["error"]} if bad else {"reason": part["error"]} if state == "held" else {}),
    }


def _make_slack_send(api: Any):
    def slack_send(
        ctx: Any = None,
        *,
        channel_or_user: str = "",
        text: str = "",
        thread_ts: str = "",
        request_id: str = "",
        text_format: str = "markdown",
    ) -> dict[str, Any]:
        target = _validate_target(channel_or_user)
        text_format = normalize_text_format(text_format)
        chunks = [chunk for chunk in chunk_message(text) if chunk.strip()]  # white space alone shows nobody anything
        if not chunks:
            return {"ok": False, "error": "text is required"}
        receipt = _request_id(request_id)
        origin = {"kind": "tool"}
        task_id = str(getattr(ctx, "task_id", "") or "")
        if task_id:
            origin["task_id"] = task_id
        metadata = getattr(ctx, "task_metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        presence = metadata.get("presence", {})
        event = presence.get("event", {}) if isinstance(presence, dict) else {}
        source_event_id = event.get("source_event_id") if isinstance(event, dict) else None
        if source_event_id:
            origin["source_event_id"] = str(source_event_id)
        store = BridgeStore(_state_dir(api))
        # What this Ouroboros offers: a report of each part's end, and a bad end's way back to the work that sent it.
        reporting, returns = map(store.runtime_value, ("presence_delivery_version", "presence_undelivered_return"))
        thread_ts = str(thread_ts or "").strip()
        queued = store.enqueue_outbox(
            request_id=receipt,
            target=target,
            thread_ts=thread_ts,
            chunks=chunks,
            text_format=text_format,
            origin=origin,
            delivery_reporting_version=reporting,
        )
        return _with_outcome(
            {"request_id": receipt, "chunks_queued": len(chunks), "target": target, "thread_ts": thread_ts}, store,
            queued=queued, live=metadata.get("execution_transport") is not None,
            comes_back=queued and bool(task_id) and reporting == returns == 1)

    return slack_send


def _make_status(api: Any):
    def read_status() -> dict[str, Any]:
        store_error = ""
        try:
            store = BridgeStore(_state_dir(api))
            try:
                payload = store.status()
            finally:
                store.close()
        except (sqlite3.Error, OSError, ValueError) as exc:
            # The queue store can't be read: say that, with the settings facts below, instead of failing the route.
            store_error = f"{type(exc).__name__}: {exc}"[:500]
            payload = {"socket_state": None, "link": {"companion_alive": False}, "store_error": store_error,
                       "observed_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")}
        identity = payload.pop("connector_identity", {})
        if payload.get("presence_identity") == 1 and identity:
            payload["identity"] = identity
        protected = api.get_settings(["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"])
        settings_error = ""
        try:
            binding_id = str(_load_local_settings(api).get("binding_id") or "").strip()
        except LocalSettingsError as exc:
            # A file nobody can read is not a missing binding. Say so, so the
            # widget cannot be read as "the owner never configured one".
            valid_binding_id, binding_state = "", "unreadable"
            settings_error = str(exc)
        else:
            try:
                valid_binding_id = normalize_binding_id(binding_id) if binding_id else ""
                binding_state = "configured" if valid_binding_id else "missing"
            except HostContractError:
                valid_binding_id = ""
                binding_state = "invalid"
        payload.update(
            {
                "has_bot_token": bool(protected.get("SLACK_BOT_TOKEN")),
                "has_app_token": bool(protected.get("SLACK_APP_TOKEN")),
                "has_presence_binding": bool(valid_binding_id),
                "binding_state": binding_state,
                "local_settings_error": settings_error,
            }
        )
        # Every free-text error field leaves without credentials, records of an older version included.
        secrets = (str(protected.get("SLACK_BOT_TOKEN") or ""), str(protected.get("SLACK_APP_TOKEN") or ""))
        redact_status(payload, secrets)
        store_error = redact(store_error, secrets)
        alive = payload["link"]["companion_alive"]
        payload["link"] = derive_link_state(payload, companion_alive=None if alive is None else bool(alive))
        if store_error:
            payload["link"] = {"state": "error", "detail": "store_unreadable", "companion_alive": None, "since": None,
                               "error": store_error}
        # One rule for the Places line and the card's first line: the same words, the worst current tone.
        summary = summarize_status(payload)
        payload.update(text=summary["text"], tone=summary["tone"], attention=summary["attention"],
                       title="Slack transport")
        return payload

    async def status(_request: Any = None) -> JSONResponse:
        # The store and both settings sources are file reads: they run beside the Host's HTTP loop.
        return JSONResponse(await asyncio.to_thread(read_status))

    return status


def _safe_name(value: str, fallback: str = "file") -> str:
    leaf = pathlib.PurePath(str(value or "")).name
    clean = re.sub(r"[^A-Za-z0-9._ -]+", "_", leaf).strip(" .")
    return clean[:180] or fallback


def _tool_origin(ctx: Any) -> dict[str, str]:
    origin = {"kind": "tool"}
    if getattr(ctx, "task_id", None):
        origin["task_id"] = str(ctx.task_id)
    metadata = getattr(ctx, "task_metadata", {})
    event = metadata.get("presence", {}).get("event", {}) if isinstance(metadata, dict) else {}
    if isinstance(event, dict) and event.get("source_event_id"):
        origin["source_event_id"] = str(event["source_event_id"])
    return origin


def _enqueue_mutation(api: Any, operation: str, payload: dict[str, Any], request_id: str = "", ctx: Any = None,
                      **row: Any) -> dict[str, Any]:
    request_id = _request_id(request_id)
    store = BridgeStore(_state_dir(api))
    inserted = store.enqueue_mutation(
        request_id=request_id, operation=operation, payload=payload,
        origin=_tool_origin(ctx), delivery_reporting_version=store.runtime_value("presence_delivery_version", 0),
        **row,
    )
    return {"ok": True, "state": "queued", "request_id": request_id,
            "operation": operation, "deduplicated": not inserted,
            "uncertainty": "Provider result is recorded after the companion runs; a lost response is reported as uncertain."}


def _turn_place(ctx: Any, account: str, conversation: str, thread_ts: str) -> dict[str, Any] | None:
    """The place Ouroboros admitted this very turn in, with its revision then, for a file to the same address.

    A connection made after that revision is another one (``bound_place_hold``). ``None`` for any other file.
    """
    metadata = getattr(ctx, "task_metadata", None)
    presence = metadata.get("presence") if isinstance(metadata, dict) else None
    event, place = ((presence.get(key) or {}) if isinstance(presence, dict) else {} for key in ("event", "place"))
    here = {"provider": "slack", "account_id": account, "conversation_id": conversation, "thread_id": thread_ts}
    if not (conversation and {key: event.get(key) for key in here} == here
            and place.get("place_id") and type(place.get("revision")) is int):
        return None
    return {"conversation_id": conversation, "thread_id": thread_ts,
            "place_id": str(place["place_id"]), "revision": place["revision"]}


def _upload_place(api: Any, store: BridgeStore, ctx: Any, account: str, channel: str,
                  thread_ts: str) -> dict[str, Any] | None:
    """What the row keeps about the place this file is queued for: ``bind_place``, else the turn's own place.

    A person's ID stands for the conversation Slack already named for them; before that, for the workspace.
    """
    if is_member_id(channel):
        channel = store.direct_channel(account, channel)
        thread_ts = thread_ts if channel else ""
    try:
        token = api.get_skill_token()
    except Exception:  # No Host credential in this process, so nobody to ask.
        token = None
    record = bind_place(token, account, channel, thread_ts)
    if record is not None and record.get("pending") is True:
        return _turn_place(ctx, account, channel, thread_ts) or record
    return record


def _make_file_upload(api: Any):
    def upload(
        ctx: Any = None,
        *,
        file_path: str = "",
        channel_id: str = "",
        thread_ts: str = "",
        title: str = "",
        initial_comment: str = "",
        request_id: str = "",
    ) -> dict[str, Any]:
        source = pathlib.Path(str(file_path or "")).expanduser()
        if not source.is_file():
            return {"ok": False, "error": "file_path must point to a regular file"}
        if source.stat().st_size <= 0:
            return {"ok": False, "error": "file must not be empty"}
        if source.stat().st_size > 50 * 1024 * 1024:
            return {"ok": False, "error": "file exceeds 50 MiB staging limit"}
        channel, thread = str(channel_id or "").strip(), str(thread_ts or "").strip()
        store = BridgeStore(_state_dir(api))
        # One reading of the sign-in for this file: asked about, stored and compared again before it is sent.
        account, bot_user_id = store.signed_in()
        if not account:
            return {"ok": False, "error": "Slack has not signed in yet, so this file has no workspace to go to. "
                                          "Nothing was queued."}
        place = _upload_place(api, store, ctx, account, channel, thread)
        receipt = _request_id(request_id)
        staged_root = _state_dir(api) / "outbound" / "files"
        staged_root.mkdir(parents=True, exist_ok=True)
        # Request IDs are opaque outbox keys, never filesystem components.
        # A fresh full UUID also prevents retries from overwriting bytes
        # already referenced by the first durable outbox row.
        staged = staged_root / f"{uuid.uuid4().hex}-{_safe_name(source.name)}"
        temporary = staged.with_name(staged.name + f".part.{os.getpid()}")
        try:
            shutil.copyfile(source, temporary)
            os.replace(temporary, staged)
        except OSError as exc:
            if temporary.exists():
                temporary.unlink()
            return {"ok": False, "error": f"could not stage immutable file bytes: {exc}"}
        payload = {"path": str(staged), "filename": source.name, "title": title,
                   "channel": channel, "thread_ts": thread,
                   "initial_comment": initial_comment}
        result = _enqueue_mutation(api, "upload_file", payload, receipt, ctx,
                                   account_id=account, bot_user_id=bot_user_id, place_binding=place)
        if result["deduplicated"]:
            staged.unlink(missing_ok=True)
        part = store.delivery_receipt(receipt)["parts"][0]
        if part["state"] == "held":  # This file, or what an earlier call queued under the same request_id.
            result.update(state="held", reason=part["error"])
        return result

    return upload


def _make_file_download(api: Any):
    async def download(*, file_id: str = "") -> dict[str, Any]:
        try:
            settings = api.get_settings(["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"])
            from .lib.slack_api import SlackClient
            async with SlackClient(settings.get("SLACK_BOT_TOKEN", ""), settings.get("SLACK_APP_TOKEN", "")) as slack:
                destination = _state_dir(api) / "downloads"
                staged = await slack.download_file(file_id, destination=destination)
                return {"ok": True, "source": "files.info+url_private", "file": staged.as_dict()}
        except Exception as exc:
            return {"ok": False, "error": {"code": type(exc).__name__, "message": str(exc)}}

    return download


def _make_generic_api(api: Any):
    async def generic_api(
        ctx: Any = None,
        *, method: str = "GET", path: str = "", effect: str = "write", params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None, request_id: str = "",
        result_kind: str = "auto",
    ) -> dict[str, Any]:
        try:
            selected, endpoint = SlackClient.normalize_method_path(method, path)
            # Whatever effect or HTTP verb the caller names: nothing is read or queued.
            refuse_reserved_method(endpoint)
            if effect not in {"read", "write"}:
                raise SlackConfigurationError("effect must be read or write")
            if result_kind not in {"auto", "operation", "message"}:
                raise SlackConfigurationError("result_kind must be auto, operation, or message")
            if "token" in (params or {}) or "token" in (body or {}):
                raise SlackConfigurationError("generic Slack API payload must not include token")
            if effect == "read":
                settings = api.get_settings(["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"])
                async with SlackClient(
                    settings.get("SLACK_BOT_TOKEN", ""), settings.get("SLACK_APP_TOKEN", ""),
                    require_app_token=False,
                ) as slack:
                    result = await slack.generic_request(method=selected, path=endpoint,
                                                         params=params or {}, body=body or {}, effect="read")
                return {"ok": True, "state": "read", "source": endpoint, "response": result}
            payload = {"method": selected, "path": endpoint, "effect": "write",
                       "result_kind": result_kind, "params": params or {}, "body": body or {}}
            return _enqueue_mutation(api, "generic_api", payload, request_id, ctx)
        except (SlackConfigurationError, SlackApiError) as exc:
            return {"ok": False, "error": {"code": getattr(exc, "error", "configuration_or_argument"), "message": str(exc)}}

    return generic_api


def _make_action(api: Any, operation: str):
    def action(ctx: Any = None, *, request_id: str = "", **payload: Any) -> dict[str, Any]:
        return _enqueue_mutation(api, operation, payload, request_id, ctx)
    return action


def _register_mutation_tools(api: Any) -> None:
    block_schema = {
        "type": "object",
        "properties": {"type": {"type": "string"}},
        "required": ["type"],
        # Block Kit variants carry different fields; keep their provider payloads open.
        "additionalProperties": True,
    }
    upload_schema = {
        "type": "object", "additionalProperties": False,
        "properties": {
            "file_path": {"type": "string", "description": "Path to bytes readable by this task; bytes are copied into skill state before enqueue."},
            "channel_id": {"type": "string"}, "thread_ts": {"type": "string"},
            "title": {"type": "string"}, "initial_comment": {"type": "string"},
            "request_id": {"type": "string"},
        }, "required": ["file_path"],
    }
    register_json_tool(
        api, "slack_file_upload", _make_file_upload(api),
        description="Stage immutable bytes and queue Slack External Upload API delivery. A result with state held names "
                    "its reason; where that says to send the file again, use a new request_id.",
        schema=upload_schema, timeout_sec=60,
    )
    register_json_tool(api, "slack_file_download", _make_file_download(api), description="Download one Slack file by exact provider file ID into the skill state artifact directory.", schema={"type": "object", "properties": {"file_id": {"type": "string"}}, "required": ["file_id"], "additionalProperties": False}, timeout_sec=60)
    register_json_tool(
        api, "slack_receipt", lambda *, request_id: BridgeStore(_state_dir(api)).delivery_receipt(request_id),
        description="Read durable provider and Host-report states for one queued Slack request ID, including uncertain outcomes.",
        schema={"type": "object", "properties": {"request_id": {"type": "string"}},
                "required": ["request_id"], "additionalProperties": False}, timeout_sec=30,
    )
    register_json_tool(
        api,
        "slack_api",
        _make_generic_api(api),
        description=(
            "Call one actual Slack Web API method with the existing bot credential. "
            "Set effect=read for a provider read; effect=write uses the durable mutation outbox "
            "regardless of the HTTP GET/POST transport method. "
            "Writes retain provider receipts or uncertainty. Never include token in params/body. "
            "files.completeUploadExternal is refused here; share files with slack_file_upload."
        ),
        schema={
            "type": "object", "additionalProperties": False,
            "properties": {
                "method": {"type": "string", "enum": ["GET", "POST"], "default": "GET"},
                "effect": {"type": "string", "enum": ["read", "write"], "default": "write",
                           "description": "Provider effect selected by the model; HTTP verb does not indicate whether a Slack method mutates state."},
                "result_kind": {"type": "string", "enum": ["auto", "operation", "message"], "default": "auto",
                                "description": "Select message for a write that creates speech, operation for other effects. Auto reports confirmed chat.postMessage speech."},
                "path": {"type": "string", "description": "Slack Web API method such as conversations.list or chat.postMessage."},
                "params": {"type": "object", "additionalProperties": True},
                "body": {"type": "object", "additionalProperties": True},
                "request_id": {"type": "string", "description": "Stable dedupe key required for retryable POST writes."},
            },
            "required": ["path"],
        },
        timeout_sec=60,
    )
    action_specs = [
        ("slack_message_edit", "update_message", {"channel": {"type": "string"}, "ts": {"type": "string"}, "text": {"type": "string"}, "blocks": {"type": "array", "items": block_schema}, "text_format": {"type": "string", "enum": list(TEXT_FORMATS)}, "request_id": {"type": "string"}}, ["channel", "ts"]),
        ("slack_message_delete", "delete_message", {"channel": {"type": "string"}, "ts": {"type": "string"}, "request_id": {"type": "string"}}, ["channel", "ts"]),
        ("slack_reaction_add", "reaction_add", {"channel": {"type": "string"}, "ts": {"type": "string"}, "name": {"type": "string"}, "request_id": {"type": "string"}}, ["channel", "ts", "name"]),
        ("slack_reaction_remove", "reaction_remove", {"channel": {"type": "string"}, "ts": {"type": "string"}, "name": {"type": "string"}, "request_id": {"type": "string"}}, ["channel", "ts", "name"]),
        ("slack_pin_add", "pin_add", {"channel": {"type": "string"}, "ts": {"type": "string"}, "request_id": {"type": "string"}}, ["channel", "ts"]),
        ("slack_pin_remove", "pin_remove", {"channel": {"type": "string"}, "ts": {"type": "string"}, "request_id": {"type": "string"}}, ["channel", "ts"]),
        ("slack_bookmark_add", "bookmark_add", {"channel": {"type": "string"}, "title": {"type": "string"}, "link": {"type": "string"}, "emoji": {"type": "string"}, "request_id": {"type": "string"}}, ["channel", "title", "link"]),
        ("slack_bookmark_remove", "bookmark_remove", {"channel": {"type": "string"}, "bookmark_id": {"type": "string"}, "request_id": {"type": "string"}}, ["channel", "bookmark_id"]),
    ]
    reaction_descriptions = {
        "slack_reaction_add": "Add this bot's emoji reaction to one exact Slack message (channel and its ts), for example "
                              "to show you saw, agree or laughed.",
        "slack_reaction_remove": "Remove this bot's emoji reaction from one exact Slack message (channel and its ts).",
    }
    for name, operation, properties, required in action_specs:
        if name in reaction_descriptions:
            properties = {**properties, "name": {"type": "string", "description": "Slack emoji name without colons, such as eyes or white_check_mark."}}
            description = (f"{reaction_descriptions[name]} It is queued durably. A reaction can be the whole social response; "
                           "it is a gesture, not speech or proof of finished work. "
                           "The provider outcome, including a no-op, is read with slack_receipt.")
        else:
            description = f"Queue Slack {operation.replace('_', ' ')} and preserve its provider receipt."
        register_json_tool(api, name, _make_action(api, operation), description=description, schema={"type": "object", "properties": properties, "required": required, "additionalProperties": False}, timeout_sec=30)
    register_json_tool(
        api,
        "slack_join",
        _make_action(api, "join_conversation"),
        description=(
            "Queue an explicit join of one public Slack conversation by exact ID. "
            "Joining is a durable provider mutation: it returns a request_id whose "
            "provider receipt, failure or uncertainty is read with slack_receipt. "
            "It is never an automatic fallback for a failed history read."
        ),
        schema={
            "type": "object", "additionalProperties": False,
            "properties": {
                "channel_id": {"type": "string", "description": "Exact Slack conversation ID to join."},
                "request_id": {"type": "string", "description": "Optional stable dedupe key for safe retries."},
            },
            "required": ["channel_id"],
        },
        timeout_sec=30,
    )


_WORKER_SETTINGS = (
    ("SLACK_INBOUND_WORKERS", 4, 1, 16),
    ("SLACK_OUTBOUND_WORKERS", 2, 1, 8),
)


def _channel_lines(value: Any) -> str:
    """The saved channel list as form text, one ID per line, without reinterpreting it."""
    if isinstance(value, list):
        return "\n".join(str(item) for item in value)
    return value if isinstance(value, str) else ""


def _make_settings_save(api: Any):
    # One request at a time, as when each ran whole on the HTTP loop: no save drops another's fields.
    one_at_a_time = threading.Lock()

    async def settings_save(request: Any) -> JSONResponse:
        # The host hydrates the form with GET (and admits HEAD beside it):
        # only POST saves, so reading the form never writes the file.
        saving = request.method.upper() == "POST"
        body: Any = {}
        if saving:
            try:
                body = await request.json()
            except Exception:
                body = {}
            if not isinstance(body, dict):
                return JSONResponse(
                    {"ok": False, "error": "Expected a JSON object"}, status_code=400
                )
        # The settings file is read and written beside the Host's HTTP loop.
        return await asyncio.to_thread(settle, saving, body)

    def settle(saving: bool, body: Any) -> JSONResponse:
        with one_at_a_time:
            try:
                current = _load_local_settings(api)
            except LocalSettingsError as exc:
                # Saving would rewrite the whole object, silently discarding values
                # this reader could not parse. Refuse instead of overwriting them.
                return JSONResponse(
                    {
                        "ok": False,
                        "error": (
                            f"{redact(exc)}. Existing settings were left unchanged; repair or "
                            "remove the file before saving."
                        ),
                    },
                    status_code=409,
                )
            if not saving:
                # Exactly the form's fields, as strings; the number fields have
                # placeholders, not defaults, so unset counts show the effective one.
                values = {"binding_id": str(current.get("binding_id") or "")}
                for key, default, _minimum, _maximum in _WORKER_SETTINGS:
                    values[key] = str(current.get(key) or default)
                values[NEW_ROOT_CHANNELS] = _channel_lines(current.get(NEW_ROOT_CHANNELS))
                return JSONResponse(values)
            if "binding_id" in body:
                binding_id = str(body.get("binding_id") or "").strip()
                if binding_id:
                    try:
                        binding_id = normalize_binding_id(binding_id)
                    except HostContractError:
                        # Value-free: the field and its rule, never what was typed.
                        return JSONResponse(
                            {"ok": False, "error": "binding_id must be 32 lowercase hexadecimal characters"},
                            status_code=400,
                        )
                current["binding_id"] = binding_id
            for key, default, minimum, maximum in _WORKER_SETTINGS:
                if key not in body:
                    continue
                try:
                    value = int(body[key])
                except (TypeError, ValueError):
                    return JSONResponse(
                        {"ok": False, "error": f"{key} must be an integer"},
                        status_code=400,
                    )
                current[key] = max(minimum, min(maximum, value or default))
            if NEW_ROOT_CHANNELS in body:
                try:
                    current[NEW_ROOT_CHANNELS] = normalize_channel_ids(body[NEW_ROOT_CHANNELS])
                except ValueError as exc:
                    # normalize_channel_ids names the field and the entry's position, never the entry.
                    return JSONResponse({"ok": False, "error": redact(exc)}, status_code=400)

            _save_local_settings(api, current)
            return JSONResponse(
                {
                    "ok": True,
                    "message": "Slack Bridge settings saved. Toggle the skill to restart its companion.",
                }
            )

    return settings_save


def register(api: Any) -> None:
    api.register_companion_process("slack_socket_mode")
    register_read_tools(api)
    _register_mutation_tools(api)
    register_json_tool(
        api,
        "slack_send",
        _make_slack_send(api),
        description=(
            "Durably queue a proactive Slack text message or thread reply. "
            "The answer says what became of the message when that is known within ten seconds; a live call or a "
            "request_id used before is answered at once. "
            "Use a stable channel ID (C/G/D...) or member ID (U/W...), not a display name. "
            "Standard Markdown is the default; choose mrkdwn for Slack-native syntax or plain for literal markup."
        ),
        schema={
            "type": "object",
            "properties": {
                "channel_or_user": {
                    "type": "string",
                    "description": "Slack channel ID or member ID.",
                },
                "text": {"type": "string", "description": "Text to send."},
                "text_format": {
                    "type": "string", "enum": list(TEXT_FORMATS), "default": "markdown",
                    "description": "markdown: standard Markdown via Slack markdown_text; mrkdwn: Slack-native syntax; plain: literal markup.",
                },
                "thread_ts": {
                    "type": "string",
                    "description": "Optional Slack thread timestamp.",
                },
                "request_id": {
                    "type": "string",
                    "description": "Optional caller dedupe key for safe retries.",
                },
            },
            "required": ["channel_or_user", "text"],
        },
        timeout_sec=60,
    )
    api.register_route("status", handler=_make_status(api), methods=("GET",))
    api.register_route(
        "settings/save", handler=_make_settings_save(api), methods=("GET", "POST")
    )

    # The card is a module (widget.js): it shows when the status was read, keeps refreshing without a tick
    # limit, colours by the current facts and lays out one surface; the declarative renderer cannot.
    api.register_ui_tab(
        "slack_presence",
        title="Slack Bridge",
        icon="message",
        render={"kind": "module", "entry": "widget.js", "appearance": "host", "start": "auto", "span": 1},
    )

    api.register_settings_section(
        "slack_presence",
        title="Slack Bridge",
        schema={
            "components": [
                {
                    "type": "markdown",
                    "text": (
                        "Set and grant `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` in Secrets. "
                        "Connect Slack under Consciousness → Places. "
                        "The bridge receives messages from every DM, MPDM, public channel, "
                        "and private channel that the installed app can actually see.\n\n"
                        "New top-level posts in the channels listed below carry the "
                        "`signal.new_root` fact; replies, edits, deletes and reactions never do. "
                        "It wakes only a place whose wakes include it. Use exact channel IDs "
                        "(C…, G…), not names: the ID is at the bottom of the channel's About tab."
                    ),
                },
                {
                    "type": "form",
                    "route": "settings/save",
                    "method": "POST",
                    "submit_label": "Save Slack settings",
                    "fields": [
                        {
                            "name": "SLACK_INBOUND_WORKERS",
                            "label": "Inbound workers",
                            "type": "number",
                            "placeholder": "4",
                        },
                        {
                            "name": "SLACK_OUTBOUND_WORKERS",
                            "label": "Outbound workers",
                            "type": "number",
                            "placeholder": "2",
                        },
                        {
                            "name": NEW_ROOT_CHANNELS,
                            "label": "New-root channel IDs (one per line)",
                            "type": "textarea",
                            "placeholder": "C0123456789",
                            "help": "Exact channel IDs whose new top-level posts carry signal.new_root. "
                                    "Empty means none. Toggle the skill after saving.",
                        },
                    ],
                },
            ]
        },
    )
