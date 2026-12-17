"""ВкусВилл extension — поиск товаров, детали и корзина через официальный MCP API."""

from __future__ import annotations
import json
from typing import Any

_api = None
_client = None  # module reference


def register(api: Any) -> None:
    global _api, _client
    _api = api

    from . import client as _mod
    _client = _mod

    api.register_tool(
        name="vkusvill_check",
        description="Быстрая проверка подключения к MCP API ВкусВилл.",
        schema={"type": "object", "properties": {}},
        handler=tool_check,
    )
    api.register_tool(
        name="vkusvill_search",
        description=(
            "Поиск товаров ВкусВилл по ключевым словам. "
            "Используйте ID и единицу товара (unit) из результата для корзины."
        ),
        schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 255,
                    "description": "Поисковый запрос (напр. 'молоко 3.2%', 'хлеб бородинский')",
                },
                "page": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 99999,
                    "description": "Номер страницы (с 1, по умолчанию 1)",
                },
                "sort": {
                    "type": "string",
                    "description": "Сортировка: popularity, rating, price_asc, price_desc, new",
                    "enum": list(_mod.SEARCH_SORTS),
                },
            },
            "required": ["query"],
        },
        handler=tool_search,
    )
    api.register_tool(
        name="vkusvill_product",
        description=(
            "Детальная информация о товаре ВкусВилл по ID: "
            "состав, КБЖУ, цена, рейтинг, условия хранения, срок годности."
        ),
        schema={
            "type": "object",
            "properties": {
                "product_id": {
                    "type": "string",
                    "description": "ID товара от 1 до 999999999 (из результатов поиска)",
                },
            },
            "required": ["product_id"],
        },
        handler=tool_product,
    )
    api.register_tool(
        name="vkusvill_cart",
        description=(
            "Создать ссылку на корзину ВкусВилл с выбранными товарами. "
            "Количество задаётся в unit товара из поиска. Для весового товара уточните вес в кг, "
            "если пользователь назвал число штук."
        ),
        schema={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "Позиции корзины, например 350 г весового товара: [{\"xml_id\": \"12345\", \"quantity\": 0.35}]",
                    "minItems": 1,
                    "maxItems": 100,
                    "items": {
                        "type": "object",
                        "properties": {
                            "xml_id": {"type": "string", "description": "ID от 1 до 999999999 из результатов поиска"},
                            "quantity": {
                                "type": "number", "minimum": 0.01, "maximum": 40,
                                "description": "Количество в unit товара из поиска (например, 0.35 кг для весового). По умолчанию 1 в той же единице.",
                            },
                        },
                        "required": ["xml_id"],
                    },
                },
            },
            "required": ["items"],
        },
        handler=tool_cart,
    )
    api.log("info", "vkusvill: registered 4 tools (stateless MCP, mcp.vkusvill.ru)")


def _error(exc: Exception) -> str:
    return json.dumps({"ok": False, "error": str(exc) or type(exc).__name__}, ensure_ascii=False)


def tool_check(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
    try:
        text = _client.check()
        return f"✅ Подключение к MCP API ВкусВилл работает.\n{text[:300]}"
    except (ValueError, TypeError, RuntimeError, AttributeError) as exc:
        return _error(exc)


def tool_search(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
    if args is None:
        args = kwargs
    try:
        return _client.search(query=args.get("query", ""), page=args.get("page", 1),
                              sort=args.get("sort", "popularity"))
    except (ValueError, TypeError, RuntimeError, AttributeError) as exc:
        return _error(exc)


def tool_product(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
    if args is None:
        args = kwargs
    try:
        return _client.product_details(product_id=args.get("product_id", ""))
    except (ValueError, TypeError, RuntimeError, AttributeError) as exc:
        return _error(exc)


def tool_cart(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
    if args is None:
        args = kwargs
    try:
        return _client.create_cart(args.get("items", []))
    except (ValueError, TypeError, RuntimeError, AttributeError) as exc:
        return _error(exc)
