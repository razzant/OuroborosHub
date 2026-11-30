"""Explicit reset dates kept apart from the numerical history (0.14.1 date marks), on synthetic data only.

29.11: a source first reported a window's reset in three days with a share, then — without a usable share — that it resets in
six hours. Only readings with a share were kept, so after a later answer that omitted the window the history brought the
three-day date back. The collector now keeps each source's newest explicit date (a date mark) in the existing key-value table,
in the sweep's transaction and the history's retention. Held here:
- a newer date replaces an older one across a gap and a reopen; a newer report that the cycle ended removes it;
- a report without a date is no refutation (a fresh undated share does not silence another source's date), an older ended
  report does not veto a newer date, two incompatible future dates make none;
- the marks are pruned with the runs, capped, shrunk with the file, unreadable ones ignored, and the file stays the v2 format;
- a limit restored only by a date stands on the chart's scale, the pace scope's slots and coverage alike, and the model's
  snapshot stops being valid when the date passes;
- no date changes a figure, a schedule or a future.
"""
import json
import os
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

import plugin
import quota_history
import quota_summary as qs
import test_quotas
from test_reserve import WEEK, _node, payload, profile, widget_reserve

N = 1795970000.0
H = 3600.0
HARNESS = "codex"
IDS = ("active", "reported")
PROFILES = [profile(HARNESS, sid) for sid in IDS]


def readout(sid, at, ratio, reset, source="app", fresh=True):
    window = {"id": "codex:primary", "label": "codex primary", "window_seconds": WEEK,
              "applies_to_request_kinds": ["text"]}
    if ratio is not None:
        window["used_ratio"] = ratio
    if reset is not None:
        window["resets_at"] = qs.iso_exact(reset)
    return {"subject": {"harness": HARNESS, "subject_id": sid, "plan_label": None}, "constraints": [window],
            "availability": {"state": "available"}, "observed_at": qs.iso_exact(at),
            "freshness": "fresh" if fresh else "stale", "source": source}


def run(directory, historical, current, *, only_reported=False, snapshot=False):
    profiles = [PROFILES[1]] if only_reported else PROFILES
    now = payload(([] if only_reported else [readout("active", N, .4, N + 60 * H)]) + current,
                  profiles, harnesses=(HARNESS,))
    store = quota_history.HistoryStore(Path(directory))
    for t, rows in historical:
        plugin.persist_sweep(store, payload(rows, profiles, harnesses=(HARNESS,)), "", t)
    plugin.persist_sweep(store, now, "", N)
    reopened = quota_history.HistoryStore(Path(directory))
    out = widget_reserve(reopened, now, N, N, harness=HARNESS, name_accounts=True, analytics=True)
    if snapshot:
        out["snapshot"] = plugin.reserve_view(reopened, now, N, N, chart=False, families=True, for_snapshot=True)
    return out


def dates(out):
    return [e["at"] for e in (out.get("chart") or {}).get("calendar") or []]


def numbers(out):
    """The figure and what the futures count: each schedule and line. (How long the collector has watched may change
    whether Typical has a pace yet; that is not a date's doing.)"""
    chart = out["chart"] or {}
    group = out["summary"]["groups"][0]
    futures = [chart.get("scenarios") or {}, ((chart.get("analytics") or {}).get("window") or {}).get("scenarios") or {}]
    return group["measured"], [(name, [e["at"] for e in sc.get("schedule") or []], sc.get("line"))
                               for scenarios in futures for name, sc in sorted(scenarios.items()) if name != "typical"]


@pytest.fixture
def control(tmp_path):
    return numbers(run(tmp_path / "control", [], []))


def marks(directory):
    conn = sqlite3.connect(Path(directory) / quota_history.HISTORY_FILE)
    try:
        return {key: json.loads(value) for key, value in conn.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'date' || char(31) || '%'")}
    finally:
        conn.close()


CASES = {
    # +72 h with a share, then +6 h without one, then an answer that omits the window: +6 h.
    "newer_date_survives_gap": ([(N - 1800, [readout("reported", N - 1800, .6, N + 72 * H)]),
                                 (N - 900, [readout("reported", N - 900, None, N + 6 * H)])], [], [N + 6 * H]),
    # The same source corrects its date at the SAME observation time, without a share: the stored correction (+6 h)
    # outranks the numerical run (+72 h) written with that observation's earlier content.
    "same_timestamp_correction": ([(N - 1800, [readout("reported", N - 1800, .6, N + 72 * H)]),
                                   (N - 900, [readout("reported", N - 1800, None, N + 6 * H)])], [], [N + 6 * H]),
    # The same at one observation time from two different sources: still two dates, no fact.
    "same_timestamp_other_source": ([(N - 1800, [readout("reported", N - 1800, .6, N + 72 * H)]),
                                     (N - 900, [readout("reported", N - 1800, None, N + 6 * H, "cli")])], [], []),
    # A fresh share read now without a date does not silence the date its history keeps.
    "undated_fresh_is_not_refutation": ([(N - 1800, [readout("reported", N - 1800, .8, N + 12 * H)])],
                                        [readout("reported", N, .2, None, "cli")], [N + 12 * H]),
    # An older report of an ended cycle (cli) does not veto a newer date (app).
    "older_ended_does_not_veto": ([(N - 4 * 86400, [readout("reported", N - 4 * 86400, .5, N - 2 * 86400, "cli")]),
                                   (N - 2 * H, [readout("reported", N - 2 * H, .25, N + 4 * 86400)])], [], [N + 4 * 86400]),
    # A newer report that the cycle ends (and it has ended by now) removes the older date.
    "newer_end_refutes": ([(N - 1800, [readout("reported", N - 1800, .6, N + 72 * H)]),
                           (N - 900, [readout("reported", N - 900, None, N - 60)])], [], []),
    # Another source's newer, incompatible future date: two dates, no fact.
    "conflicting_futures_are_none": ([(N - 1800, [readout("reported", N - 1800, .6, N + 72 * H)]),
                                      (N - 900, [readout("reported", N - 900, None, N + 30 * H, "cli")])], [], []),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_newest_explicit_date_of_each_source_decides(tmp_path, control, name):
    historical, current, expected = CASES[name]
    out = run(tmp_path, historical, current)
    assert dates(out) == expected, (name, out["chart"]["calendar"])
    if not current:  # the same account read now in the control: no date changes a figure, a schedule or a future
        assert numbers(out) == control, name


def test_a_date_mark_is_the_newest_observation_and_survives_reopen(tmp_path):
    store = quota_history.HistoryStore(tmp_path)
    profiles = [PROFILES[1]]
    for t, rows in [(N - 1800, [readout("reported", N - 1800, .6, N + 72 * H)]),
                    (N - 900, [readout("reported", N - 900, None, N + 6 * H)]),
                    # the same observation again only moves when it was seen
                    (N - 600, [readout("reported", N - 900, None, N + 6 * H)]),
                    # an older observation (a cached one) never replaces a newer one
                    (N - 300, [readout("reported", N - 1800, .6, N + 72 * H)]),
                    # silence (no date) leaves the mark
                    (N - 120, [readout("reported", N - 120, .7, None)])]:
        counts = plugin.persist_sweep(store, payload(rows, profiles, harnesses=(HARNESS,)), "", t)
        assert "dated" in counts
    found = marks(tmp_path)
    assert len(found) == 1, found
    observed, reset, seen, series, source = next(iter(found.values()))
    assert (observed, reset, seen, source) == (N - 900, N + 6 * H, N - 600, "app"), found
    salt = quota_history.HistoryStore(tmp_path).read(lambda s: {}, N).salt
    pseudo = qs.pseudo_id(salt, HARNESS, "reported")
    view = quota_history.HistoryStore(tmp_path).read(lambda s: {}, N, latest=lambda s: [(pseudo, series)])
    assert view.dates[(pseudo, series)] == [qs.DateMark(source="app", observed_at=N - 900, resets_at=N + 6 * H,
                                                        seen_at=N - 600)]
    # The numerical history is that of the readings with a share alone: no ratio was made for the date-only report.
    assert [(r.ratio, r.resets_at) for r in view.latest[(pseudo, series)]] == [(.7, None)]


def test_the_file_stays_the_v2_format_and_an_older_reader_accepts_it(tmp_path):
    store = quota_history.HistoryStore(tmp_path)
    plugin.persist_sweep(store, payload([readout("reported", N - 60, None, N + 6 * H)], [PROFILES[1]],
                                        harnesses=(HARNESS,)), "", N)
    conn = sqlite3.connect(Path(tmp_path) / quota_history.HISTORY_FILE)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {"meta", "run", "sweep"}
        assert conn.execute("SELECT count(*) FROM run").fetchone()[0] == 0, "a date alone is no run"
        # 0.14.0 checks only the salt in meta (and reads capped_before); the extra keys leave both as they were.
        meta = quota_history.HistoryStore._validate(conn)
        assert len(meta) == 2 and "capped_before" not in meta
        # A row this skill did not write in the date range is ignored by a read, never corruption, and pruned.
        conn.execute("INSERT INTO meta (key, value) VALUES (?, 'not json')", (quota_history.DATE_PREFIX + "x",))
        conn.commit()
    finally:
        conn.close()
    view = quota_history.HistoryStore(tmp_path).read(lambda s: {}, N, roster=lambda s: ["x"])
    assert view.state == "ok" and not view.dates
    store._sweeps_until_prune = 0
    plugin.persist_sweep(store, payload([], [PROFILES[1]], harnesses=(HARNESS,)), "", N + 60)
    assert len(marks(tmp_path)) == 1


def test_marks_are_pruned_capped_and_shrunk_with_the_history(tmp_path, monkeypatch):
    store = quota_history.HistoryStore(tmp_path)
    rows = [readout(f"s{i}", N - 60, None, N + (i + 1) * H) for i in range(5)]
    profiles = [profile(HARNESS, f"{p}{i}") for p in "stu" for i in range(5)]
    plugin.persist_sweep(store, payload(rows, profiles, harnesses=(HARNESS,)), "", N)
    # s0 seen again later; the rest last seen at N.
    plugin.persist_sweep(store, payload(rows[:1], profiles, harnesses=(HARNESS,)), "", N + 10 * 86400)
    assert len(marks(tmp_path)) == 5
    # Retention: 14 days after their last sighting the four go; s0 stays.
    store._sweeps_until_prune = 0
    plugin.persist_sweep(store, payload([], profiles, harnesses=(HARNESS,)), "", N + 14 * 86400 + 60)
    left = marks(tmp_path)
    assert [v[1] for v in left.values()] == [N + H], left
    # The cap keeps the newest seen.
    later = [readout(f"t{i}", N + 15 * 86400, None, N + 16 * 86400 + i) for i in range(4)]
    plugin.persist_sweep(store, payload(later, profiles, harnesses=(HARNESS,)), "", N + 15 * 86400)
    monkeypatch.setattr(quota_history, "MAX_DATE_MARKS", 2)
    store._sweeps_until_prune = 0
    plugin.persist_sweep(store, payload([], profiles, harnesses=(HARNESS,)), "", N + 15 * 86400 + 60)
    assert len(marks(tmp_path)) == 2
    # The file cap drops the oldest quarter of the marks with the runs (here one of four).
    for i in range(4):
        plugin.persist_sweep(store, payload([readout(f"u{i}", N + 16 * 86400 + i, None, N + 20 * 86400)], profiles,
                                            harnesses=(HARNESS,)), "", N + 16 * 86400 + i)
    before = len(marks(tmp_path))
    conn = store._open_writer(quota_history.StopControl())
    try:
        store._shrink(conn, quota_history.StopControl())
    finally:
        conn.close()
    assert len(marks(tmp_path)) == before - before // 4


def test_a_limit_known_only_by_a_date_counts_alike_everywhere(tmp_path):
    """Two sources agree on the date and disagree on the share: the restored limit is kept with that date and no value."""
    historical = [(N - 1800, [readout("reported", N - 1800, .2, N + 48 * H, "cli"),
                              readout("reported", N - 1800, .8, N + 48 * H)])]
    out = run(tmp_path, historical, [], only_reported=True, snapshot=True)
    group = out["summary"]["groups"][0]
    chart = out["chart"]
    assert dates(out) == [N + 48 * H]
    assert group["measured"]["accounts"] == 0 and group["with_last_known"]["windows"] == 0
    assert group["coverage"]["calendar_only"] == 1
    assert chart["y_max"] == group["slots"] == chart["recent_pace_scope"]["slots"] == 1, (chart["y_max"], group["slots"])
    assert chart["scenarios"] is None
    snap = out["snapshot"]
    assert snap["quota_boundary"] == N + 48 * H, snap["quota_boundary"]
    row = snap["summary"]["groups"][0]
    assert row["measured"]["windows"] == 0 and row["last_known"]["windows"] == 0


# ---------------------------------------------------------------------------
# The widget: exact instants, a share counted with a date apart, and a kept screen that draws no future.

NODE = r"""
const click = (env, key) => { const node = byFocus(env.root, key); assert.ok(node, 'missing control ' + key); node.listeners.click[0]({ stopPropagation() {} }); };
const steps = (env) => classes(env.root, 'q-step').filter((n) => n.className.split(' ').includes('cal'));
const label = (n) => n.getAttribute('aria-label');
(async () => {
  const view = JSON.parse(require('fs').readFileSync(process.env.DATES_FIXTURE, 'utf8'));
  const group = view.reserve.summary.groups[0];
  const bar = (sid) => group.bars.find((b) => b.account === 'codex:' + sid);
  let fail = false;
  const env = await boot(() => (fail ? null : view));
  await settle();
  // Two instants of one second are two steps, each said exactly.
  const cal = steps(env);
  const said = cal.map(label);
  assert.ok(said.some((s) => /:\d\d\.125 /.test(s)) && said.some((s) => /:\d\d\.875 /.test(s)), said.join(' | '));
  assert.equal(new Set(said).size, said.length, 'distinct labels: ' + said.join(' | '));
  const table = classes(env.root, 'calendar-card').map((n) => n.textContent).join(' | ');
  assert.ok(/\.125/.test(table) && /\.875/.test(table), 'Details lists both instants: ' + table);
  // A share read now whose date only another report gives: counted, the date apart — on its bar and its card.
  const key = 'bar:' + group.key + ':codex:mixed';
  assert.match(label(byFocus(env.root, key)), /share counted · reported reset .*date not in the calculation/);
  if (byFocus(env.root, key).getAttribute('aria-pressed') !== 'true') click(env, key);
  await settle();
  assert.equal(byFocus(env.root, key).getAttribute('aria-pressed'), 'true');
  const card = classes(env.root, 'q-card').map((n) => n.textContent).join(' | ');
  assert.match(card, /share counted, date not in the calculation/, card);
  assert.doesNotMatch(card, /unknown, not counted/, card);
  // The poll fails: a kept screen. Its ladder has no step and its chart no date of the calendar.
  fail = true;
  env.interval()();
  await settle();
  assert.match(env.root.textContent, /Reading could not be refreshed/);
  assert.equal(classes(env.root, 'q-step').length, 0, 'no step on a kept screen');
  assert.equal(walk(env.root).filter((n) => n.getAttribute && n.getAttribute('class') === 'cal-dot').length, 0);
  // The kept card of a share that was current keeps its known date, said as last known.
  if (byFocus(env.root, 'bar:' + group.key + ':codex:active').getAttribute('aria-pressed') !== 'true') click(env, 'bar:' + group.key + ':codex:active');
  await settle();
  const kept = classes(env.root, 'q-card').map((n) => n.textContent).join(' | ');
  assert.match(kept, /Resets in .* · \d\d:\d\d · last known/, kept);
  env.disposeHooks[0]();
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exitCode = 1; });
"""


def _dates_view(directory, horizons=("7d",)):
    """Four accounts read now: active (a share and its own reset), mixed (a share read now with no date, whose other source
    reported one earlier), early and late (dates only, an eighth of a second and seven eighths into one second)."""
    now = float(int(time.time()))
    base = now + 30 * H
    profiles = [profile(HARNESS, sid) for sid in ("active", "mixed", "early", "late")]
    store = quota_history.HistoryStore(Path(directory))
    plugin.persist_sweep(store, payload([readout("mixed", now - 1800, .5, now + 12 * H, "cli")], profiles,
                                        harnesses=(HARNESS,)), "", now - 1800)
    current = [readout("active", now - 15, .4, now + 50 * H), readout("mixed", now - 15, .3, None),
               readout("early", now - 15, None, base + .125), readout("late", now - 15, None, base + .875)]
    status = payload(current, profiles, harnesses=(HARNESS,))
    plugin.persist_sweep(store, status, "", now - 15)
    views = {}
    for horizon in horizons:
        view = plugin.build_view(status, "")
        view["reserve"] = plugin.reserve_view(store, status, now, now, harness=HARNESS, horizon=horizon,
                                              name_accounts=True, analytics=True)
        views[horizon] = view
    return views, now, base


def test_node_exact_instants_a_counted_share_with_a_date_apart_and_a_kept_screen(tmp_path):
    node = _node()
    assert node is not None, "a Node runtime is required for widget tests"
    views, now, base = _dates_view(tmp_path / "history")
    view = views["7d"]
    chart = view["reserve"]["chart"]
    assert [round(e["at"], 3) for e in chart["calendar"]] == [now + 12 * H, base + .125, base + .875], chart["calendar"]
    bars = {b["account"]: b for b in view["reserve"]["summary"]["groups"][0]["bars"]}
    assert bars["codex:early"]["reported_reset"] != bars["codex:late"]["reported_reset"]
    assert bars["codex:mixed"]["state"] == "current" and bars["codex:mixed"]["reported_reset"]
    fixture = tmp_path / "view.json"
    fixture.write_text(json.dumps(view), encoding="utf-8")
    harness = test_quotas.NODE_WIDGET_MATRIX.split("(async () => {")[0]
    result = subprocess.run([str(node), "-e", harness + NODE], cwd=Path(__file__).parent,
                            env={**os.environ, "WIDGET_PATH": str(Path(os.environ.get(
                                "QUOTAS_REVIEW_WIDGET_PATH", Path(__file__).with_name("widget.js")))),
                                 "DATES_FIXTURE": str(fixture)},
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


RAIL = """() => {
  const rail = document.querySelector('.q-rail') || document.querySelector('.q-ladder').parentElement;
  const r = rail.getBoundingClientRect();
  const steps = [...document.querySelectorAll('.q-step.cal')].map((n) => {
    const b = n.getBoundingClientRect(), w = n.querySelector('.q-step-when');
    return { left: b.left, right: b.right, inner: b.right - parseFloat(getComputedStyle(n).paddingRight), scroll: n.scrollWidth, client: n.clientWidth,
             whenRight: (() => { const r = document.createRange(); r.selectNodeContents(w); return r.getBoundingClientRect().right; })(), lines: Math.round(w.getBoundingClientRect().height / parseFloat(getComputedStyle(w).lineHeight)) };
  });
  return { width: r.width, left: r.left, right: r.right, steps, ladder: document.querySelector('.q-ladder').scrollWidth <= document.querySelector('.q-ladder').clientWidth,
           page: document.documentElement.scrollWidth <= window.innerWidth };
}"""


def test_browser_the_96px_rail_wraps_the_dates_of_the_calendar(browser, tmp_path):
    """On a desktop width the ladder stands in the 96px rail: a date of the calendar is longer than a countdown, and wraps there
    inside its step, as it does on a narrow screen."""
    from test_typical_events_browser import STUB, _open
    views, _now, _base = _dates_view(tmp_path / "history", ("7d", "24h"))
    page, errors = _open(browser, views, STUB, width=1120)
    try:
        page.wait_for_selector(".q-step.cal")
        got = page.evaluate(RAIL)
        assert 90 <= got["width"] <= 100, got
        assert got["steps"] and got["ladder"] and got["page"], got
        for step in got["steps"]:
            assert step["scroll"] <= step["client"] + 1 and step["right"] <= got["right"] + .5, got
            assert step["whenRight"] <= step["inner"] + .5, ("the date's own text stays inside its step", got)
        assert any(step["lines"] >= 2 for step in got["steps"]), ("a date wraps", got)
        assert not errors, errors
    finally:
        page.close()
