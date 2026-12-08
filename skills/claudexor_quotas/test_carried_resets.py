"""The reported resets of the accounts not read now: a calendar on the chart, never a share of its futures.

29.11: a Codex weekly pool whose accounts were mostly not read now drew one reset mark, at the far end of the span, and said it
ran out before it, while those accounts had reported resets all through the week. Their dates are shown now, apart from the
futures: an account of the limit with no current reading whose last reading reported a reset still ahead gives that date as it
was reported (no date is made by repeating the window) and nothing else. Its dated share is counted in no line, figure or verdict.

What is held here, on the real module with a history its own collector path wrote (plugin.persist_sweep):
- the chart's calendar has every such date inside the span, one account each, and not a reset that has passed; a switched-off
  account's reported date is in it too, as a date;
- both futures, Typical and No new use, of the window the widget draws and of the chart, stay those of the accounts read now:
  their schedules, their lines and their verdicts' first reset have none of the calendar;
- the widget draws the calendar apart (hollow dots on the axis) in both futures, lists it on the reset ladder by how many accounts
  without an amount, and its verdict says that an earlier date is shown, not counted; with no Typical pace there is no Typical
  line, and the dates are still drawn.
"""
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

import plugin
import quota_history
import quota_summary as qs
import test_quotas
from test_reserve import _node, payload, profile, widget_reserve, WEEK

H = 3600.0
CURRENT = {"c1": 6 * 86400 + 14 * H, "c2": 6 * 86400 + 20 * H}   # read now; their reported resets, from now
NOT_READ = {"c3": 10 * H, "c4": 28 * H, "c5": 54 * H}           # read until LAST_READ ago, reset still ahead
PASSED = "c6"   # its last reading's reset passed an hour ago
OFF = "c7"      # switched off, not read now, reset in 20 h
CALENDAR = sorted(list(NOT_READ.values()) + [20 * H])


def _window(now, used, reset):
    return {"id": "codex:primary", "label": "codex primary", "used_ratio": round(used, 6), "window_seconds": WEEK,
            "resets_at": qs.iso(now + reset), "applies_to_request_kinds": ["text"]}


def _snap(now, sid, t, used, reset):
    return {"subject": {"harness": "codex", "subject_id": sid, "plan_label": None}, "constraints": [_window(now, used, reset)],
            "availability": {"state": "available"}, "observed_at": qs.iso(t), "freshness": "fresh", "source": "app"}


def _data(now, t, final, hours, last_read, not_read):
    span = (t - (now - hours * H)) / (hours * H)
    snaps = [_snap(now, "c1", t, 0.45 + 0.30 * span, CURRENT["c1"]), _snap(now, "c2", t, 0.30 + 0.20 * span, CURRENT["c2"])]
    if not final and t <= now - last_read:
        for sid, reset in list(not_read.items()) + [(PASSED, -H), (OFF, 20 * H)]:
            snaps.append(_snap(now, sid, t, 0.75 - 0.10 * (1.0 - span), reset))
    profiles = [profile("codex", sid, enabled=sid != OFF) for sid in tuple(CURRENT) + tuple(not_read) + (PASSED, OFF)]
    return payload(snaps, profiles, harnesses=("codex",))


def _pool(directory, hours, last_read, not_read=NOT_READ):
    """The widget's first read of the pool (build_view and its reserve over a week) after ``hours`` of sweeps every five minutes."""
    now = float(int(time.time()))
    store = quota_history.HistoryStore(directory)
    for k in range(int(hours * 12) + 1):
        t = now - hours * H + 300 * k
        if t < now - 60:
            plugin.persist_sweep(store, _data(now, t, False, hours, last_read, not_read), "", t)
    data = _data(now, now - 60, True, hours, last_read, not_read)
    plugin.persist_sweep(store, data, "", now - 60)
    view = plugin.build_view(data, "")
    view["reserve"] = widget_reserve(store, data, now - 60, now, harness="codex", name_accounts=True, analytics=True)
    return {"view": view, "now": now}


@pytest.fixture(scope="module")
def pool(tmp_path_factory):
    """Thirty hours of history: a Typical pace is measured."""
    return _pool(tmp_path_factory.mktemp("calendar"), 30, 3 * H)


@pytest.fixture(scope="module")
def short_pool(tmp_path_factory):
    """One hour of history: no Typical pace."""
    return _pool(tmp_path_factory.mktemp("calendar_short"), 1, 0.5 * H)


# Two accounts not read now report c1's very reset, one more its own: three dates of the calendar, four accounts; one time shared
# by a counted reset (c1) and a date of the calendar (c3, c4).
SAME = {"c3": CURRENT["c1"], "c4": CURRENT["c1"], "c5": 28 * H}


@pytest.fixture(scope="module")
def same_time_pool(tmp_path_factory):
    return _pool(tmp_path_factory.mktemp("calendar_same"), 30, 3 * H, SAME)


def _futures(chart):
    """(where, scenarios): the window's own futures, the ones the widget draws, and the chart's."""
    own = ((chart.get("analytics") or {}).get("window") or {}).get("scenarios") or {}
    return [("window", own), ("chart", chart.get("scenarios") or {})]


def _near(a, b):
    return abs(a - b) <= 1


def test_the_calendar_has_every_reported_date_and_the_futures_none_of_them(pool):
    now = pool["now"]
    reserve = pool["view"]["reserve"]
    group = reserve["summary"]["groups"][0]
    states = {b["account"].split(":")[1]: b["state"] for b in group["bars"]}
    assert states == {"c1": "current", "c2": "current", "c3": "last_known", "c4": "last_known", "c5": "last_known",
                      "c6": "unknown", "c7": "last_known"}, states
    chart = reserve["chart"]
    # The calendar: each reported date ahead of an account not read now, one account each; a passed reset is no date.
    assert [(round(e["at"]), e["accounts"]) for e in chart["calendar"]] == [(round(now + r), 1) for r in CALENDAR], chart["calendar"]
    assert chart["calendar_later"] is None
    figure = group["measured"]["windows"]
    counted = sorted(round(now + r) for r in CURRENT.values())
    for where, futures in _futures(chart):
        for name in ("typical", "no_new_use"):
            sc = futures[name]
            assert sc.get("status") in (None, "ok"), (where, name, sc.get("status"), sc.get("reason"))
            assert [round(e["at"]) for e in sc["schedule"]] == counted, (where, name, "only the accounts read now refill")
            assert sc["accounts"] == len(CURRENT), (where, name, sc["accounts"])
            line = sc["line"]
            assert abs(line[0][1] - figure) <= 0.011, (where, name, "the future starts at the figure read now", line[0], figure)
            assert max(v for _t, v in line if v is not None) <= len(CURRENT) + 1e-6, (where, name, "no share of the calendar")
            first = (sc.get("verdict") or {}).get("first_reset_at")
            assert first is not None and _near(first, counted[0]), (where, name, "the verdict's first reset is a counted one", first)


NODE_CALENDAR = r"""
const click = (env, key) => { const node = byFocus(env.root, key); assert.ok(node, 'missing control ' + key); node.listeners.click[0]({ stopPropagation() {} }); };
const plot = (env) => walk(classes(env.root, 'tl-block')[0]).find((n) => n.getAttribute('class') === 'chart-svg');
const drawn = (env, cls) => walk(plot(env)).filter((n) => n.getAttribute('class') === cls).length;   // the legend's own dots are not in the plot
const text = (env, cls) => classes(env.root, cls).map((n) => n.textContent).join(' | ');
(async () => {
  const view = JSON.parse(fs.readFileSync(process.env.CALENDAR_FIXTURE, 'utf8'));
  const chart = view.reserve.chart;
  const own = chart.analytics.window.scenarios;
  const env = await boot(view);
  await settle();
  const mode = process.env.MODE;
  if (mode === 'measured') {
    for (const scenario of ['typical', 'no_new_use']) {
      if (byFocus(env.root, 'scenario:' + scenario).getAttribute('aria-pressed') !== 'true') click(env, 'scenario:' + scenario);
      await settle();
      assert.equal(drawn(env, 'reset-dot'), own[scenario].schedule.length, scenario + ': the resets it counts');
      assert.equal(drawn(env, 'cal-dot'), chart.calendar.length, scenario + ': every date of the calendar, apart');
      assert.ok(drawn(env, 'line-scenario') >= 1, scenario + ': its line');
      assert.match(text(env, 'tl-verdict-sub'), /Reported resets from .* \(4 accounts\): shown, not counted/, scenario);
      assert.match(text(env, 'calm-legend'), /reported reset · not counted/, scenario);
    }
    const steps = classes(env.root, 'q-step').map((s) => s.textContent);
    assert.match(steps[0], /\d\d:\d\d1 not counted$/, 'the first date of the calendar, no amount: ' + steps.join(' | '));
    assert.ok(classes(env.root, 'q-step')[0].className.split(' ').includes('cal'), 'a step of the calendar');
    assert.ok(!steps.some((s) => /\+1\.0/.test(s) && /not counted/.test(s)), 'no amount on the calendar: ' + steps.join(' | '));
  } else if (mode === 'same') {
    // The calendar's times reach the widget as numbers; its count is of accounts, never of the events that group them.
    assert.ok(chart.calendar.every((e) => typeof e.at === 'number' && typeof e.last === 'number'), JSON.stringify(chart.calendar));
    assert.deepEqual(chart.calendar.map((e) => e.accounts), [1, 1, 2]);
    assert.match(text(env, 'tl-verdict-sub'), /Reported resets from .* \(4 accounts\): shown, not counted/);
    // At c1's reset a counted dot and a ring of the calendar stand together: the ring first, under the dot.
    const marks = walk(plot(env)).filter((n) => ['reset-dot', 'cal-dot'].includes(n.getAttribute('class')));
    const shared = marks.filter((n) => n.getAttribute('class') === 'cal-dot')
      .map((ring) => [ring, marks.find((dot) => dot.getAttribute('class') === 'reset-dot' && dot.getAttribute('cx') === ring.getAttribute('cx'))])
      .filter((pair) => pair[1]);
    assert.equal(shared.length, 1, 'one time shared by a counted reset and the calendar');
    assert.ok(marks.indexOf(shared[0][0]) < marks.indexOf(shared[0][1]), 'the ring is drawn under the dot');
    assert.ok(+shared[0][0].getAttribute('r') > +shared[0][1].getAttribute('r'), 'the ring is wider than the dot');
    // Two steps of the ladder at that time, one counted, one of the calendar: two keys, each lighting its own accounts.
    const step = (cal) => classes(env.root, 'q-step').filter((n) => n.className.split(' ').includes('cal') === cal);
    const lit = () => classes(env.root, 'q-bar').filter((b) => b.className.split(' ').includes('lit')).map((b) => b.getAttribute('data-account')).sort();
    const counted = step(false).find((n) => /^6d/.test(n.textContent));
    const calendar = step(true).find((n) => /2 not counted$/.test(n.textContent));
    assert.ok(counted && calendar, classes(env.root, 'q-step').map((n) => n.textContent).join(' | '));
    const keys = [counted.getAttribute('data-focus'), calendar.getAttribute('data-focus')];
    assert.notEqual(keys[0], keys[1], 'no alias of the key: ' + keys);
    assert.match(calendar.textContent, /2 not counted$/);
    click(env, keys[1]);
    await settle();
    assert.deepEqual(lit(), ['codex:c3', 'codex:c4'], 'the step of the calendar lights its accounts');
    assert.equal(byFocus(env.root, keys[1]).getAttribute('aria-pressed'), 'true');
    assert.equal(byFocus(env.root, keys[0]).getAttribute('aria-pressed'), 'false');
    click(env, keys[0]);
    await settle();
    assert.equal(byFocus(env.root, keys[0]).getAttribute('aria-pressed'), 'true');
    assert.equal(byFocus(env.root, keys[1]).getAttribute('aria-pressed'), 'false');
  } else {
    // No Typical pace: no Typical line, the dates still drawn.
    if (byFocus(env.root, 'scenario:typical').getAttribute('aria-pressed') !== 'true') click(env, 'scenario:typical');
    await settle();
    assert.equal(drawn(env, 'line-scenario'), 0, 'no Typical line without its pace');
    assert.equal(drawn(env, 'cal-dot'), chart.calendar.length, 'the dates of the calendar are still drawn');
  }
  env.disposeHooks[0]();
})().catch((e) => { console.error(e.stack || e); process.exit(1); });
"""


def _run_node(view, mode):
    node = _node()
    assert node is not None, "a Node runtime is required for widget tests"
    harness = test_quotas.NODE_WIDGET_MATRIX.split("(async () => {")[0]
    widget = Path(os.environ.get("QUOTAS_REVIEW_WIDGET_PATH", Path(__file__).with_name("widget.js")))
    with tempfile.TemporaryDirectory(prefix="quota-calendar-") as directory:
        fixture = Path(directory, "view.json")
        fixture.write_text(json.dumps(view), encoding="utf-8")
        return subprocess.run([str(node), "-e", harness + NODE_CALENDAR], cwd=Path(__file__).parent,
                              env={**os.environ, "WIDGET_PATH": str(widget), "CALENDAR_FIXTURE": str(fixture), "MODE": mode},
                              capture_output=True, text=True, timeout=60)


def test_node_the_widget_draws_the_calendar_apart_in_both_futures(pool):
    result = _run_node(pool["view"], "measured")
    assert result.returncode == 0, result.stdout + result.stderr


def test_node_with_no_typical_pace_the_dates_stay_and_no_line_is_drawn(short_pool):
    chart = short_pool["view"]["reserve"]["chart"]
    assert chart["analytics"]["window"]["scenarios"]["typical"]["status"] in ("warming_up", "insufficient"), chart["analytics"]["window"]["scenarios"]["typical"]["status"]
    assert len(chart["calendar"]) == len(CALENDAR)
    result = _run_node(short_pool["view"], "short")
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_date_read_now_with_no_usable_share_is_in_the_calendar_only_when_unambiguous(tmp_path):
    """A reading of now with no share (no ratio) still reports when its window resets, and two sources that disagree on the share
    alone still agree on that date: both are dates of the calendar. An incompatible date is a conflict; the absence of a date
    from one source is not. None of them is a share of any future."""
    from test_reserve import snap, constraint, NOW
    rows = [snap("codex", "m1", [constraint("primary", .3, reset=5 * 86400)]),
            snap("codex", "u1", [constraint("primary", None, reset=12 * 3600)]),
            snap("codex", "v1", [constraint("primary", .2, reset=40 * 3600)], source="app"),
            snap("codex", "v1", [constraint("primary", .6, reset=40 * 3600)], source="cli"),
            snap("codex", "d1", [constraint("primary", .2, reset=20 * 3600)], source="app"),
            snap("codex", "d1", [constraint("primary", .2, reset=30 * 3600)], source="cli"),
            snap("codex", "n1", [constraint("primary", None, reset=15 * 3600)], source="app"),
            snap("codex", "n1", [constraint("primary", None)], source="cli")]
    data = payload(rows, [profile("codex", sid) for sid in ("m1", "u1", "v1", "d1", "n1")], harnesses=("codex",))
    reserve = plugin.reserve_view(quota_history.HistoryStore(tmp_path), data, NOW, NOW, horizon="7d", name_accounts=True)
    chart = reserve["chart"]
    assert [(e["at"], e["accounts"]) for e in chart["calendar"]] == [(round(NOW + hours * 3600), 1) for hours in (12, 15, 40)], chart["calendar"]
    bars = {b["account"].split(":")[1]: b for b in reserve["summary"]["groups"][0]["bars"]}
    assert {sid for sid, b in bars.items() if b.get("reported_reset")} == {"u1", "v1", "n1"}, bars
    assert bars["m1"]["state"] == "current" and all(bars[sid]["state"] == "unknown" for sid in ("u1", "v1", "d1", "n1"))
    for name in ("no_new_use", "typical"):
        sc = chart["scenarios"][name]
        assert all(round(e["at"]) == round(NOW + 5 * 86400) for e in sc["schedule"]), (name, sc["schedule"])
        # Typical has no line here (no history): no new use draws m1 alone, to its one window.
        assert sc["accounts"] == 1 and max([v for _t, v in sc["line"] if v is not None] or [0.0]) <= 1.0 + 1e-6, (name, "m1 alone")


def test_node_one_time_shared_by_a_counted_reset_and_the_calendar(same_time_pool):
    result = _run_node(same_time_pool["view"], "same")
    assert result.returncode == 0, result.stdout + result.stderr


SHARED_MARKS = """() => {
  const svg = document.querySelector('.tl-block .chart-svg');
  const marks = [...svg.querySelectorAll('circle.reset-dot, circle.cal-dot')];
  const ring = marks.filter((n) => n.classList.contains('cal-dot'))
    .find((r) => marks.some((d) => d.classList.contains('reset-dot') && d.getAttribute('cx') === r.getAttribute('cx')));
  if (!ring) return null;
  const dot = marks.find((d) => d.classList.contains('reset-dot') && d.getAttribute('cx') === ring.getAttribute('cx'));
  const style = (n) => getComputedStyle(n);
  return { under: marks.indexOf(ring) < marks.indexOf(dot), ringW: ring.getBBox().width, dotW: dot.getBBox().width,
           ringFill: style(ring).fill, dotFill: style(dot).fill, ringStroke: style(ring).strokeWidth,
           dots: svg.querySelectorAll('circle.reset-dot').length, rings: svg.querySelectorAll('circle.cal-dot').length };
}"""


def test_browser_a_shared_time_shows_both_marks(browser, same_time_pool):
    """In real engines, at one time a ring of the calendar stands under a counted reset's dot and around it: the dot keeps its fill,
    the ring is wider and has none, so neither hides the other."""
    from test_reserve import with_i18n
    from test_window_tabs import STUB
    view = same_time_pool["view"]
    page = browser.new_page(viewport={"width": 1100, "height": 1000})
    try:
        page.set_content('<!doctype html><html><head><meta charset="utf-8"></head><body><div id="root"></div></body></html>')
        page.evaluate(with_i18n(STUB), view)
        page.add_script_tag(content=Path(__file__).with_name("widget.js").read_text(encoding="utf-8"))
        page.wait_for_selector(".tl-block .chart-svg circle.cal-dot", timeout=8000)
        got = page.evaluate(SHARED_MARKS)
    finally:
        page.close()
    chart = view["reserve"]["chart"]
    assert got is not None, "no time shared by a counted reset and the calendar"
    assert got["under"] and got["ringW"] > got["dotW"] + 1, got
    assert got["ringFill"] in ("none", "transparent", "rgba(0, 0, 0, 0)") and got["dotFill"] not in ("none", "transparent"), got
    assert got["rings"] == len(chart["calendar"]) and got["dots"] == len(chart["analytics"]["window"]["scenarios"]["typical"]["schedule"]), got



def test_date_only_agreement_dedup_and_new_observation_that_refutes_it(tmp_path):
    from test_reserve import snap, constraint, NOW

    def view(rows):
        data = payload(rows, [profile('codex', sid) for sid in ('both', 'split', 'stale', 'ended')], harnesses=('codex',))
        return plugin.reserve_view(quota_history.HistoryStore(tmp_path), data, NOW, NOW, horizon='7d', name_accounts=True)

    def row(sid, ratio, reset, **kwargs):
        return snap('codex', sid, [constraint('primary', ratio, reset=reset)], **kwargs)

    # The numeric tie-break selects cli for split. The other source's explicit time
    # is visible, but it does not change the selected reading or either future.
    rows = [row('split', .2, 20 * H), row('split', .2, None, source='cli'),
            row('both', .3, 10 * H), row('both', .3, 10 * H, source='cli'),
            row('stale', .2, 30 * H, fresh=False), row('stale', .7, 30 * H, source='cli', fresh=False),
            row('ended', .2, 40 * H, fresh=False), row('ended', None, -H)]
    candidate = view(rows)
    control = view([row('split', .2, None), *rows[1:4], row('stale', .2, None, fresh=False),
                    row('stale', .7, None, source='cli', fresh=False), *rows[6:]])
    chart = candidate['chart']
    assert [(e['at'], e['accounts']) for e in chart['calendar']] == [(NOW + 20 * H, 1), (NOW + 30 * H, 1)]
    assert [(e['at'], e['accounts']) for e in chart['reset_events']] == [(NOW + 10 * H, 1)]
    assert chart['scenarios'] == control['chart']['scenarios']
    assert candidate['summary']['groups'][0]['measured'] == control['summary']['groups'][0]['measured']
    bars = {b['account']: b for b in candidate['summary']['groups'][0]['bars']}
    assert bars['codex:stale']['left'] is None
    assert 'reported_reset' not in bars['codex:ended']


def test_browser_dense_times_available_in_details_on_both_horizons(browser, tmp_path):
    from test_typical_events_browser import STUB, _open
    from test_reserve import snap, constraint

    now = float(int(time.time()))
    midnight = int(now // 86400) * 86400
    times = [midnight + 2 * 86400 + 9 * H + 60 * minute for minute in (20, 28, 34)]
    rows = [snap('codex', 'measured', [constraint('primary', .3)], observed_abs=now - 15)]
    names = {'calendar-a': times[0], 'calendar-b': times[1], 'calendar-c': times[2], 'calendar-off': times[1]}
    for sid, at in names.items():
        window = dict(constraint('primary', None), resets_at=qs.iso(at))
        rows.append(snap('codex', sid, [window], observed_abs=now - 15))
    status = payload(rows, [profile('codex', sid, enabled=sid != 'calendar-off') for sid in ('measured', *names)], harnesses=('codex',))
    store = quota_history.HistoryStore(tmp_path)
    views = {}
    for horizon in ('7d', '24h'):
        view = plugin.build_view(status, '')
        view['reserve'] = plugin.reserve_view(store, status, now, now, harness='codex', horizon=horizon,
                                              name_accounts=True, analytics=True)
        views[horizon] = view
    page, errors = _open(browser, views, STUB, width=390)
    try:
        page.locator('[data-focus="scenario:no_new_use"]').click()
        page.locator('[data-focus="horizon:7d"]').click()
        page.locator('[data-focus="chart-table"]').click()
        times_visible = page.locator('.calendar-card tbody tr td:first-child')
        page.wait_for_function("document.querySelectorAll('.calendar-card tbody tr').length === 3")
        clocks = page.evaluate("(times) => times.map(t => new Date(t * 1000).toTimeString().slice(0, 5))", times)
        assert [text[-5:] for text in times_visible.all_inner_texts()] == clocks
        assert page.locator('.calendar-card tbody tr:nth-child(2) td:nth-child(2)').inner_text().startswith('2 · 1 switched off')
        assert 'no reset in this calculation' in page.locator('.tl-verdict-head').inner_text()
        assert '4 accounts' in page.locator('.tl-verdict-sub').inner_text()
        assert page.locator('.tl-block .chart-svg .reset-dot').count() == 0
        page.locator('.q-step.cal').first.click()
        card = page.locator('.q-card')
        assert clocks[0] in card.inner_text() and 'not counted' in card.inner_text()
        assert 'no reading' in card.inner_text()
        assert page.locator('.q-ladder').evaluate('(node) => node.scrollWidth <= node.clientWidth')
        page.locator('[data-focus="horizon:24h"]').click()
        page.wait_for_function("document.querySelector('.tl-verdict-sub').textContent.includes('beyond this view')")
        assert clocks[0] in page.locator('.tl-verdict-sub').inner_text()
        assert '1 account)' in page.locator('.tl-verdict-sub').inner_text()
        assert page.locator('.tl-block .chart-svg .cal-dot').count() == 0
        assert not errors, errors
    finally:
        page.close()
