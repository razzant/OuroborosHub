"""Синхронный клиент для официального MCP API ВкусВилл (zero dependencies).

Официальный эндпоинт (mcp.vkusvill.ru) работает stateless — session-id
не требуется. Достаточно POST JSON-RPC на tools/call.
"""

import json
from http.client import HTTPException
import urllib.request
import urllib.error
from typing import Any

# Официальный MCP-эндпоинт ВкусВилл (из статьи на Хабре)
MCP_URL = "https://mcp.vkusvill.ru/mcp"
_TIMEOUT = 15  # seconds per HTTP call

_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-11-25",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

_next_id = 0
_MAX_PRODUCT_ID = 999_999_999
SEARCH_SORTS = ("popularity", "rating", "price_asc", "price_desc", "new")


def _make_id() -> int:
    global _next_id
    _next_id += 1
    return _next_id


def _post(payload: dict) -> dict:
    """POST JSON-RPC to the MCP endpoint, return parsed body."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(MCP_URL, data=data, method="POST")
    for k, v in _HEADERS.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8")
            ct = resp.headers.get("Content-Type", "")
            if "text/event-stream" in ct:
                return _parse_sse_json(raw) or {}
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = exc.read().decode("utf-8")[:500]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {body_text}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Сетевая ошибка: {exc.reason}") from exc
    except (OSError, HTTPException) as exc:
        raise RuntimeError(f"Сетевая ошибка: {exc}") from exc
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("MCP вернул некорректный JSON") from exc


def _parse_sse_json(raw: str) -> dict | None:
    """Extract the last JSON object from an SSE stream."""
    last_data: str | None = None
    for line in raw.splitlines():
        if line.startswith("data:"):
            last_data = line[len("data:"):].strip()
    if not last_data:
        return None
    try:
        return json.loads(last_data)
    except json.JSONDecodeError:
        return None


def _call_tool(tool_name: str, arguments: dict[str, Any]) -> dict:
    """Вызвать инструмент MCP API (stateless, без сессии)."""
    body = _post({
        "jsonrpc": "2.0",
        "id": _make_id(),
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    })
    if not isinstance(body, dict):
        raise RuntimeError("MCP вернул некорректный ответ")
    if "error" in body:
        err = body["error"]
        message = err.get("message", err) if isinstance(err, dict) else err
        raise RuntimeError(f"MCP ошибка: {message}")
    _raise_provider_error(body, tool_name)
    result = body.get("result")
    if not isinstance(result, dict):
        raise RuntimeError("MCP не вернул результат вызова")
    _raise_provider_error(result, tool_name)
    _raise_provider_error(result.get("structuredContent"), tool_name)
    if result.get("isError"):
        raise RuntimeError(f"MCP отклонил вызов {tool_name}: {_extract_text(result)}")
    for text in _text_parts(result):
        if not text.lstrip().startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except (ValueError, RecursionError):
            continue  # Ordinary text is also a valid MCP result.
        _raise_provider_error(payload, tool_name)
    return result


def _raise_provider_error(payload: Any, tool_name: str) -> None:
    if isinstance(payload, dict) and payload.get("ok") is False:
        error = payload.get("error") or payload.get("message")
        if isinstance(error, dict):
            error = error.get("message") or error.get("code")
        detail = error if isinstance(error, (str, int)) and str(error).strip() else "сервер вернул ok:false"
        raise RuntimeError(f"ВкусВилл отклонил вызов {tool_name}: {detail}")


def _text_parts(result: dict) -> list[str]:
    content = result.get("content")
    if not isinstance(content, list):
        return []
    return [item["text"] for item in content if isinstance(item, dict)
            and item.get("type") == "text" and isinstance(item.get("text"), str)]


def _extract_text(result: dict) -> str:
    """Извлечь текст из MCP result.content."""
    parts = _text_parts(result)
    return "\n".join(parts) if parts else json.dumps(result, ensure_ascii=False, indent=2)


def _bounded_integer(value: Any, name: str, maximum: int) -> int:
    if isinstance(value, str) and value.strip().isdecimal():
        try:
            value = int(value)
        except ValueError as exc:
            raise ValueError(f"{name}: укажите целое число от 1 до {maximum}") from exc
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{name}: укажите целое число от 1 до {maximum}")
    return value


# ------------------------------------------------------------------
# Публичный API (модульные функции вместо класса)
# ------------------------------------------------------------------


def check() -> str:
    """Быстрая проверка подключения."""
    result = _call_tool("vkusvill_products_search", {"q": "молоко", "page": 1})
    return _extract_text(result)


def search(query: str, page: int = 1, per_page: int = 10, sort: str = "popularity") -> str:
    """Поиск товаров."""
    if not isinstance(query, str) or not query.strip() or len(query) > 255:
        raise ValueError("query: укажите поисковый запрос до 255 символов")
    if sort not in SEARCH_SORTS:
        raise ValueError(f"sort: выберите одно из значений: {', '.join(SEARCH_SORTS)}")
    result = _call_tool("vkusvill_products_search", {
        "q": query,
        "page": _bounded_integer(page, "page", 99_999),
        "sort": sort,
    })
    return _extract_text(result)


def product_details(product_id: str) -> str:
    """Детали товара по ID."""
    result = _call_tool("vkusvill_product_details", {
        "id": _bounded_integer(product_id, "product_id из поиска", _MAX_PRODUCT_ID),
    })
    return _extract_text(result)


def create_cart(items: list[dict]) -> str:
    """Создать ссылку на корзину. xml_id содержит числовой ID из поиска."""
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("items должен содержать от 1 до 100 позиций")
    products = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict) or "xml_id" not in item:
            raise ValueError(f"Позиция {index}: укажите xml_id из поиска товаров")
        product_id = _bounded_integer(item["xml_id"], f"Позиция {index}: xml_id из поиска", _MAX_PRODUCT_ID)
        quantity = item.get("quantity", 1)
        # Preserve legacy whole-number strings and pass numeric weights unchanged.
        if isinstance(quantity, str) and quantity.strip().isdecimal():
            quantity = _bounded_integer(quantity, f"Позиция {index}: quantity", 40)
        if type(quantity) not in (int, float) or not 0.01 <= quantity <= 40:
            raise ValueError(f"Позиция {index}: quantity должно быть числом от 0.01 до 40 в единице товара")
        products.append({"id": product_id, "q": float(quantity)})
    result = _call_tool("vkusvill_cart_link_create", {
        "products": products,
    })
    return _extract_text(result)
