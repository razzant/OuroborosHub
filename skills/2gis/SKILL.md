---
name: 2gis
title: "2GIS: maps, routes and cloud MCP"
description: >-
  2GIS (2ГИС) maps in chat, local search, geocoding, routes and isochrones.
  The cloud MCP adds distance matrices. Both options require your 2GIS API
  key for data queries. The extension can draw a PNG map without a key.
version: 1.1.2
type: extension
runtime: python3
entry: plugin.py
plugin_api: "2.0"
timeout_sec: 60
permissions:
  - net
  - tool
  - route
  - widget
env_from_settings: []
tools:
  - name: check
    description: "Проверка подключения к API 2ГИС: какие ключи заданы и жив ли сервис."
  - name: geocode
    description: "Адрес → координаты (прямое геокодирование)."
  - name: reverse_geocode
    description: "Координаты → ближайший адрес (обратное геокодирование)."
  - name: search_poi
    description: "Поиск мест и организаций по запросу рядом с точкой."
  - name: route
    description: "Маршрут между точками: расстояние, время, маневры, альтернативы."
  - name: isochrone
    description: "Изохроны: зона, достижимая от точки за заданное время (WKT)."
  - name: map
    description: "Статическая карта PNG с маркерами, линиями и полигонами."
trigger: >-
  Пользователь спрашивает про места, организации, адреса и координаты, просит
  найти что-то рядом («аптека рядом», «кофейни поблизости»), построить маршрут,
  посчитать время/расстояние в пути, показать зону достижимости (за 15 минут
  пешком), нарисовать карту с отметками или дать ссылку на карту 2ГИС, чтобы
  открыть её в деталях — по России и СНГ, где работает 2ГИС.
when_to_use: >-
  Use the installed extension for place search, geocoding, routing,
  travel-time areas, maps in chat and clickable 2GIS map links. Add the
  official cloud MCP for distance matrices, or to use 2GIS tools without
  installing the extension.
---

# 2GIS: maps, routes and cloud MCP

- **Use the extension** for place search, geocoding, routes with maneuvers, travel-time areas (isochrones), maps in chat and clickable 2GIS map links. It calls the 2GIS APIs directly. Search, geocoding and navigation use your API keys; only the PNG map tool works without a key.
- **Connect the official cloud MCP** for a distance matrix, or to use 2GIS without installing the extension. A matrix compares travel times and distances between several locations in one request. The cloud server also offers place search, geocoding, routing and maps with markers.

## Extension keys

The extension keeps two separate keys in **Settings → Skill settings → 2ГИС** (find “Skill settings” by search in Settings):

| Field | What it covers |
|---|---|
| **Ключ: карты и поиск** | Geocoder API, Places/Catalog API |
| **Ключ: навигация** | Routing API, Isochrone API |

If one key covers all services, paste it into both fields. After saving, a blank field keeps the saved key. Until a key is saved, the extension checks `TWOGIS_MAP_API_KEY` or `TWOGIS_ROUTING_API_KEY`. The PNG map uses Static API 1.0 without a key.

Get a key in [2GIS Platform Manager](https://platform.2gis.ru/): a 30-day demo key with request limits, or a paid subscription.

## Connect the 2GIS cloud MCP in Ouroboros 7.12+

If a 2GIS cloud server is already connected in Settings, use it as is. The [cloud MCP documentation](https://docs.2gis.com/api/ai/mcp-server/cloud) lists which API each tool uses.

```json
{
  "mcpServers": {
    "2gis-cloud": {
      "type": "http",
      "url": "https://mcp-2gis.api.2gis.com/mcp"
    }
  }
}
```

1. In **Settings → Extensions → MCP servers**, open **More: timeout, import, refresh**. Under **Import MCP servers**, click **Import**, paste the JSON and click **Preview**.
2. If Preview shows **Update**, rename `2gis-cloud` in the JSON to an unused ID and preview again. An update keeps saved headers. Select **Add (off)** and click **Apply 1**.
3. Open the new server. Check that **Address** is `https://mcp-2gis.api.2gis.com/mcp` and **Transport** is **Streamable HTTP**. Open **More: headers, tools, schemas → HTTP headers → Add header**, set **Header name** to `X-2GIS-API-Key` and paste your key into **Header value**. Click **Save**. Keep the key out of the URL and import JSON.
4. Click **Test** to see the tool count. With no key, 2GIS exposes three service tools (`server_info`, `list_resources`, `read_resource`). If the count is three, check your header. Turn on **Use this server**, return to **MCP servers** and turn on **Use MCP servers** if needed. Reopen the server and click **Refresh** under **Tools it offers** to see the names.
5. Ask: “Use the 2GIS cloud server's `auth_probe` to check my key and tell me which APIs it can use.” `auth_probe` checks which key header reached 2GIS and the access available to that key. Then try: “Find three coffee shops near Red Square in Moscow and give me walking directions to the closest.”

## Настройка расширения 2ГИС

Расширение раздельно хранит ключи поиска и навигации:

| Поле в настройках | Что покрывает |
|---|---|
| **Ключ: карты и поиск** | Geocoder API, Places/Catalog API |
| **Ключ: навигация** | Routing API, Isochrone API |

Если у вас один ключ на все сервисы — вставьте его в оба поля.

После сохранения поля ключей остаются пустыми. Чтобы заменить ключ,
введите новое значение; пустое поле сохраняет прежний ключ. Каждый ключ
можно обновить отдельно.

Чтобы открыть форму, найдите **Skill settings** через поиск в Settings и
выберите **2ГИС**. Если ключ ещё не сохранён, расширение попробует переменные
окружения `TWOGIS_MAP_API_KEY` /
`TWOGIS_ROUTING_API_KEY`.

В [Менеджере Платформы 2ГИС](https://platform.2gis.ru/) можно оформить бесплатный
демо-ключ на 30 дней с лимитом запросов или подписку. Проверьте доступ к API
из таблицы. Для `map` расширение обращается к Static API 1.0 без ключа.

## Инструменты

### `check`
Показывает, какие ключи заданы, и делает пробные запросы геокодирования и
расчёта изохроны. Используйте при первом подключении или при ошибке ключа.

### `geocode(query)`
Адрес → координаты. Поддерживает российские адреса и названия организаций.
Возвращает адрес, координаты и уверенность (confidence).

### `reverse_geocode(lat, lon, radius?)`
Координаты → ближайший адрес. `radius` — радиус поиска в метрах (0–2000).

### `search_poi(query, lat, lon, radius, page?)`
Поиск мест и организаций рядом с точкой. `radius` — в метрах (например 500).
Возвращает имя, адрес, координаты, рубрики и расстояние от центра.

### `route(start, end, profile, via?, route_mode?, traffic_mode?, filters?)`
Маршрут между точками.
- `start` / `end` — либо `{"lat": 55.75, "lng": 37.62}`, либо строка-адрес
  (будет геокодирована), либо `"55.75,37.62"`.
- `profile` — `car` · `taxi` · `pedestrian` · `bicycle` · `scooter` · `motorcycle` · `truck`.
- `via` — промежуточные точки.
- `route_mode` — `fastest` (по умолчанию) или `shortest`.
- `traffic_mode` — `jam` (пробки в реальном времени, по умолчанию) или `statistics`.
- `filters` — что исключить: `toll_road`, `ferry`, `dirt_road`, `highway`, `ban_car_road`, `ban_stairway`.

Возвращает расстояние, время в пути, маневры и альтернативные маршруты.

### `isochrone(lat, lon, profile, intervals, reverse?, start_time?)`
Зона достижимости от точки за заданное время (изохрона) в формате WKT.
- `profile` — `car` · `pedestrian` · `bicycle` · `public_transport`.
- `intervals` — секунды, максимум 5 значений, каждое ≤ 3600.
- `reverse` — `false` = зона, достижимая ОТ точки; `true` = зона, из которой
  можно ДОЕХАТЬ до точки.
- Для `public_transport` `reverse` не поддерживается.

### `map(...)`
Статическая карта PNG. **Ключ не требуется.**
- `lat`, `lon` — центр карты.
- `zoom` — 1–18 (по умолчанию 14).
- `markers` — `[{"lat":…, "lon":…, "color":"red"}]`. Цвета: `blue`, `red`,
  `green`, `orange`, `yellow`, `purple`, `pink`, `grey`, `black`.
- `lines` — `[{"points":[{"lat":…,"lon":…}, …], "color":"ff0000", "width":5}]`.
  Цвет линий — hex `RRGGBB`.
- `polygons` — `[{"points":[…], "strokeColor":"ff0000", "fillColor":"ff000080"}]`.
- `width` / `height` — размер в пикселях (120–1280 / 90–1280).

В чате расширение показывает карту и по возможности добавляет **кликабельную
ссылку** на интерактивную карту 2ГИС (поле `map_url`). Если встроенный показ
недоступен, инструмент возвращает путь к PNG.

## Ссылки на интерактивную карту

Откройте в браузере веб-ссылку из результата, чтобы приблизить карту и
посмотреть объекты. `map` и `route` по возможности добавляют кнопки в чат:

- `map` → `map_url` — карта `https://2gis.ru/?m=<lon>,<lat>/<zoom>`.
- `geocode` → `map_url` — найденная точка на карте (zoom 16).
- `search_poi` → `map_url` — центр поиска на карте.
- `route` → `route_url` — маршрут
  `https://2gis.ru/directions/points/<lon>,<lat>%7C<lon>,<lat>%7C<…>`
  (старт → промежуточные точки `via` → финиш).

В ссылках долгота идёт первой, точки разделяет `%7C` (код символа `|`).

## Примеры

```
# аптеки в радиусе 800 м от центра
search_poi(query="аптека", lat=55.7558, lon=37.6173, radius=800)

# маршрут на машине от адреса до адреса
route(start="Красная площадь, Москва", end="Шереметьево", profile="car")

# что достижимо за 15 минут пешком
isochrone(lat=55.7558, lon=37.6173, profile="pedestrian", intervals=[900])

# карта с маркером (+ ссылка на интерактивную карту)
map(lat=55.7558, lon=37.6173, zoom=16,
    markers=[{"lat":55.7558,"lon":37.6173,"color":"red"}])
```

## Ограничения

- Покрытие 2ГИС зависит от города. Если поиск пуст, уточните город или регион.
- Тарифы и лимиты те же, что при прямых запросах к API 2ГИС: демо-ключ ограничен
  по числу запросов.
- Навык читает геоданные. Для отзывов, бронирования и GPS-трекинга используйте
  профильные сервисы.
- Требуется сетевой доступ (`permissions: net`).

## Вопросы и быстрый чеклист

- **«Ключ не задан»** — откройте настройки расширения 2ГИС и вставьте ключ.
  `check` покажет, какой ключ отсутствует.
- **Адрес не найден** — попробуй добавить город/регион или передай координаты
  напрямую (их можно взять из `geocode`).
- **Маршрут не строится** — проверь, что задан ключ навигации (Routing API).
- **Карта пустая** — вероятно, неверный `zoom` или центр вне покрытия.
