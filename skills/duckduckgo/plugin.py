"""DuckDuckGo search extension — free web search without any API key.

Uses the ``ddgs`` library to query search engines and return structured
results (title, URL, snippet). Exposes:
- A tool for the agent to call searches programmatically
- An HTTP route for the widget / external callers
- A declarative widget with a search form
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse


_MAX_RESULTS_CAP = 20
_DEFAULT_RESULTS = 5


def _web_url(href: Any) -> str:
    """A relative result has no known base because ddgs can combine several search engines."""
    if not isinstance(href, str):
        return ""
    url = href.strip(" \t\r\n\f\v")
    if any(c <= " " or c == "\x7f" for c in url):
        return ""
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or "\\" in parts.netloc:
            return ""
        if any(c.isspace() for c in parts.netloc):
            return ""
        _ = parts.port  # Access checks the port syntax and range.
    except ValueError:
        return ""
    return parts.scheme + url[len(parts.scheme):]


def _search(query: str, max_results: int = _DEFAULT_RESULTS) -> Dict[str, Any]:
    """Perform a DuckDuckGo text search.

    Report incomplete results and return an error if no web links remain.
    """
    if not isinstance(query, str):
        return {"ok": False, "error": "query must be a string"}
    cleaned = query.strip()
    if not cleaned:
        return {"ok": False, "error": "query is empty"}
    if len(cleaned) > 400:
        return {"ok": False, "error": "query too long (max 400 chars)"}

    try:
        max_results_int = int(max_results)
    except (TypeError, ValueError, OverflowError):
        max_results_int = _DEFAULT_RESULTS

    max_results = min(max(1, max_results_int), _MAX_RESULTS_CAP)

    try:
        from ddgs import DDGS
    except ImportError:
        return {"ok": False, "error": "ddgs library not installed (pip install ddgs)"}

    try:
        with DDGS() as ddgs:
            raw = list(ddgs.text(cleaned, max_results=max_results) or [])
    except Exception as exc:
        return {"ok": False, "error": f"DuckDuckGo search failed: {type(exc).__name__}: {exc}"}

    results: List[Dict[str, str]] = []
    for item in raw:
        url = _web_url(item.get("href")) if isinstance(item, dict) else ""
        if not url:
            continue
        results.append({
            "title": str(item.get("title", "")),
            "url": url,
            "snippet": str(item.get("body", "")),
        })

    payload = {"query": cleaned, "results": results, "count": len(results)}
    if not results:
        payload["ok"] = False
        payload["error"] = "No search results." if not raw else "No results had an absolute HTTP or HTTPS URL."
    elif len(results) < len(raw):
        payload["complete"] = False
        payload["omitted_count"] = len(raw) - len(results)
        payload["warning"] = "Partial results. Entries without an absolute HTTP or HTTPS URL were omitted."
    return payload


# ---------------------------------------------------------------------------
# Route handler
# ---------------------------------------------------------------------------


async def _route_search(request: Request) -> JSONResponse:
    """POST /api/extensions/duckduckgo/search

    Body: {"query": "...", "max_results": 5}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body must be a JSON object"}, status_code=400)

    raw_query = body.get("query", "")
    if not isinstance(raw_query, str):
        return JSONResponse({"ok": False, "error": "query must be a string"}, status_code=400)
    query = raw_query.strip()
    if not query:
        return JSONResponse({"ok": False, "error": "query is required"}, status_code=400)
    if len(query) > 400:
        return JSONResponse({"ok": False, "error": "query too long (max 400 chars)"}, status_code=400)

    raw_max_results = body.get("max_results")
    if isinstance(raw_max_results, float) and raw_max_results.is_integer():
        raw_max_results = int(raw_max_results)
    if raw_max_results is None or (isinstance(raw_max_results, str) and not raw_max_results.strip()):
        max_results = _DEFAULT_RESULTS
    elif isinstance(raw_max_results, bool) or not isinstance(raw_max_results, (str, int)):
        return JSONResponse({"ok": False, "error": "max_results must be an integer"}, status_code=400)
    else:
        try:
            max_results = int(raw_max_results)
        except ValueError:
            return JSONResponse({"ok": False, "error": "max_results must be an integer"}, status_code=400)

    payload = await asyncio.to_thread(_search, query, max_results)
    status = 200 if "error" not in payload else 502
    return JSONResponse(payload, status_code=status)


# ---------------------------------------------------------------------------
# Tool handler
# ---------------------------------------------------------------------------


def _tool_search(*, query: str = "", max_results: int = _DEFAULT_RESULTS) -> str:
    """Agent-callable tool. Returns JSON string with search results."""
    payload = _search(query, max_results)
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------


def register(api: Any) -> None:
    """PluginAPI v1 entry point."""
    api.register_tool(
        "search",
        _tool_search,
        description=(
            "Search the web for titles, URLs and snippets without an API key. "
            "ddgs may combine several search engines, so results can vary between calls. "
            "Prefer one-off searches over Watch. A search with no usable links fails."
        ),
        schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query string.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Number of results to return (1-20, default 5).",
                },
            },
            "required": ["query"],
        },
        timeout_sec=30,
    )
    api.register_route(
        "search",
        _route_search,
        methods=("POST",),
    )
    api.register_ui_tab(
        "search",
        "DuckDuckGo Search",
        icon="search",
        render={
            "kind": "declarative",
            "schema_version": 1,
            "components": [
                {
                    "type": "form",
                    "route": "search",
                    "method": "POST",
                    "target": "search_results",
                    "fields": [
                        {
                            "name": "query",
                            "label": "Search query",
                            "type": "text",
                            "placeholder": "Search the web...",
                            "required": True,
                        },
                        {
                            "name": "max_results",
                            "label": "Max results",
                            "type": "text",
                            "placeholder": "5",
                        },
                    ],
                    "submit_label": "Search",
                },
                {
                    "type": "json",
                    "target": "search_results",
                },
            ],
        },
    )
    api.log("info", "duckduckgo: extension registered (tool, route, ui_tab)")


__all__ = ["register"]
