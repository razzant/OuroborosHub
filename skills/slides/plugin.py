"""Agent tools and owner widget routes over the same Slides store."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from urllib.parse import quote
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response

from . import document as dm
from . import files as fl
from . import store as st

DocError = dm.DocError
log = logging.getLogger(__name__)
UPLOAD_LIMITS = {"image": dm.MAX_IMAGE_BYTES, "pptx": fl.MAX_PPTX_BYTES, "bundle": fl.MAX_BUNDLE_BYTES}
EXPORT_TYPES = {"bundle": (".slides.json", "application/json"),
                "pptx": (".pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation")}
CREATE_KEYS = ("title", "slides", "size", "request_id")
PATCH_KEYS = ("document_id", "expected_revision", "ops", "request_id")

_STORE: Optional[st.Store] = None


def _store() -> st.Store:
    if _STORE is None:
        raise DocError("not_ready", "slides is not registered yet")
    return _STORE


# --------------------------------------------------------------------------- helpers

def _request_id(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or not value.strip() or re.search(r"[\ud800-\udfff]", value):
        raise DocError("invalid_input", "request_id must be 1 to 128 characters", path="request_id")
    return value


def _id(value: Any, name: str) -> str:
    prefix = {"document_id": "d", "slide_id": "s", "media_id": "m", "import_id": "i"}[name]
    if not isinstance(value, str) or not re.fullmatch(prefix + r"_[0-9a-f]{12}", value):
        raise DocError("invalid_input", f"{name} must be a {prefix}_ id followed by 12 lowercase hex digits", path=name)
    return value


def _arguments(args: dict, allowed: Iterable[str]) -> None:
    unknown = sorted(set(args) - set(allowed))
    if unknown:
        raise DocError("invalid_input", f"unsupported arguments {unknown}", path=unknown[0])


def _run(args: Dict[str, Any], allowed: Iterable[str], call: Callable[[Dict[str, Any]], Dict[str, Any]]) -> str:
    try:
        _arguments(args, allowed)
        return fl.dumps({"ok": True, **call(args)})
    except DocError as exc:
        return fl.dumps({"ok": False, "error": exc.as_dict()})
    except Exception:
        log.exception("Slides tool failed")
        return fl.dumps({"ok": False, "error": {"code": "internal_error", "message": "Slides could not return the result."}})


# --------------------------------------------------------------------------- agent tools

def tool_list(ctx: Any = None, **args: Any) -> str:
    return _run(args, ("cursor",), lambda a: fl.list_page(_store().list_documents()["documents"], a.get("cursor")))


def tool_create(ctx: Any = None, **args: Any) -> str:
    return _run(args, CREATE_KEYS, lambda a: _create(a, "agent"))


def _create(args: dict, actor: str) -> dict:
    return _store().create(args.get("title"), args.get("size"), args.get("slides"),
                           _request_id(args["request_id"]) if args.get("request_id") is not None else None, actor=actor)


def tool_read(ctx: Any = None, **args: Any) -> str:
    def call(a: Dict[str, Any]) -> Dict[str, Any]:
        snapshot = _store().document_snapshot(_id(a.get("document_id"), "document_id"))
        return fl.read_page(snapshot["document"], a.get("cursor"), {key: snapshot[key] for key in ("can_undo", "can_redo")})
    return _run(args, ("document_id", "cursor"), call)


def tool_patch(ctx: Any = None, **args: Any) -> str:
    return _run(args, PATCH_KEYS, lambda a: _patch(a, "agent"))


def _patch(args: dict, actor: str) -> dict:
    return _store().patch(_id(args.get("document_id"), "document_id"), args.get("expected_revision"), args.get("ops"),
                          _request_id(args.get("request_id")), actor)


def tool_image(ctx: Any = None, **args: Any) -> str:
    def call(a: Dict[str, Any]) -> Dict[str, Any]:
        store = _store()
        document_id = _id(a.get("document_id"), "document_id")
        request_id = _request_id(a.get("request_id"))
        source = {key: a[key] for key in ("path", "x", "y", "w", "h") if key in a}
        return store.add_image(document_id, a.get("expected_revision"), a.get("slide_id"), request_id, source,
                               lambda path: fl.read_input(ctx, store.state_dir, path, dm.MAX_IMAGE_BYTES))
    return _run(args, ("document_id", "path", "slide_id", "expected_revision", "x", "y", "w", "h", "request_id"), call)


def tool_import(ctx: Any = None, **args: Any) -> str:
    def call(a: Dict[str, Any]) -> Dict[str, Any]:
        action = a.get("action")
        if action == "preview":
            store = _store()
            if "import_id" in a:
                _arguments(a, ("action", "import_id", "cursor"))
                import_id = _id(a["import_id"], "import_id")
                return fl.preview_page(import_id, store.load_import(import_id, include_images=False), a.get("cursor"))
            _arguments(a, ("action", "path"))
            payload, import_id = _preview(fl.read_input(ctx, store.state_dir, a.get("path"), fl.MAX_PPTX_BYTES), store)
            return fl.preview_page(import_id, payload, None)
        if action == "apply":
            _arguments(a, ("action", "import_id", "title"))
            return _apply_import(a)
        raise DocError("invalid_input", "action must be preview or apply", path="action")
    return _run(args, ("action", "path", "import_id", "title", "cursor"), call)


def _preview(data: bytes, store: st.Store) -> tuple[dict, str]:
    payload = fl.import_pptx(data)
    # A preview must describe a copy the document model can actually accept.
    # The store owns retaining the converter payload, including its image bytes.
    document, media = fl.deck_from_import(payload, None)
    if (len(fl.dumps(document).encode("utf-8")) > dm.MAX_DOC_JSON or len(media) > dm.MAX_MEDIA
            or sum(map(len, media.values())) > st.MAX_MEDIA_TOTAL):
        raise DocError("too_large", "the converted deck exceeds Slides' storage limits")
    for image in media.values():
        st.check_image(image)
    return payload, store.save_import(payload)


def _apply_import(args: dict) -> dict:
    return _store().apply_import(_id(args.get("import_id"), "import_id"),
                                 lambda payload: fl.deck_from_import(payload, args.get("title")))


def tool_export(ctx: Any = None, **args: Any) -> str:
    def call(a: Dict[str, Any]) -> Dict[str, Any]:
        store = _store()
        format_ = a.get("format")
        suffix, _ = _export_type(format_)
        title, data = _export_data(store, _id(a.get("document_id"), "document_id"), format_)
        target = fl.write_output(store.state_dir, fl.output_name(title, suffix, a.get("filename")), data)
        return {"path": str(target), "format": format_, "size": len(data)}
    return _run(args, ("document_id", "format", "filename"), call)


def _export_type(format_: Any) -> tuple[str, str]:
    if not isinstance(format_, str) or format_ not in EXPORT_TYPES:
        raise DocError("invalid_input", "format must be pptx or bundle", path="format")
    return EXPORT_TYPES[format_]


def _export_data(store: st.Store, document_id: str, format_: str) -> tuple[str, bytes]:
    if format_ == "bundle":
        bundle = store.portable(document_id)
        return bundle["document"]["title"], fl.dumps(bundle).encode("utf-8")
    document, media = store.deck_snapshot(document_id)
    def media_bytes(media_id: str) -> Optional[bytes]:
        return media[media_id][1] if media_id in media else None
    return document["title"], fl.pptx_bytes(document, media_bytes)


TOOLS: Tuple[Tuple[str, Callable[..., Any], str, Dict[str, Any]], ...] = (
    ("slides_list", tool_list, "List Slides decks by title and ID. Follow next_cursor until complete.", {
        "type": "object", "properties": {"cursor": {"type": "string"}}, "additionalProperties": False}),
    ("slides_create", tool_create, "Create a Slides deck (empty or with initial slides); returns assigned IDs. See Slides SKILL.md and FORMAT.md for element shapes.", {
        "type": "object", "additionalProperties": False, "required": ["title"],
        "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 200},
                       "request_id": {"type": "string"}, "size": {"type": "object"},
                       "slides": {"type": "array", "items": {"type": "object"}}}}),
    ("slides_read", tool_read, "Read a deck's slides, formatted text and comments. Follow next_cursor until complete; on stale_cursor start over. Keep the revision for edits.",
     {"type": "object", "additionalProperties": False, "required": ["document_id"],
      "properties": {"document_id": {"type": "string"}, "cursor": {"type": "string"}}}),
    ("slides_patch", tool_patch, "Apply one atomic patch using the read revision and a fresh request_id. See Slides FORMAT.md for ops. Owner-locked fields refuse the patch.",
     {"type": "object", "additionalProperties": False, "required": ["document_id", "expected_revision", "ops", "request_id"],
      "properties": {"document_id": {"type": "string"}, "expected_revision": {"type": "integer", "minimum": 1},
                     "ops": {"type": "array", "minItems": 1, "maxItems": 200, "items": {"type": "object"}},
                     "request_id": {"type": "string"}}}),
    ("slides_image", tool_image, "Copy a task-local PNG or JPEG and place it on a slide in one change. Omit w/h for native size, or set one to keep its aspect ratio.",
     {"type": "object", "additionalProperties": False, "required": ["document_id", "path", "slide_id", "expected_revision", "request_id"],
      "properties": {"document_id": {"type": "string"}, "path": {"type": "string"}, "slide_id": {"type": "string"},
                     "expected_revision": {"type": "integer", "minimum": 1}, "request_id": {"type": "string"},
                     "x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number"}, "h": {"type": "number"}}}),
    ("slides_import", tool_import, "Preview PPTX with path. Follow next_cursor using action=preview and import_id, show losses, then apply with import_id to make a new deck.",
     {"type": "object", "additionalProperties": False, "required": ["action"],
      "properties": {"action": {"type": "string", "enum": ["preview", "apply"]}, "path": {"type": "string"},
                     "import_id": {"type": "string"}, "cursor": {"type": "string"}, "title": {"type": "string", "maxLength": 200}}}),
    ("slides_export", tool_export, "Save a new file (never overwrite). PPTX excludes internal comments; a portable Slides bundle includes comments and used images.",
     {"type": "object", "additionalProperties": False, "required": ["document_id", "format"],
      "properties": {"document_id": {"type": "string"}, "format": {"type": "string", "enum": ["pptx", "bundle"]},
                     "filename": {"type": "string"}}}),
)

# --------------------------------------------------------------------------- widget routes

def _route_error(error: dict, status: int) -> Response:
    # An error about malformed input can itself quote malformed Unicode.
    return Response(json.dumps({"ok": False, **error}, ensure_ascii=True), status_code=status, media_type="application/json")


def _refusal(exc: DocError) -> Response:
    error = exc.as_dict()
    return _route_error(error, 404 if error["code"] == "not_found" else 400)


def _reply(call: Callable[[], Any]) -> Response:
    try:
        result = call()
        return result if isinstance(result, Response) else JSONResponse({"ok": True, **result})
    except DocError as exc:
        return _refusal(exc)
    except Exception:
        log.exception("Slides route failed")
        return _route_error({"code": "internal_error", "message": "Slides could not return the result."}, 500)


async def _route(call: Callable[[], Any]) -> Response:
    return await asyncio.to_thread(_reply, call)


async def _post(request: Any, allowed: Iterable[str], call: Callable[[dict], dict]) -> Response:
    try:
        body = await request.json()
    except (ValueError, ClientDisconnect):
        body = None
    if not isinstance(body, dict):
        return _route_error({"code": "invalid_input", "message": "the request body must be a JSON object"}, 400)

    def validated() -> dict:
        _arguments(body, allowed)
        return call(body)

    return await _route(validated)


def _query_id(request: Any, field: str = "document_id") -> str:
    return _id(request.query_params.get(field), field)


async def route_session(request: Any) -> Any:
    return await _route(lambda: _store().list_documents())


async def route_revision(request: Any) -> Any:
    return await _route(lambda: _store().revision(_query_id(request)))


async def route_document(request: Any) -> Any:
    return await _route(lambda: _store().document_snapshot(_query_id(request)))


async def route_create(request: Any) -> Any:
    return await _post(request, CREATE_KEYS, lambda a: _create(a, "owner"))


async def route_patch(request: Any) -> Any:
    return await _post(request, PATCH_KEYS, lambda a: _patch(a, "owner"))


async def route_history(request: Any) -> Any:
    return await _post(request, ("document_id", "expected_revision", "action", "request_id"),
                       lambda a: _store().history(_id(a.get("document_id"), "document_id"), a.get("expected_revision"),
                                                  a.get("action"), _request_id(a.get("request_id"))))


async def route_delete(request: Any) -> Any:
    return await _post(request, ("document_id", "expected_revision", "request_id"),
                       lambda a: _store().delete(_id(a.get("document_id"), "document_id"), a.get("expected_revision"),
                                                 _request_id(a.get("request_id"))))


def _sniff(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff":
        return "image"
    if data[:4] == b"PK\x03\x04":
        return "pptx"
    if data.lstrip(b" \r\n\t")[:1] == b"{":
        return "bundle"
    raise DocError("unsupported_format", "the file is not a PNG or JPEG image, a PowerPoint file or a portable Slides file")


async def route_upload(request: Any) -> Any:
    """One file in the raw body. ``purpose`` says what it must be; an image also names its deck by ``document_id``."""
    purpose, document_id = request.query_params.get("purpose"), request.query_params.get("document_id")
    buffer = bytearray()
    try:
        if purpose not in UPLOAD_LIMITS:
            raise DocError("invalid_input", "purpose must be image, pptx or bundle", path="purpose")
        if purpose == "image":
            document_id = _id(document_id, "document_id")
        elif document_id:
            raise DocError("invalid_input", "an import creates a new deck and takes no document_id", path="document_id")
        async for chunk in request.stream():
            if len(buffer) + len(chunk) > UPLOAD_LIMITS[purpose]:
                raise DocError("too_large", f"the file is over the limit for a {purpose} upload")
            buffer.extend(chunk)
    except DocError as exc:
        return _refusal(exc)
    except ClientDisconnect:
        return _route_error({"code": "incomplete_upload", "message": "the upload ended before the whole file arrived"}, 400)

    def call() -> Dict[str, Any]:
        data = bytes(buffer)
        kind = _sniff(data)
        if kind != purpose:
            raise DocError("invalid_input", f"the file is a {kind} file, not a {purpose} file as purpose says")
        store = _store()
        if purpose == "image":
            return {"media": store.add_media(document_id, data)}
        if purpose == "pptx":
            payload, import_id = _preview(data, store)
            return {"import_id": import_id, "warnings": payload["warnings"], "slides": fl.preview_outline(payload)}
        return store.install(*fl.parse_bundle(data))
    return await _route(call)


async def route_import(request: Any) -> Any:
    return await _post(request, ("import_id", "title"), _apply_import)


async def route_export(request: Any) -> Any:
    def call() -> Response:
        document_id, format_ = _query_id(request), request.query_params.get("format")
        suffix, mime = _export_type(format_)
        title, data = _export_data(_store(), document_id, format_)
        name = fl.output_name(title, suffix)
        fallback = name if name.isascii() else "slides" + suffix
        return Response(data, media_type=mime, headers={"Cache-Control": "no-store",
                        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}"})
    return await _route(call)


async def route_media(request: Any) -> Any:
    def call() -> Response:
        mime, data = _store().media_bytes(_query_id(request), _query_id(request, "media_id"))
        return Response(data, media_type=mime, headers={"Cache-Control": "no-store"})
    return await _route(call)


ROUTES = (
    ("session", route_session, ("GET",)),
    ("revision", route_revision, ("GET",)),
    ("document", route_document, ("GET",)),
    ("create", route_create, ("POST",)),
    ("patch", route_patch, ("POST",)),
    ("history", route_history, ("POST",)),
    ("delete", route_delete, ("POST",)),
    ("upload", route_upload, ("POST",)),
    ("import", route_import, ("POST",)),
    ("export", route_export, ("GET",)),
    ("media", route_media, ("GET",)),
)

# Mirrored verbatim in SKILL.md ``ui_tab.render``; a test keeps the two equal.
WIDGET_RENDER: Dict[str, Any] = {
    "kind": "module", "entry_type": "module", "entry": "widget.js",
    "assets": ["slides.css", "canvas.js", "text.js", "view.js", "client.js"],
    "start": "auto", "appearance": "host", "span": 2, "height": 720,
}


def _unload() -> None:
    global _STORE
    _STORE = None


def register(api: Any) -> None:
    """PluginAPI entry point: one SQLite store, seven agent tools, eleven widget routes, one module widget."""
    global _STORE
    _STORE = st.Store(Path(api.get_state_dir()).resolve())
    for name, handler, description, schema in TOOLS:
        api.register_tool(name, handler, description=description, schema=schema, timeout_sec=30)
    for path, handler, methods in ROUTES:
        api.register_route(path, handler, methods=methods)
    api.register_ui_tab("slides", "Slides", icon="▤", render=WIDGET_RENDER)
    api.log("info", "slides registered: 7 tools, 11 routes, Slides module widget")
    api.on_unload(_unload)
