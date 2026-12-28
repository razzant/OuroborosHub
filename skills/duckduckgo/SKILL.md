---
name: duckduckgo
description: Search the web without an API key. The ddgs library may combine results from several search engines.
version: 0.1.6
type: extension
runtime: python3
entry: plugin.py
plugin_api: "2.0"
permissions: [net, tool, route, widget]
env_from_settings: []
tools:
  - {name: search, effect: read}
dependencies:
  - ddgs
when_to_use: User asks to search the web, find information, look up facts, or research a topic — and no OpenAI key is available for web_search.
timeout_sec: 60
ui_tab:
  tab_id: search
  title: DuckDuckGo Search
  icon: search
  render:
    kind: declarative
    schema_version: 1
    components:
      - type: form
        route: search
        method: POST
        target: search_results
        fields:
          - name: query
            label: Search query
            type: text
            placeholder: "Search the web..."
            required: true
          - name: max_results
            label: Max results
            type: text
            placeholder: "5"
        submit_label: Search
      - type: json
        target: search_results
---

# DuckDuckGo Search

Use this for one-off searches. `ddgs` may combine results from different
search engines, so the same query can return different links or rankings.
Prefer a stable source for Watch. An empty search counts as a failure.

## Capabilities

- **Agent tool**: `ext_..._duckduckgo_search` — the LLM can call this to search the web
- **HTTP route**: `POST /api/extensions/duckduckgo/search` — JSON body `{"query": "...", "max_results": 5}`
- **Widget**: declarative form on the Widgets page for manual searches

## Results

Each result includes a title, an absolute HTTP or HTTPS URL and a snippet.
`count` is the number returned. If only some results have usable web addresses,
the tool and route keep those links and include `complete: false`, `warning`
and `omitted_count`. A failed search or a response with no usable links returns
`ok: false` and `error` (HTTP 502). Invalid requests return HTTP 400.
Watch skips failed and incomplete readings.

## Dependencies

Requires the `ddgs` Python package. Ouroboros installs it automatically
from the manifest `dependencies` declaration during review/install.

## Network policy

The query can reach services beyond DuckDuckGo. The extension does not open result links.
