---
name: weather
description: Wide polished weather widget — current conditions, compact forecast, astronomy, and resilient wttr.in cache (no API key).
version: 0.3.3
type: extension
entry: plugin.py
plugin_api: "2.0"
permissions: [net, tool, route, widget]
env_from_settings: []
tools:
  - {name: fetch, effect: read}
when_to_use: User asks about weather, temperature, forecast, current conditions, wind, humidity, sunrise/sunset, or a weather dashboard for a city.
ui_tab:
  tab_id: widget
  title: Weather
  icon: cloud
  render:
    kind: declarative
    schema_version: 1
    span: 2
    components:
      - type: form
        route: forecast
        method: GET
        target: result
        submit_label: Update
        fields:
          - name: city
            label: City
            type: text
            default: Moscow
            required: true
      - type: table
        target: result
        path: weather_summary
        columns:
          - label: Now
            path: now
          - label: Feels
            path: feels
          - label: Wind
            path: wind
          - label: Humidity
            path: humidity
      - type: markdown
        target: result
        path: advisory_markdown
      - type: key_value
        target: result
        path: metric_chips
      - type: tabs
        target: result
        tabs:
          - label: Forecast
            components:
              - type: table
                path: forecast_rows
                columns:
                  - label: Day
                    path: day
                  - label: Sky
                    path: outlook
                  - label: Temp
                    path: range
          - label: Hourly
            components:
              - type: chart
                path: hourly_chart
                chart_type: line
          - label: Details
            components:
              - type: kv
                fields:
                  - label: Location
                    path: resolved_to
                  - label: Temperature
                    path: temp_display
                  - label: Feels like
                    path: feels_like_display
                  - label: Condition
                    path: condition
                  - label: Cache
                    path: cache_state
              - type: markdown
                path: astro_markdown
---

# Weather

A polished, wide **weather cockpit** widget for Ouroboros.

- **No API key**: it uses public `wttr.in` JSON.
- **No binary assets**: weather identity comes from Unicode, host tables, key-value rows, and charts.
- **No custom browser JavaScript**: the widget stays inside the reviewed declarative renderer.
- **No broad filesystem permission**: cache files live only under `PluginAPI.get_state_dir()`.

## Tool use

The agent-callable tool is exposed as `ext_9_r_weather_fetch` and returns the same rich JSON surface as the widget route:

```json
{
  "city": "Tokyo",
  "units": "metric"
}
```

The response includes current conditions, a comfort index, forecast rows, hourly chart data, astronomy, advisories and cache status.
For a temperature Watch, compare `temp_c` (Celsius in both unit modes). Comparing the whole response also picks up changes to `cache_state` and `cached_at_epoch`.

## Network and cache policy

The extension requests `https://wttr.in/<city>?format=j1` and refuses cross-host redirects. It caches each city and unit mode separately for 30 minutes.

If a refresh fails or lacks a valid current temperature, the widget and tool can show cached data less than six hours old. Without that fallback they return `ok: false` and `error` (HTTP 502).
Fallbacks and reports missing other numeric readings include `complete: false` and a warning. Watch skips failed and incomplete readings. Missing current metrics are `null`, and the chart omits incomplete points.
