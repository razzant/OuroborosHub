"""GigaSearch extension for Ouroboros."""

from __future__ import annotations

import http.client
import json
import re
import socket
import ssl
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlsplit


_VERSION = "0.2.0"  # the manifest's version, sent as the client's own
_SETTINGS = ("GIGASEARCH_API_URL", "GIGASEARCH_API_KEY")
_DEFAULT_LIMIT = 5
_MAX_LIMIT = 20
_TIMEOUT_SEC = 30
_LIST_FIELDS = ("results", "items", "documents", "data")
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_SOURCE_RESPONSE_CHARS = 13_500
_SERVICE_ERROR = "GigaSearch reported a service error"
# What web_search reads from a record, each under the service's possible names.
_ROW_FIELDS = {
    "title": ("title", "name", "source_title"),
    "url": ("url", "link", "href", "source_url"),
    "snippet": ("snippet", "text", "content", "description", "passage"),
}
# A summary fits on its own even at six JSON characters per code point (control escapes).
_SOURCE_TEXT_CHARS = {"title": 500, "snippet": 1200, "summary": 2000}
# urllib reports these only before the request leaves: no address, no connection, an untrusted certificate.
_NOT_SENT = (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)
# What web_search adds to the tool's own words, by reason code.
_ADVICE = {
    "redirect_refused": ". The configured address points elsewhere; the query and the key were not sent there",
    "provider_outcome_unknown": ". The query may have reached GigaSearch; it was not sent again",
}


class _Failed(Exception):
    """A search with nothing to use: the tool shows the words, web_search adds the status and the reason code."""

    def __init__(self, message: str, reason_code: str = "provider_response_failed", status: str = "error", *,
                 source_message: str | None = None) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.status = status
        self.source_message = message if source_message is None else source_message


def _error(message: str) -> dict[str, Any]:
    return {"ok": False, "status": "error", "error": message}


def _is_link(url: str) -> bool:
    """Whether this is a complete http(s) address."""
    if not url.isprintable() or any(ch.isspace() for ch in url):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme in {"http", "https"} and bool(parts.hostname) and parts.username is None
                and (parts.port is None or parts.port > 0))
    except ValueError:
        return False


def _pick(mapping: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = mapping.get(name)
        if value not in (None, ""):
            return value
    return ""


def _result_list(payload: Any) -> list[Any] | None:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None
    empty = None
    for key in _LIST_FIELDS:
        value = payload.get(key)
        if isinstance(value, list):
            nested = value
        elif isinstance(value, dict):
            nested = _result_list(value)
        else:
            continue
        if nested:
            return nested
        if nested is not None:
            empty = []
    return empty


def _normalise_result(item: Any) -> dict[str, str] | None:
    if not isinstance(item, dict):
        return None
    url = str(_pick(item, "url", "link", "href", "source_url")).strip()
    if not url:
        return None
    result = {
        "title": str(_pick(item, "title", "name", "source_title")).strip(),
        "url": url,
        "snippet": str(
            _pick(item, "snippet", "text", "content", "description", "passage")
        ).strip(),
    }
    published = _pick(item, "published_at", "published", "published_date", "date")
    updated = _pick(item, "updated_at", "updated", "modified_at")
    if published:
        result["published_at"] = str(published)
    if updated:
        result["updated_at"] = str(updated)
    return result


def _normalise_response(query: str, payload: Any) -> dict[str, Any]:
    """The gigasearch_search answer. web_search reads the same shapes more strictly in ``_read_source``."""
    if not isinstance(payload, (dict, list)):
        return _error("GigaSearch returned an unsupported JSON payload")

    if isinstance(payload, dict):
        service_error = _pick(payload, "error", "errors")
        failed = str(payload.get("status") or "").lower() in {"error", "failed"}
        if service_error or failed:
            message = service_error or _pick(payload, "message", "detail")
            return _error(f"GigaSearch service error: {message or 'unspecified error'}")

    raw_results = _result_list(payload)
    results = [result for item in raw_results or [] if (result := _normalise_result(item))]
    if raw_results is not None and len(results) != len(raw_results):
        return _error("GigaSearch returned an invalid result record; expected an object with a URL")
    answer = ""
    if isinstance(payload, dict):
        answer = str(_pick(payload, "answer", "summary")).strip()

    # Explicit references belong to the summary, independently of search hits.
    sources = None
    source_payload = payload
    while isinstance(source_payload, dict):
        for key in ("sources", "citations"):
            references = source_payload.get(key)
            if references is None:
                continue
            if isinstance(references, dict):
                references = _result_list(references)
            if not isinstance(references, list):
                return _error(f"GigaSearch returned invalid {key}; expected a list")
            if sources is None:
                sources = []
            for reference in references:
                item = _normalise_result(reference)
                if item is None:
                    return _error(f"GigaSearch returned an invalid {key} record; expected an object with a URL")
                sources.append(item)
        source_payload = source_payload.get("data")

    if raw_results is None:
        if sources is not None:
            results = sources
        elif not answer:
            return _error("GigaSearch returned an unsupported response structure")
    if not results and not answer and not sources:
        return {"ok": True, "status": "empty", "query": query, "results": [], "count": 0}

    response: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "query": query,
        "results": results,
        "count": len(results),
    }
    if sources is not None:
        response["sources"] = [{"title": item["title"], "url": item["url"]} for item in sources]
    if answer:
        response.update(
            {
                "summary": answer,
                "summary_kind": "model_generated",
            }
        )
        if sources is None:
            response["sources"] = [{"title": item["title"], "url": item["url"]} for item in results]
    return response


def _reports_failure(part: dict[str, Any]) -> bool:
    status = part.get("status")
    return (isinstance(status, str) and status.strip().lower() in {"error", "failed"}
            or any(isinstance(value, (str, bool, list, dict)) and value
                   for value in (part.get("error"), part.get("errors"))))


def _gather(payload: Any, bad: list[str]) -> tuple[list[Any] | None, list[dict[str, Any]]]:
    """Collect rows in alias order and objects outermost first; identical list mirrors count once.

    None means no list was present. Disagreeing populated lists still mark an incomplete reply.
    """
    rows, parts = None, []
    filled: set[str] = set()
    waiting = [("data", payload)]
    while waiting:
        name, value = waiting.pop()
        if isinstance(value, dict):
            parts.append(value)
            inner = [(key, value[key]) for key in _LIST_FIELDS if value.get(key) is not None]
            if not inner and name != "data":  # "data" may hold only a summary or service details
                bad.append(name)
            waiting.extend(reversed(inner))
        elif isinstance(value, list):
            if rows is None:
                rows = []
            if value:
                signature = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                if signature not in filled:
                    if filled:
                        bad.append(name)
                    filled.add(signature)
                    rows.extend(value)
        else:
            bad.append(name)
    return rows, parts


def _text(item: dict[str, Any], names: tuple[str, ...], bad: list[str]) -> str:
    """The first of these fields with words in it. A value that is not text goes to ``bad``, never into the answer."""
    text = ""
    for name in names:
        value = item.get(name)
        if isinstance(value, str):
            text = text or value.strip()
        elif value is not None:
            bad.append(name)
    return text


def _source_rows(name: str, items: list[Any], bad: list[str]) -> list[dict[str, str]]:
    rows = []
    for item in items:
        row = {key: _text(item, names, bad) for key, names in _ROW_FIELDS.items()} if isinstance(item, dict) else {}
        if row.get("url"):
            rows.append(row)
        else:
            bad.append(name)
    return rows


def _read_source(payload: Any) -> tuple[list[dict[str, str]], list[dict[str, str]] | None, str, list[str], bool]:
    """A reply as web_search uses it: hits, explicit references (None when the service gave none), the model's summary,
    the fields that could not be read, and whether an inner object reports a failure."""
    bad: list[str] = []
    found, parts = _gather(payload, bad)
    if isinstance(payload, dict) and _reports_failure(payload):
        raise _Failed(_SERVICE_ERROR)
    results = _source_rows("results", found or [], bad)
    sources, summary, failed = None, "", False
    for part in parts:
        status = part.get("status")
        if status is not None and not isinstance(status, str):
            bad.append("status")
        for name in ("error", "errors"):
            value = part.get(name)
            if value is not None and not isinstance(value, (str, bool, list, dict)):
                bad.append(name)
        for name in ("sources", "citations"):
            if part.get(name) is None:
                continue
            references, inner = _gather(part[name], bad)
            if references is None or any(map(_reports_failure, inner)):
                bad.append(name)
            if references is not None:
                sources = (sources or []) + _source_rows(name, references, bad)
        if _reports_failure(part):
            failed = True  # its words describe the failure; they are no summary
        else:
            candidate = _text(part, ("answer", "summary"), bad)
            summary = summary or candidate
    if found is None:
        if sources is None and not summary and not bad and not failed:
            raise _Failed("GigaSearch returned an unsupported response structure", status="unparsed")
        results = sources or []
    return results, sources, summary, bad, failed


def _source_answer(
    results: list[dict[str, str]], sources: list[dict[str, str]] | None, summary: str, bad: list[str], failed: bool,
) -> dict[str, Any]:
    """The web_search answer: what can be used, marked ``partial`` when anything was left out."""
    partial = bool(bad) or failed
    answer: dict[str, Any] = {"status": "partial", "results": []}
    if sources is not None:
        answer["sources"] = []
    if summary:
        answer["summary"] = summary[:_SOURCE_TEXT_CHARS["summary"]]
        answer["summary_kind"] = "model_generated"
        partial |= len(answer["summary"]) < len(summary)
    # Count the actual wire characters, including JSON escapes. Never clip a URL into a different link.
    remaining = _SOURCE_RESPONSE_CHARS - len(json.dumps(answer, ensure_ascii=False))
    for field, items, text_fields in (("results", results, ("title", "snippet")),
                                      ("sources", sources or (), ("title",))):
        for item in items:
            if len(answer[field]) == _MAX_LIMIT:
                partial = True
                break
            if not _is_link(item["url"]):
                partial = True
                continue
            row = {key: item[key][:_SOURCE_TEXT_CHARS[key]] for key in text_fields}
            row["url"] = item["url"]
            cost = len(json.dumps(row, ensure_ascii=False)) + (2 if answer[field] else 0)
            if cost <= remaining:
                answer[field].append(row)
                remaining -= cost
                partial |= any(len(row[key]) < len(item[key]) for key in text_fields)
            else:
                partial = True
    if not answer["results"] and not answer.get("sources") and not summary:
        if failed:
            raise _Failed(_SERVICE_ERROR)
        if partial:
            raise _Failed(f"GigaSearch returned an unreadable {bad[0]} field" if bad else
                          "GigaSearch returned no complete HTTP(S) link that fit", status="unparsed")
        return {"status": "empty", "results": []}
    answer["status"] = "partial" if partial else "ok"
    return answer


def _checked_query(query: Any) -> str:
    if not isinstance(query, str) or not query.strip():
        raise _Failed("query is empty", "query_limit")
    if len(query) > 2000:
        raise _Failed("query is too long (max 2000 characters)", "query_limit")
    return query


def _request(query: str, limit: int, api_url: str, api_key: str) -> urllib.request.Request:
    api_url = str(api_url or "").strip()
    api_key = str(api_key or "").strip()
    # urllib would refuse these only while opening, where a failure can follow a sent request, and would quote them.
    carried = _is_link(api_url) and api_url.isascii() and api_url.isprintable() and " " not in api_url
    if not carried or "@" in urlsplit(api_url).netloc:
        raise _Failed("GIGASEARCH_API_URL must be a valid HTTP(S) URL", "not_configured")
    if not api_key:
        raise _Failed("GIGASEARCH_API_KEY is not configured", "not_configured")
    if not (api_key.isascii() and api_key.isprintable()):
        raise _Failed("GIGASEARCH_API_KEY contains characters an HTTP header cannot carry", "auth_rejected")
    return urllib.request.Request(
        api_url,
        data=json.dumps({"query": query, "limit": limit}).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": f"Ouroboros-GigaSearch/{_VERSION}",
        },
        method="POST",
    )


def _http_reason(status: int) -> str:
    if status in {401, 403}:
        return "auth_rejected"
    if status == 429:
        return "rate_limited"
    return "redirect_refused" if 300 <= status < 400 else "provider_response_failed"


def _send(request: urllib.request.Request, open_url: Callable[..., Any]) -> Any:
    """Send the request once and decode the reply; a failure says whether the query may have arrived."""
    try:
        with open_url(request, timeout=_TIMEOUT_SEC) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
            # A bounded read ends quietly when the connection does. ``length`` is what the declared size still lacks;
            # it is None for a reply without one, and a chunked reply reports its own interruption.
            missing = getattr(response, "length", None)
            if missing and len(raw) <= _MAX_RESPONSE_BYTES:
                raise http.client.IncompleteRead(raw, missing)
    except urllib.error.HTTPError as exc:
        raise _Failed(f"GigaSearch HTTP {exc.code}: {exc.reason}", _http_reason(exc.code),
                      source_message=f"GigaSearch returned HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        reason_code = "provider_unreachable" if isinstance(exc.reason, _NOT_SENT) else "provider_outcome_unknown"
        raise _Failed(f"GigaSearch network error: {exc.reason}", reason_code,
                      source_message="GigaSearch connection failed") from None
    except TimeoutError:
        raise _Failed(f"GigaSearch timed out after {_TIMEOUT_SEC}s", "provider_outcome_unknown") from None
    except Exception as exc:
        raise _Failed(f"GigaSearch request failed: {type(exc).__name__}: {exc}", "provider_outcome_unknown",
                      source_message="GigaSearch did not return a complete reply") from None

    if len(raw) > _MAX_RESPONSE_BYTES:
        raise _Failed("GigaSearch response exceeds 4 MiB", status="unparsed")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _Failed("GigaSearch returned invalid JSON", status="unparsed") from None


def _search(query: str, limit: int, api_url: str, api_key: str) -> dict[str, Any]:
    try:
        query = _checked_query(str(query or "").strip())
        try:
            limit = min(max(1, int(limit)), _MAX_LIMIT)
        except (TypeError, ValueError):
            return _error("limit must be an integer")
        payload = _send(_request(query, limit, api_url, api_key), urllib.request.urlopen)
    except _Failed as exc:
        return _error(str(exc))
    return _normalise_response(query, payload)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Following a redirect would carry the query and the key to another address, so a 3xx stays an HTTP error."""

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _address_and_key(api: Any) -> list[str]:
    """Both settings from one read of the document, or a refusal that names the state they are in."""
    state = api.get_settings_state(list(_SETTINGS))
    if state["status"] == "access_closed":
        raise _Failed("GigaSearch may not read its settings now: the skill is unloading or lost that permission",
                      "access_closed")
    if state["status"] != "ok":
        raise _Failed("Ouroboros could not read its settings, so the GigaSearch address and key are unknown",
                      "settings_unknown")
    for name in _SETTINGS:
        if name in state["missing"]:
            raise _Failed(f"{name} is not set. Add it in Settings → Secrets", "not_configured")
        if name not in state["values"]:
            raise _Failed(f"{name} is saved in Settings but not granted to GigaSearch. Use Grant access on its card in "
                          "Skills", "missing_grants")
        if not isinstance(state["values"][name], str):
            raise _Failed(f"{name} must be saved as text in Settings → Secrets", "not_configured")
    return [state["values"][name] for name in _SETTINGS]


def web_search(api: Any, query: str) -> dict[str, Any]:
    """One search in the shared format of Ouroboros's search sources, through the same client as gigasearch_search.

    Called by this skill's internal tool under the host's search-source binding. The host pins the settings view
    to the approved recipient; the adapter uses that same view and checks Stop just before sending.
    One attempt, no retry, no redirect.

    Returns ``status`` and ``results`` (``title``, ``url``, ``snippet``). ``ok`` and ``partial`` (part of the reply
    was unusable) may add the service's own ``sources`` and ``summary`` with ``summary_kind``; ``empty`` means the
    service returned an empty list; ``unparsed`` (it replied, nothing was readable) and ``error`` add ``error`` and
    ``reason_code``.
    """
    try:
        request = _request(_checked_query(query), _DEFAULT_LIMIT, *_address_and_key(api))
        open_direct = urllib.request.build_opener(_NoRedirect).open
        try:
            stop = api.get_stop_state()  # asked last, with the request and its opener ready
            status = stop["status"]
            if not isinstance(status, str) or not status.strip():
                raise ValueError("Stop status is unreadable")
            why = "" if status == "continue" else str(stop.get("note") or stop.get("reason") or status)
        except Exception:
            raise _Failed("The search was not sent: Ouroboros could not check Stop", "stopped") from None
        if status != "continue":
            raise _Failed(f"The search was not sent: {why}", "stopped")
        return _source_answer(*_read_source(_send(request, open_direct)))
    except _Failed as exc:
        return {"status": exc.status, "results": [], "error": exc.source_message + _ADVICE.get(exc.reason_code, ""),
                "reason_code": exc.reason_code}


def _host_takes_search_sources(api: Any) -> bool:
    """Whether the negotiated PluginAPI is 2.9 or a later 2.x. An older app, or one that cannot say, does not."""
    try:
        version = api.get_runtime_info().get("plugin_api_version")
    except Exception:  # without runtime info the standalone tool must still register
        return False
    match = re.fullmatch(r"2\.([0-9]+)", str(version))
    return match is not None and int(match.group(1)) >= 9


def register(api: Any) -> None:
    """Register the GigaSearch tool through PluginAPI 2.0, and the internal search source on 2.9+."""

    def tool_search(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
        values = dict(args or {})
        values.update(kwargs)
        settings = api.get_settings(list(_SETTINGS)) or {}
        payload = _search(
            values.get("query", ""),
            values.get("limit", _DEFAULT_LIMIT),
            settings.get("GIGASEARCH_API_URL", ""),
            settings.get("GIGASEARCH_API_KEY", ""),
        )
        return json.dumps(payload, ensure_ascii=False)

    api.register_tool(
        name="gigasearch_search",
        handler=tool_search,
        description=(
            "Поиск в вебе через сервис GigaSearch. "
            "Возвращает заголовок, URL, фрагмент и доступные даты; пустая выдача и ошибка различаются. "
            "Подходит, когда пользователь выбрал GigaSearch или задаче нужна именно его выдача; известный URL открывай напрямую."
        ),
        schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Поисковый запрос.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Число результатов от 1 до 20 (по умолчанию 5).",
                    "default": _DEFAULT_LIMIT,
                    "minimum": 1,
                    "maximum": _MAX_LIMIT,
                },
            },
            "required": ["query"],
        },
        timeout_sec=_TIMEOUT_SEC,
    )

    def tool_provider(*, query: str) -> str:
        return json.dumps(web_search(api, query), ensure_ascii=False)

    if _host_takes_search_sources(api):
        api.register_tool(
            name="web_search_provider",
            handler=tool_provider,
            description="Run one GigaSearch query for the built-in web search.",
            schema={"type": "object", "properties": {"query": {"type": "string"}},
                    "required": ["query"], "additionalProperties": False},
        )
    api.log("info", "gigasearch: registered gigasearch_search")


__all__ = ["register", "web_search"]
