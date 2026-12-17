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


def readout(sid, at, ratio, reset, source="app", fresh=True, cid="codex:primary"):
    window = {"id": cid, "label": cid.replace(":", " "), "window_seconds": WEEK,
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
        # The open reads only its named keys (salt, the caps, the writer's date watermark), never the date marks.
        assert set(meta) <= {"salt", "dates_through"} and "salt" in meta, meta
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


def test_a_limit_known_only_by_a_date_mark_is_not_read_not_a_disagreement(tmp_path):
    """No usable share was ever stored, only an explicit date: the restored limit says the account has no reading, never
    that its sources disagree (no numeric source exists to disagree)."""
    historical = [(N - 1800, [readout("reported", N - 1800, None, N + 48 * H)])]
    out = run(tmp_path, historical, [], only_reported=True)
    assert dates(out) == [N + 48 * H]
    group = out["summary"]["groups"][0]
    bar, = group["bars"]
    assert bar["state"] == "unknown" and bar["left"] is None and bar["why"] == "no_reading_in_answer", bar
    assert group["coverage"]["calendar_only"] == 1 and group["unknown"]["reasons"] == {"no_reading_in_answer": 1}


# ---------------------------------------------------------------------------
# 0.14.1 review pass: a date adds no number; one source's newest delivery; legacy files; bounded calendar.

def _paired(directory, with_date, *, max_groups=None, monkeypatch=None):
    """One measured 0.5 on the primary window (profile "active"); a second profile ("reported") that never had a share of a
    secondary window, only (with_date) a reported date for it. Read with families and the chart's analytics."""
    if max_groups is not None:
        monkeypatch.setattr(qs, "MAX_GROUPS", max_groups)
    store = quota_history.HistoryStore(Path(directory))
    # The same sweeps either way (the same watch); only the second profile's date differs.
    rows = [readout("reported", N - 900, None, N + 30 * H, cid="codex:secondary")] if with_date else []
    plugin.persist_sweep(store, payload(rows, PROFILES, harnesses=(HARNESS,)), "", N - 900)
    now = payload([readout("active", N, .5, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True,
                              analytics=True, families=True)
    return out


def test_a_date_only_limit_adds_no_number_anywhere(tmp_path):
    bare = _paired(tmp_path / "bare", False)
    dated = _paired(tmp_path / "dated", True)
    keys = [g["key"] for g in dated["summary"]["groups"]]
    assert [g["key"] for g in bare["summary"]["groups"]] == keys[:1] and len(keys) == 2, keys
    # The numerical group, the chart opened on it, Combined/Typical/No new use and each family's figures: the same.
    assert dated["summary"]["groups"][0] == bare["summary"]["groups"][0]
    assert dated["chart"]["group_key"] == bare["chart"]["group_key"] == keys[0]
    for field in ("scenarios", "analytics", "y_max", "reset_events"):
        assert dated["chart"][field] == bare["chart"][field], field
    assert dated["analytics"] == bare["analytics"]
    # The date-only window is a display group after it: a date, no value, never the tightest.
    extra = dated["summary"]["groups"][1]
    assert extra["measured"]["accounts"] == 0 and not extra["tightest"] and extra["coverage"]["calendar_only"] == 1
    assert [b["reported_reset"] for b in extra["bars"]] == [qs.iso_exact(N + 30 * H)]
    # Opened on it: its dates, no window analytics and no future of its own; the family's Combined as its numerical
    # limits give it (the same as on their own tab), so the switch to it stays.
    store = quota_history.HistoryStore(tmp_path / "dated")
    now = payload([readout("active", N, .5, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    chart = plugin.reserve_view(store, now, N, N, harness=HARNESS, group=keys[1], horizon="7d", name_accounts=True,
                                analytics=True)["chart"]
    assert chart["group_key"] == keys[1] and chart["scenarios"] is None
    assert chart["analytics"]["window"] is None and chart["analytics"]["joint"] == dated["chart"]["analytics"]["joint"]
    assert [e["at"] for e in chart["calendar"]] == [N + 30 * H]


def test_a_date_only_limit_takes_only_a_free_slot_of_the_one_group_cap(tmp_path, monkeypatch):
    # Full cap (one slot, one numerical group): no new group; the numerical one exactly as without the date.
    full = _paired(tmp_path / "full", True, max_groups=1, monkeypatch=monkeypatch)
    bare = _paired(tmp_path / "bare", False, max_groups=1, monkeypatch=monkeypatch)
    assert [g["key"] for g in full["summary"]["groups"]] == [g["key"] for g in bare["summary"]["groups"]]
    assert full["summary"]["groups"] == bare["summary"]["groups"] and len(full["summary"]["groups"]) == 1
    # One free slot: the date's tab stands in it, after the numerical one.
    free = _paired(tmp_path / "free", True, max_groups=2, monkeypatch=monkeypatch)
    keys = [g["key"] for g in free["summary"]["groups"]]
    assert len(keys) == 2 and "primary" in keys[0] and "secondary" in keys[1], keys
    assert free["summary"]["groups"][0] == bare["summary"]["groups"][0]


NODE_COVERAGE = r"""
(async () => {
  const view = JSON.parse(require('fs').readFileSync(process.env.COVERAGE_FIXTURE, 'utf8'));
  const key = view.reserve.summary.groups[1].key;
  const env = await boot(view);
  await settle();
  const ring = byFocus(env.root, 'ring:codex:' + key);
  assert.ok(ring, 'the tab of the date-only limit');
  ring.listeners.click[0]({ stopPropagation() {} });
  await settle();
  const said = walk(env.root).map((n) => (n.getAttribute && n.getAttribute('aria-label')) || '').join(' | ') + ' | ' + env.root.textContent;
  // The account known only by a date is said once, by that cause; the other roster account (which never had this limit) stays
  // the one "other account", never two.
  assert.match(said, /1 with a reported date, no amount/);
  assert.match(said, /1 other account: no reading, limit may not apply/);
  assert.doesNotMatch(said, /2 other accounts/);
  env.disposeHooks[0]();
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exitCode = 1; });
"""


def test_node_coverage_words_count_a_date_with_no_amount_once(tmp_path):
    node = _node()
    assert node is not None, "a Node runtime is required for widget tests"
    store = quota_history.HistoryStore(tmp_path / "h")
    plugin.persist_sweep(store, payload([readout("reported", N - 900, None, N + 30 * H, cid="codex:secondary")],
                                        PROFILES, harnesses=(HARNESS,)), "", N - 900)
    now = payload([readout("active", N, .5, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    view = plugin.build_view(now, "")
    view["reserve"] = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True,
                                          analytics=True)
    groups = view["reserve"]["summary"]["groups"]
    assert len(groups) == 2 and groups[1]["coverage"]["calendar_only"] == 1 and groups[1]["applicability_unknown"] == 1
    fixture = tmp_path / "view.json"
    fixture.write_text(json.dumps(view), encoding="utf-8")
    harness = test_quotas.NODE_WIDGET_MATRIX.split("(async () => {")[0]
    result = subprocess.run([str(node), "-e", harness + NODE_COVERAGE], cwd=Path(__file__).parent,
                            env={**os.environ, "WIDGET_PATH": str(Path(os.environ.get(
                                "QUOTAS_REVIEW_WIDGET_PATH", Path(__file__).with_name("widget.js")))),
                                 "COVERAGE_FIXTURE": str(fixture)},
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


def _unpersisted(directory, historical, current):
    """History written by the collector, then an answer read before its own sweep is persisted."""
    store = quota_history.HistoryStore(Path(directory))
    for t, rows in historical:
        plugin.persist_sweep(store, payload(rows, PROFILES, harnesses=(HARNESS,)), "", t)
    now = payload([readout("active", N, .4, N + 60 * H)] + current, PROFILES, harnesses=(HARNESS,))
    return widget_reserve(quota_history.HistoryStore(Path(directory)), now, N, N, harness=HARNESS, name_accounts=True)


T = N - 1800
CORRECTIONS = {
    # The answer delivers a newer content of the same source's moment: it speaks, the stored mark of it does not.
    "delivered_correction": ([readout("reported", T, .6, N + 72 * H)], [readout("reported", T, .6, N + 6 * H, fresh=False)],
                             [N + 6 * H]),
    "delivered_end": ([readout("reported", T, .6, N + 72 * H)], [readout("reported", T, .6, N - 60, fresh=False)], []),
    # Another source at the same moment is not ranked against it: two dates, none.
    "other_source_conflict": ([readout("reported", T, .6, N + 72 * H)],
                              [readout("reported", T, .6, N + 6 * H, "cli", fresh=False)], []),
    # The same date delivered again: kept.
    "same_copy": ([readout("reported", T, .6, N + 72 * H)], [readout("reported", T, .6, N + 72 * H, fresh=False)],
                  [N + 72 * H]),
}


@pytest.mark.parametrize("name", sorted(CORRECTIONS))
def test_the_newest_delivery_of_one_source_and_moment_speaks(tmp_path, name):
    history, current, expected = CORRECTIONS[name]
    out = _unpersisted(tmp_path, [(T, history)], current)
    assert dates(out) == expected, (name, out["chart"]["calendar"])


def test_a_share_read_without_a_date_finds_its_date_without_the_account_list(tmp_path):
    """The quota facet is read, the account list is not: the measured share's own kept date is still asked for (its exact
    attributed subject and limit), and its number stays the one read now."""
    store = quota_history.HistoryStore(tmp_path)
    plugin.persist_sweep(store, payload([readout("active", T, .5, N + 12 * H, "cli")], PROFILES, harnesses=(HARNESS,)),
                         "", T)
    reads = {"catalog": "ok", "accounts": "unavailable", "quota": "ok"}
    now = payload([readout("active", N, .3, None)], (), harnesses=(HARNESS,), reads=reads)
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    bar, = out["summary"]["groups"][0]["bars"]
    assert bar["state"] == "current" and bar["left"] == pytest.approx(.7), bar
    assert bar["reported_reset"] == qs.iso_exact(N + 12 * H), bar
    assert [e["at"] for e in out["chart"]["calendar"]] == [N + 12 * H]


WATERMARK = ("dates_through", "dates_unmarked_until")


def _old_writer(store, rows, t):
    """A sweep as 0.14.0 wrote it: the runs and the sweep, no date mark, and the 0.14.1 writer's watermark untouched."""
    path = Path(store.path)
    def kept():
        if not path.exists():
            return {}
        conn = sqlite3.connect(path)
        try:
            return dict(conn.execute("SELECT key, value FROM meta WHERE key IN (?, ?)", WATERMARK))
        except sqlite3.Error:
            return {}
        finally:
            conn.close()
    before = kept()
    data = payload(rows, PROFILES, harnesses=(HARNESS,))
    store.record_sweep(qs.recordable(qs.normalize(data, t), t), t, True, "")
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM meta WHERE key IN (?, ?)", WATERMARK)
        conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", sorted(before.items()))
        conn.commit()
    finally:
        conn.close()


def test_an_old_file_keeps_a_sources_last_explicit_date_within_a_bounded_look_back(tmp_path, monkeypatch):
    store = quota_history.HistoryStore(tmp_path)
    _old_writer(store, [readout("reported", N - 3 * H, .5, N + 12 * H)], N - 3 * H)
    for k, ratio in enumerate((.55, .6, .65)):   # three newer runs without a date
        _old_writer(store, [readout("reported", N - 2 * H + k * 600, ratio, None)], N - 2 * H + k * 600)
    assert not marks(tmp_path)
    reread = quota_history.HistoryStore(tmp_path)
    now = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = widget_reserve(reread, now, N, N, harness=HARNESS, name_accounts=True)
    assert dates(out) == [N + 12 * H] and out["chart"]["calendar_partial"] is False
    # The look is bounded per source: cut short of its runs it claims no date and says the calendar may be incomplete.
    monkeypatch.setattr(quota_history, "LEGACY_DATE_SCAN", 2)
    out = widget_reserve(reread, now, N, N, harness=HARNESS, name_accounts=True)
    assert dates(out) == [] and out["chart"]["calendar_partial"] is True
    # And in all, per read: when that budget runs out, the calendar says it may be incomplete.
    monkeypatch.setattr(quota_history, "LEGACY_DATE_SCAN", 32)
    monkeypatch.setattr(quota_history, "LEGACY_DATE_BUDGET", 1)
    out = widget_reserve(reread, now, N, N, harness=HARNESS, name_accounts=True)
    assert dates(out) == [] and out["chart"]["calendar_partial"] is True
    # Dates only: the numerical history's own truncation and cap are untouched.
    assert out["summary"]["history"].get("truncated") in (None, False), out["summary"]["history"]


def test_a_capped_calendar_says_so_and_never_shortens_the_numbers(tmp_path, monkeypatch):
    store = quota_history.HistoryStore(tmp_path)
    profiles = [profile(HARNESS, f"s{i}") for i in range(4)]
    plugin.persist_sweep(store, payload([readout(f"s{i}", N - 60, None, N + (i + 1) * H) for i in range(4)], profiles,
                                        harnesses=(HARNESS,)), "", N - 60)
    view = quota_history.HistoryStore(tmp_path).read(lambda s: {}, N)
    assert view.calendar_partial is False and view.capped_before is None
    monkeypatch.setattr(quota_history, "MAX_DATE_MARKS", 2)
    store._sweeps_until_prune = 0
    plugin.persist_sweep(store, payload([], profiles, harnesses=(HARNESS,)), "", N)
    view = quota_history.HistoryStore(tmp_path).read(lambda s: {}, N)
    assert len(marks(tmp_path)) == 2
    assert view.calendar_partial is True and view.capped_before is None and not view.truncated
    # Past the nominal retention of what was dropped, nothing is missing any more.
    assert quota_history.HistoryStore(tmp_path).read(lambda s: {}, N + 15 * 86400).calendar_partial is False


def test_details_list_every_reported_time_exactly_while_the_futures_group_them(tmp_path):
    """Three shares read now, resetting 10.125, 20.250 and 30.875 seconds past one minute: one event on the plot and in both
    futures (within two minutes), three exact rows in Details, each counted; a date-only account apart, not counted."""
    base = N + 20 * H
    ids = ("a", "b", "c", "d")
    rows = [readout(sid, N - 15, .3 + i / 10, base + offset) for i, (sid, offset)
            in enumerate(zip(ids, (10.125, 20.25, 30.875)))] + [readout("d", N - 15, None, base + 40 * H)]
    data = payload(rows, [profile(HARNESS, sid) for sid in ids], harnesses=(HARNESS,))
    chart = plugin.reserve_view(quota_history.HistoryStore(tmp_path), data, N, N, harness=HARNESS, horizon="7d",
                                name_accounts=True)["chart"]
    assert [e["accounts"] for e in chart["reset_events"]] == [3]
    assert [(r["iso"], r["counted"], r["reported"]) for r in chart["reported_resets"]] == [
        (qs.iso_exact(base + 10.125), 1, 0), (qs.iso_exact(base + 20.25), 1, 0), (qs.iso_exact(base + 30.875), 1, 0),
        (qs.iso_exact(base + 40 * H), 0, 1)]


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
  // A share read without a date of its own, shown with another report's date: kept, it keeps that date, said as last known;
  // still no step and no ring of it.
  click(env, 'bar:' + group.key + ':codex:mixed');
  await settle();
  const mixed = classes(env.root, 'q-card').map((n) => n.textContent).join(' | ');
  assert.match(mixed, /mixed/, mixed);
  assert.match(mixed, /Resets in .* · \d\d:\d\d · last known/, mixed);
  assert.equal(classes(env.root, 'q-step').length, 0);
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


RAIL = """(longDate) => {
  if (longDate) document.querySelector('.q-step.cal .q-step-when').textContent = longDate;
  const rail = document.querySelector('.q-rail') || document.querySelector('.q-ladder').parentElement;
  const r = rail.getBoundingClientRect();
  const steps = [...document.querySelectorAll('.q-step.cal')].map((n) => {
    const b = n.getBoundingClientRect(), w = n.querySelector('.q-step-when');
    return { left: b.left, right: b.right, inner: b.right - parseFloat(getComputedStyle(n).paddingRight), scroll: n.scrollWidth, client: n.clientWidth, text: w.textContent,
             whenRight: (() => { const r = document.createRange(); r.selectNodeContents(w); return r.getBoundingClientRect().right; })(), lines: Math.round(w.getBoundingClientRect().height / parseFloat(getComputedStyle(w).lineHeight)) };
  });
  return { width: r.width, left: r.left, right: r.right, steps, ladder: document.querySelector('.q-ladder').scrollWidth <= document.querySelector('.q-ladder').clientWidth,
           page: document.documentElement.scrollWidth <= window.innerWidth };
}"""


def test_browser_the_96px_rail_wraps_the_dates_of_the_calendar(browser, tmp_path):
    """Real dates must fit each step. A long label must wrap inside the same 96px rail."""
    from test_typical_events_browser import STUB, _open
    views, _now, _base = _dates_view(tmp_path / "history", ("7d", "24h"))
    page, errors = _open(browser, views, STUB, width=1120)
    try:
        page.wait_for_selector(".q-step.cal")
        # Short labels such as “Fri 01:59” can fit on one line. Exercise wrapping on the first rendered step
        # with a fixed long date, independent of the weekday and time zone. Measure it in the same JS turn.
        for long_date in (None, "Wednesday 31 December 23:59:59.999999Z"):
            got = page.evaluate(RAIL, long_date)
            assert 90 <= got["width"] <= 100, got
            assert got["steps"] and got["ladder"] and got["page"], got
            for step in got["steps"]:
                assert step["text"].strip(), got
                assert step["scroll"] <= step["client"] + 1 and step["right"] <= got["right"] + .5, got
                assert step["whenRight"] <= step["inner"] + .5, ("the date's own text stays inside its step", got)
            if long_date:
                first = got["steps"][0]
                assert first["text"] == long_date and first["lines"] >= 2, ("the long date wraps", got)
        assert not errors, errors
    finally:
        page.close()


NODE_EXACT = r"""
const plot = (env) => walk(classes(env.root, 'tl-block')[0]).find((n) => n.getAttribute('class') === 'chart-svg');
(async () => {
  const view = JSON.parse(require('fs').readFileSync(process.env.EXACT_FIXTURE, 'utf8'));
  const chart = view.reserve.chart;
  let env = await boot(view);
  await settle();
  // Details: every reported time, exact, the counted ones said apart.
  const rows = classes(env.root, 'calendar-card').map((c) => c.textContent).join(' | ');
  for (const part of ['.125', '.25', '.875', '.00015', '.0002', '.821']) assert.ok(rows.includes(part), part + ' in ' + rows);
  assert.match(rows, /Reported reset times/);
  // The role of each date, never the state of a share and never that a refill or a line was calculated.
  assert.match(rows, /1 · its own reading's date/);
  assert.match(rows, /1 · not used by the forecast/);
  assert.doesNotMatch(rows, /counted|date only/);
  // The plot keeps every date the skill sent, the one less than a second ahead of its rounded now too.
  assert.equal(walk(plot(env)).filter((n) => n.getAttribute('class') === 'cal-dot').length, chart.calendar.length);
  // Two dates 50 microseconds apart: two steps, two keys, two labels.
  const cal = classes(env.root, 'q-step').filter((n) => n.className.split(' ').includes('cal'));
  const near = cal.filter((n) => /\.000[12]/.test(n.getAttribute('aria-label')));
  assert.equal(near.length, 2, cal.map((n) => n.getAttribute('aria-label')).join(' | '));
  assert.notEqual(near[0].getAttribute('data-focus'), near[1].getAttribute('data-focus'));
  assert.notEqual(near[0].getAttribute('aria-label'), near[1].getAttribute('aria-label'));
  env.disposeHooks[0]();
  // An older answer without the exact list: the calendar card as before (dates not counted only).
  const old = JSON.parse(JSON.stringify(view));
  delete old.reserve.chart.reported_resets;
  env = await boot(old);
  await settle();
  const legacy = classes(env.root, 'calendar-card').map((c) => c.textContent).join(' | ');
  assert.match(legacy, /Reported reset times · not counted/);
  assert.ok(!legacy.includes('.125'), legacy);
  env.disposeHooks[0]();
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exitCode = 1; });
"""


def test_node_details_list_every_exact_time_and_keep_microsecond_identity(tmp_path):
    node = _node()
    assert node is not None, "a Node runtime is required for widget tests"
    now = float(int(time.time())) + .51        # the chart's now is rounded up to the next second
    base = float(int(now)) + 20 * H
    later = float(int(now)) + 40 * H
    ids = ("a", "b", "c", "e", "f", "g")
    rows = [readout(sid, now - 15, .3 + i / 10, base + offset)
            for i, (sid, offset) in enumerate(zip(ids, (10.125, 20.25, 30.875)))]
    rows += [readout("e", now - 15, None, later + .00015), readout("f", now - 15, None, later + .0002),
             readout("g", now - 15, None, float(int(now)) + .82)]
    data = payload(rows, [profile(HARNESS, sid) for sid in ids], harnesses=(HARNESS,))
    view = plugin.build_view(data, "")
    view["reserve"] = plugin.reserve_view(quota_history.HistoryStore(tmp_path / "h"), data, now, now, harness=HARNESS,
                                          horizon="7d", name_accounts=True, analytics=True)
    chart = view["reserve"]["chart"]
    assert chart["now"] == int(now) + 1 and chart["calendar"][0]["at"] < chart["now"], chart["calendar"]
    bars = {b["account"]: b["reported_reset"] for b in view["reserve"]["summary"]["groups"][0]["bars"]
            if b.get("reported_reset")}
    assert bars["codex:e"] != bars["codex:f"] and bars["codex:e"].endswith(".000150Z"), bars
    fixture = tmp_path / "view.json"
    fixture.write_text(json.dumps(view), encoding="utf-8")
    harness = test_quotas.NODE_WIDGET_MATRIX.split("(async () => {")[0]
    result = subprocess.run([str(node), "-e", harness + NODE_EXACT], cwd=Path(__file__).parent,
                            env={**os.environ, "WIDGET_PATH": str(Path(os.environ.get(
                                "QUOTAS_REVIEW_WIDGET_PATH", Path(__file__).with_name("widget.js")))),
                                 "EXACT_FIXTURE": str(fixture)},
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


# ---------------------------------------------------------------------------
# 0.14.1 review 3: who owns a date — one answer, one source, one moment; copies; budgets; older writers.

def _store_with(directory, sweeps, *, profiles=PROFILES):
    store = quota_history.HistoryStore(Path(directory))
    for t, rows in sweeps:
        plugin.persist_sweep(store, payload(rows, profiles, harnesses=(HARNESS,)), "", t)
    return store


def _bar(out, sid, part="primary"):
    group = next(g for g in out["summary"]["groups"] if f"|{part}|" in g["key"])
    return next((b for b in group["bars"] if b["account"] == f"codex:{sid}"), None)


@pytest.mark.parametrize("ratios", [(None, None), (.5, .6)], ids=["dates_only", "with_shares"])
@pytest.mark.parametrize("flip", [False, True], ids=["1h_first", "2h_first"])
def test_one_answer_that_contradicts_itself_keeps_no_date_whatever_its_row_order(tmp_path, ratios, flip):
    rows = [readout("reported", T, ratios[0], N + H), readout("reported", T, ratios[1], N + 2 * H)]
    rows = rows[::-1] if flip else rows
    out = run(tmp_path / "gap", [(T, rows)], [])          # the next answer omits the window
    assert dates(out) == [], out["chart"]["calendar"]
    kept = [v[1] for v in marks(tmp_path / "gap").values()]
    assert None in kept and N + H not in kept and N + 2 * H not in kept, ("the moment is kept as contradicted", kept)
    bar = _bar(out, "reported")
    assert bar is None or "reported_reset" not in bar
    # A later delivery of that same moment that is unambiguous corrects it.
    out = run(tmp_path / "fix", [(T, rows), (T + 300, [readout("reported", T, ratios[0], N + 3 * H)])], [])
    assert dates(out) == [N + 3 * H], out["chart"]["calendar"]


@pytest.mark.parametrize("corrected, copy_read, expected", [
    (N + 6 * H, N - 1800, [N + 6 * H]),      # the copy was read before the collector saw the correction
    (N - 60, N - 1800, []),                  # ... a correction to an ended cycle
    (N + 6 * H, N - 600, [N + 72 * H]),      # the copy was read after it: the copy is the newer delivery
    (N - 60, N - 600, [N + 72 * H]),
])
def test_a_kept_quota_copy_speaks_at_its_own_read_time(tmp_path, corrected, copy_read, expected):
    store = _store_with(tmp_path, [(N - 1800, [readout("reported", T, .6, N + 72 * H)]),
                                   (N - 900, [readout("reported", T, None, corrected)])])
    copy = payload([readout("active", T, .4, N + 60 * H, fresh=False), readout("reported", T, .6, N + 72 * H, fresh=False)],
                   PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(store, copy, N, N, harness=HARNESS, horizon="7d", name_accounts=True,
                              cached={"quota": copy_read})
    bar = _bar(out, "reported")
    assert ([qs.parse_instant(bar["reported_reset"])] if bar.get("reported_reset") else []) == expected, bar


def test_an_older_fresh_end_does_not_vote_against_a_newer_kept_date(tmp_path):
    """A fresh reading of this answer says its cycle ended (observed N-300); the same window's newer kept date (N-60, another
    source) says +48 h: the newer one speaks. A newer end still removes an older date."""
    store = _store_with(tmp_path, [(N - 60, [readout("reported", N - 60, None, N + 48 * H, "cli")])])
    now = payload([readout("active", N, .4, N + 60 * H), readout("reported", N - 300, .3, N - 120)],
                  PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True)
    assert dates(out) == [N + 48 * H], out["chart"]["calendar"]
    store = _store_with(tmp_path / "older", [(N - 600, [readout("reported", N - 600, None, N + 48 * H, "cli")])])
    now = payload([readout("active", N, .4, N + 60 * H), readout("reported", N - 300, .3, N - 120)],
                  PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True)
    assert dates(out) == [], out["chart"]["calendar"]


def test_dates_take_only_the_pairs_numbers_leave(tmp_path, monkeypatch):
    """0.14.0 read every pair below with its numbers first; date-only pairs fill what is left. Four windows of 'reported'
    known only by dates sort before its one numerical window (0.6 used): the 0.6 stays, the numbers are not truncated, and
    the calendar says it may be incomplete."""
    monkeypatch.setattr(quota_history, "MAX_LATEST_PAIRS", 3)
    rows = [readout("reported", T, None, N + (k + 1) * H, cid=f"codex:a{k}") for k in range(4)]
    rows.append(readout("reported", T, .6, N + 50 * H, cid="codex:zzz"))
    store = _store_with(tmp_path, [(T, rows)])
    now = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True)
    bar = _bar(out, "reported", "zzz")
    assert bar is not None and bar["state"] == "last_known" and bar["left"] == pytest.approx(.4), bar
    assert out["summary"]["history"]["truncated"] is False
    assert out["chart"]["calendar_partial"] is True


def test_an_older_writers_newer_date_is_found_after_a_mark_and_a_lost_mark_is_not_overruled(tmp_path, monkeypatch):
    # 0.14.1 marked +2 h; 0.14.0 (a rollback) then corrected it to +1 h and wrote a share without a date.
    store = _store_with(tmp_path / "rollback", [(N - 3 * H, [readout("reported", N - 3 * H, .5, N + 2 * H)])])
    _old_writer(store, [readout("reported", N - 2 * H, .55, N + H)], N - 2 * H)
    _old_writer(store, [readout("reported", N - H, .6, None)], N - H)
    now = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = widget_reserve(quota_history.HistoryStore(tmp_path / "rollback"), now, N, N, harness=HARNESS, name_accounts=True)
    assert dates(out) == [N + H], out["chart"]["calendar"]
    # A run's +2 h, then the same source's end (a date mark only); the cap then removes that mark: the old +2 h must not
    # come back from the run — the date stays unknown, and the calendar says it may be incomplete.
    store = _store_with(tmp_path / "lost", [(N - 3 * H, [readout("reported", N - 3 * H, .5, N + 2 * H)]),
                                            (N - 2 * H, [readout("reported", N - 2 * H, None, N - 3 * H + 60)])])
    out = run(tmp_path / "lost", [], [])
    assert dates(out) == []
    monkeypatch.setattr(quota_history, "MAX_DATE_MARKS", 0)
    store._sweeps_until_prune = 0
    plugin.persist_sweep(store, payload([readout("active", N - 60, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,)),
                         "", N - 60)
    assert not marks(tmp_path / "lost")
    out = widget_reserve(quota_history.HistoryStore(tmp_path / "lost"), now, N, N, harness=HARNESS, name_accounts=True)
    assert dates(out) == [] and out["chart"]["calendar_partial"] is True, out["chart"]["calendar"]


def test_a_history_this_writer_wrote_alone_never_looks_back_or_cries_partial(tmp_path, monkeypatch):
    """A source that never reports a reset: forty sweeps of 0.14.1, a share each. No read looks back over its runs for a date
    (the writer's watermark says none can hold one), so no budget is spent and nothing is said missing."""
    store = quota_history.HistoryStore(tmp_path)
    for k in range(40):
        t = N - 40 * 120 + k * 120
        plugin.persist_sweep(store, payload([readout("active", t, .4, N + 60 * H), readout("reported", t, .2 + k / 100, None)],
                                            PROFILES, harnesses=(HARNESS,)), "", t)
    monkeypatch.setattr(quota_history, "LEGACY_DATE_BUDGET", 0)   # any look past the numbers' own read would say partial
    now = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = widget_reserve(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, name_accounts=True)
    assert out["chart"]["calendar_partial"] is False and dates(out) == []


def test_the_look_stops_at_the_first_date_it_needs(tmp_path):
    """Rows the look reads beyond 0.14.0's own: none when the newest run has a date; up to the first dated one otherwise."""
    store = quota_history.HistoryStore(tmp_path)
    _old_writer(store, [readout("reported", N - 4 * H, .5, N + 12 * H)], N - 4 * H)
    for k, ratio in enumerate((.55, .6, .65)):
        _old_writer(store, [readout("reported", N - 3 * H + k * 600, ratio, None)], N - 3 * H + k * 600)
    salt = store.read(lambda s: {}, N).salt
    subject, series = qs.pseudo_id(salt, HARNESS, "reported"), next(iter(marks_free_series(tmp_path)))
    conn = store._connect(create=False)
    try:
        scan = {"budget": 100}
        first, found, ran_out = quota_history.HistoryStore._source_runs(conn, subject, series, "app", None, N, True, scan)
        assert first.ratio == .65 and found.resets_at == N + 12 * H and not ran_out
        assert scan["budget"] == 100 - 4, "the three runs without a date and the dated one"
        scan = {"budget": 100}
        first, found, _ = quota_history.HistoryStore._source_runs(conn, subject, series, "app", None, None, True, scan)
        assert found is None and scan["budget"] == 100, "no watermark: nothing looked for"
    finally:
        conn.close()


def marks_free_series(directory):
    conn = sqlite3.connect(Path(directory) / quota_history.HISTORY_FILE)
    try:
        return {row[0] for row in conn.execute("SELECT DISTINCT series FROM run")}
    finally:
        conn.close()


KEPT = [(T, [readout("reported", T, .5, N + 12 * H)])]


@pytest.mark.parametrize("history, current", [
    (KEPT, [readout("reported", N - 15, None, None)]),                                                 # no share, no date
    (KEPT, [readout("reported", N - 15, .3, None), readout("reported", N - 15, .7, None, "cli")]),     # shares disagree
    # its own reset passed (observed N-900); a newer kept date (N-300, cli) is the window's date
    ([(N - 300, [readout("reported", N - 300, None, N + 12 * H, "cli")])], [readout("reported", N - 900, .3, N - 960)]),
], ids=["invalid", "conflicting", "reset_passed"])
def test_a_reading_with_no_date_of_its_own_finds_its_kept_date_without_the_account_list(tmp_path, history, current):
    """The account list is not read; the quota facet names the exact account and window but gives no date of its own:
    its kept date is shown, its share stays what this answer says (never one from the history)."""
    store = _store_with(tmp_path, history)
    reads = {"catalog": "ok", "accounts": "unavailable", "quota": "ok"}
    now = payload([readout("active", N, .4, N + 60 * H)] + current, (), harnesses=(HARNESS,), reads=reads)
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    bar = _bar(out, "reported")
    assert bar["state"] == "unknown" and bar["left"] is None, bar
    assert bar["reported_reset"] == qs.iso_exact(N + 12 * H), bar
    # Only the exact attributed pairs are asked for their dates (each account this answer reads, never a roster guess).
    norm, groups = qs.prepare(now, N)
    salt = "f" * 32
    assert sorted(qs.date_requests(norm, groups, salt)) == sorted(
        (qs.pseudo_id(salt, HARNESS, sid), groups[0].key) for sid in ("active", "reported"))


def test_a_date_only_tab_keeps_the_familys_combined(tmp_path):
    """Two numerical windows of the family make a Combined; a third window known only by a date opens with that same
    Combined (its switch stays), no window analytics and no future of its own."""
    def both(t, ratio):
        return [readout("active", t, ratio, N + 60 * H), dict(readout("active", t, ratio / 2, N + 3 * H),
                                                              constraints=[dict(readout("active", t, ratio / 2, N + 3 * H)["constraints"][0],
                                                                                id="codex:five", window_seconds=5 * 3600)])]
    store = _store_with(tmp_path, [(N - 900, [readout("reported", N - 900, None, N + 30 * H, cid="codex:secondary")])])
    now = payload(both(N, .5), PROFILES, harnesses=(HARNESS,))
    first = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True, analytics=True)
    keys = [g["key"] for g in first["summary"]["groups"]]
    date_only = next(k for k in keys if "|secondary|" in k)
    joint = first["chart"]["analytics"]["joint"]
    assert joint["available"] is True, joint
    chart = plugin.reserve_view(store, now, N, N, harness=HARNESS, group=date_only, horizon="7d", name_accounts=True,
                                analytics=True)["chart"]
    assert chart["group_key"] == date_only and chart["scenarios"] is None
    assert chart["analytics"]["window"] is None and chart["analytics"]["joint"] == joint


def test_a_conflict_of_dates_reads_as_one_not_as_no_reset(tmp_path):
    """Two sources of a share read now disagree on its date: no date is made, and the bar says they disagree."""
    store = _store_with(tmp_path, [(T, [readout("reported", T, .5, N + 12 * H), readout("reported", T, .5, N + 30 * H, "cli")])])
    now = payload([readout("active", N, .4, N + 60 * H), readout("reported", N - 15, .3, None)], PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    bar = _bar(out, "reported")
    assert bar["state"] == "current" and "reported_reset" not in bar and bar["reset_conflict"] is True, bar
    assert dates(out) == []



NODE_DST = r"""
// Both clocks anchored before the change of hour, as the fixture was read.
const FIXED_NOW = Number(process.env.FIXED_NOW_MS);
Date.now = () => FIXED_NOW;
(async () => {
  const view = JSON.parse(require('fs').readFileSync(process.env.DST_FIXTURE, 'utf8'));
  const env = await boot(view);
  await settle();
  // Two instants an hour apart that the local clock writes alike (New York leaves daylight saving at 2027-11-07 06:00Z).
  const cells = classes(env.root, 'calendar-card').reduce((all, c) => all.concat(walk(c).filter((n) => n.tagName === 'TIME')), []);
  const shown = cells.map((n) => n.textContent);
  const twins = cells.filter((n) => /01:30/.test(n.textContent));
  assert.equal(twins.length, 2, shown.join(' | '));
  assert.notEqual(twins[0].textContent, twins[1].textContent, 'told apart: ' + shown.join(' | '));
  assert.match(twins[0].textContent + ' ' + twins[1].textContent, /UTC\u221204:00.*UTC\u221205:00|UTC\u221205:00.*UTC\u221204:00/);
  // The exact instant is recoverable from each: its full ISO.
  assert.deepEqual(twins.map((n) => n.getAttribute('datetime')).sort(), ['2027-11-07T05:30:00Z', '2027-11-07T06:30:00Z']);
  assert.ok(cells.every((n) => n.title === n.getAttribute('datetime')));
  // Times the clock does not repeat carry no offset (no clutter).
  assert.ok(cells.filter((n) => !/01:30/.test(n.textContent)).every((n) => !/UTC/.test(n.textContent)), shown.join(' | '));
  // The ladder's steps of those two dates say them apart too.
  const steps = classes(env.root, 'q-step').filter((n) => n.className.split(' ').includes('cal'))
    .map((n) => n.getAttribute('aria-label')).filter((l) => /01:30/.test(l));
  assert.equal(steps.length, 2, steps.join(' | '));
  assert.notEqual(steps[0], steps[1]);
  env.disposeHooks[0]();
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exitCode = 1; });
"""


def test_node_a_repeated_local_hour_keeps_two_exact_times_apart(tmp_path):
    node = _node()
    assert node is not None, "a Node runtime is required for widget tests"
    now = qs.parse_instant("2027-11-01T12:00:00Z")   # a fixed clock a week before New York's change of hour
    early, late = qs.parse_instant("2027-11-07T05:30:00Z"), qs.parse_instant("2027-11-07T06:30:00Z")
    profiles = [profile(HARNESS, sid) for sid in ("active", "early", "late")]
    rows = [readout("active", now - 15, .4, now + 50 * H), readout("early", now - 15, None, early),
            readout("late", now - 15, None, late)]
    status = payload(rows, profiles, harnesses=(HARNESS,))
    view = plugin.build_view(status, "")
    view["reserve"] = plugin.reserve_view(quota_history.HistoryStore(tmp_path / "h"), status, now, now, harness=HARNESS,
                                          horizon="7d", name_accounts=True, analytics=True)
    fixture = tmp_path / "view.json"
    fixture.write_text(json.dumps(view), encoding="utf-8")
    harness = test_quotas.NODE_WIDGET_MATRIX.split("(async () => {")[0]
    result = subprocess.run([str(node), "-e", harness + NODE_DST], cwd=Path(__file__).parent,
                            env={**os.environ, "TZ": "America/New_York", "FIXED_NOW_MS": str(int(now * 1000)),
                                 "WIDGET_PATH": str(Path(os.environ.get(
                                     "QUOTAS_REVIEW_WIDGET_PATH", Path(__file__).with_name("widget.js")))),
                                 "DST_FIXTURE": str(fixture)},
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


# The resolver's whole chronology contract, on synthetic evidence (N is now).
W72, W6, W5D, ENDED = N + 72 * H, N + 6 * H, N + 5 * 86400, N - 30.0
T0, T1, T2 = N - 2 * H, N - H, N - 60.0


def _reading(source, observed, reset, *, fresh=True, ratio=.5):
    return qs.Reading(harness=HARNESS, subject_id="s", source=source, fresh=fresh, observed_at=observed, key="k",
                      meaning="m", label="l", window=WEEK, models=(), ratio=ratio, ratio_problem="",
                      resets_at=reset, plan="")


def _mark(source, observed, reset, seen=None):
    return qs.DateMark(source=source, observed_at=observed, resets_at=reset, seen_at=observed if seen is None else seen)


def _run(source, observed, reset, seen=None):
    return qs.Run(source=source, ratio=.5, resets_at=reset, plan="", first_obs=observed, last_obs=observed, n_obs=1,
                  first_seen=seen or observed, last_seen=seen or observed)


CHRONOLOGY = {
    # A window omitted by this answer: silence; a source's kept date stands.
    "omitted_is_silence": ([], [], [_mark("app", T0, W72)], {}, (W72, "")),
    # A share read now without a date is silence too.
    "undated_share_is_silence": ([_reading("cli", N - 5, None)], [], [_mark("app", T0, W72)], {}, (W72, "")),
    # An explicitly ended cycle refutes the older future, whichever source says it.
    "newer_end_refutes": ([], [], [_mark("app", T0, W72), _mark("cli", T1, ENDED)], {}, (None, "")),
    # An older end never votes against a newer date.
    "older_end_does_not": ([], [], [_mark("cli", T0, ENDED), _mark("app", T1, W72)], {}, (W72, "")),
    # One source, one moment: the newest delivery speaks — a run sighted after a mark was last seen, and the reverse.
    "run_seen_later_than_mark": ([], [_run("app", T1, W6, seen=T2)], [_mark("app", T1, W72, seen=T1)], {}, (W6, "")),
    "mark_seen_later_than_run": ([], [_run("app", T1, W72, seen=T1)], [_mark("app", T1, W6, seen=T2)], {}, (W6, "")),
    # A quota facet kept from an earlier read speaks at its own read time: before the mark was last seen, after, or
    # (a real new answer) as the newest delivery.
    "copy_read_before_the_mark": ([_reading("app", T1, W72, fresh=False)], [], [_mark("app", T1, W6, seen=T2)],
                                  {"cached_at": T1}, (W6, "")),
    "copy_read_after_the_mark": ([_reading("app", T1, W72, fresh=False)], [], [_mark("app", T1, W6, seen=T1)],
                                 {"cached_at": T2}, (W72, "")),
    "a_real_answer_is_newest": ([_reading("app", T1, W72, fresh=False)], [], [_mark("app", T1, W6, seen=T2)],
                                {}, (W72, "")),
    # Fresh dated readings set aside what was observed before them, not after.
    "fresh_sets_aside_older_source": ([_reading("app", N - 5, W6)], [], [_mark("cli", T0, W5D)], {}, (W6, "")),
    "what_was_observed_after_fresh_speaks": ([_reading("app", T1, W6)], [], [_mark("cli", T2, W5D)], {}, (None, "conflict")),
    "older_fresh_end_vs_newer_kept_date": ([_reading("cli", T1, ENDED)], [], [_mark("app", T2, W72)], {}, (W72, "")),
    # A source that contradicts itself at its newest moment: no date of it or of what was before it; a newer one speaks.
    "contradicted_moment_is_unknown": ([], [], [_mark("app", T1, None)], {}, (None, "conflict")),
    "newer_date_after_a_contradiction": ([], [], [_mark("app", T0, None), _mark("cli", T1, W5D)], {}, (W5D, "")),
    "older_date_behind_a_contradiction": ([], [], [_mark("app", T1, None), _mark("cli", T0, W5D)], {}, (None, "conflict")),
    "newer_end_after_a_contradiction": ([], [], [_mark("app", T0, None), _mark("cli", T1, ENDED)], {}, (None, "")),
    # A run's date no mark of it outlived a cap: not evidence any more.
    "a_lost_marks_older_run_is_not_evidence": ([], [_run("app", T0, W72)], [], {"lost_observed": T0}, (None, "unknown")),
    "a_run_newer_than_the_loss_is": ([], [_run("app", T1, W72)], [], {"lost_observed": T0}, (W72, "")),
    # One moment is reduced by the writer's own rule: within tolerance its earliest date, ended or not.
    "one_moment_within_tolerance": ([_reading("app", T1, N + 21600), _reading("app", T1, N + 21710),
                                     _reading("cli", T1, N + 21490)], [], [], {}, (N + 21490, "")),
    # ... so an ended and a future date of one moment within tolerance are its earliest: ended, refuting an older future.
    "one_moment_ended_at_the_boundary": ([_reading("app", T1, N - 30, fresh=False), _reading("app", T1, N + 60, fresh=False)],
                                         [], [_mark("cli", T0, W72)], {}, (None, "")),
    # Ordered to the microsecond: a report a microsecond newer is newer, whatever was delivered later.
    "a_microsecond_is_an_order": ([], [_run("app", T1, W72, seen=T2)], [_mark("app", T1 + 0.000001, W6, seen=T1)], {},
                                  (W6, "")),
    # A bounded look cut short for this window: what was observed up to its frontier is unknown, a newer date still speaks.
    "behind_a_cut_look_is_unknown": ([], [], [_mark("app", T0, W72)], {"unknown_before": T1}, (None, "unknown")),
    # A cut look that found no date at all is unknown too, unless something observed after it settles the date.
    "a_cut_look_with_nothing_after_it_is_unknown": ([], [], [], {"unknown_before": T1}, (None, "unknown")),
    "a_newer_end_settles_a_cut_look": ([], [], [_mark("cli", T2, ENDED)], {"unknown_before": T1}, (None, "")),
    # Agreeing sources resolve to the newest observation's date, as the counted reading is chosen; on a tie, its own.
    "agreeing_sources_take_the_newest_observation": ([_reading("rollout", T2, W6 + .6), _reading("app", T1, W6)], [], [],
                                                     {}, (W6 + .6, "")),
    "the_counted_readings_own_date_on_a_tie": ([_reading("app", T1, W6), _reading("cli", T1, W6 + .6)], [], [],
                                               {"prefer": W6 + .6}, (W6 + .6, "")),
    # This answer is delivered when it was read: a correction of the same moment the collector saw after it speaks.
    "a_read_answer_is_its_read_time": ([_reading("app", T1, W72, fresh=False)], [], [_mark("app", T1, W6, seen=T2)],
                                       {"delivered_at": T1 + 1}, (W6, "")),
    "after_a_cut_look_speaks": ([], [], [_mark("app", T0, W72), _mark("cli", T2, W5D)], {"unknown_before": T1},
                                (W5D, "")),
}


@pytest.mark.parametrize("name", sorted(CHRONOLOGY))
def test_the_chronology_of_mixed_date_evidence(name):
    readings, runs, marks_, kwargs, expected = CHRONOLOGY[name]
    assert qs.resolve_reset(readings, runs, marks_, N, **kwargs) == expected, name


def test_a_newer_date_speaks_after_another_source_contradicted_itself(tmp_path):
    """End to end: one answer contradicts itself (app), another source's newer report (cli) gives a date the calendar shows."""
    store = _store_with(tmp_path, [(T, [readout("reported", T, .5, N + H), readout("reported", T, .6, N + 2 * H)]),
                                   (N - 600, [readout("reported", N - 600, None, W5D, "cli")])])
    now = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True)
    assert dates(out) == [W5D], out["chart"]["calendar"]


NODE_CONFLICT = r"""
(async () => {
  const view = JSON.parse(require('fs').readFileSync(process.env.CONFLICT_FIXTURE, 'utf8'));
  const key = 'bar:' + view.reserve.summary.groups[0].key + ':codex:reported';
  let fail = false;
  const env = await boot(() => (fail ? null : view));
  await settle();
  const open = async () => {
    if (byFocus(env.root, key).getAttribute('aria-pressed') !== 'true') byFocus(env.root, key).listeners.click[0]({ stopPropagation() {} });
    await settle();
    return classes(env.root, 'q-card').map((n) => n.textContent).join(' | ');
  };
  const live = await open();
  assert.match(live, /Reported resets disagree/, live);
  assert.match(byFocus(env.root, key).getAttribute('aria-label'), /Reported resets disagree/);
  assert.doesNotMatch(live, /No reset reported/, live);
  assert.equal(classes(env.root, 'q-step').filter((n) => n.className.split(' ').includes('cal')).length, 0,
    'no date of a disagreement in the ladder');
  // Kept after a failed read: the disagreement is still said, and no date of it returns.
  fail = true;
  env.interval()();
  await settle();
  const kept = await open();
  assert.match(kept, /Reported resets disagree/, kept);
  assert.doesNotMatch(kept, /No reset reported|Resets in/, kept);
  env.disposeHooks[0]();
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exitCode = 1; });
"""


@pytest.mark.parametrize("share", [True, False], ids=["share_read_now", "no_share"])
def test_node_a_real_conflict_of_dates_says_so_live_and_kept(tmp_path, share):
    node = _node()
    assert node is not None, "a Node runtime is required for widget tests"
    now = float(int(time.time()))
    if share:   # a share read now without a date; its window's kept dates disagree
        store = _store_with(tmp_path / "h", [(now - 1800, [readout("reported", now - 1800, .5, now + 12 * H),
                                                          readout("reported", now - 1800, .5, now + 30 * H, "cli")])])
        rows = [readout("reported", now - 15, .3, None)]
    else:       # no share at all; two sources of this answer disagree on its date
        store = quota_history.HistoryStore(tmp_path / "h")
        rows = [readout("reported", now - 15, None, now + 18 * H), readout("reported", now - 15, None, now + 36 * H, "cli")]
    current = payload([readout("active", now - 15, .4, now + 50 * H)] + rows, PROFILES, harnesses=(HARNESS,))
    plugin.persist_sweep(store, current, "", now - 15)
    view = plugin.build_view(current, "")
    view["reserve"] = plugin.reserve_view(quota_history.HistoryStore(tmp_path / "h"), current, now, now, harness=HARNESS,
                                          horizon="7d", name_accounts=True, analytics=True)
    bars = {b["account"]: b for b in view["reserve"]["summary"]["groups"][0]["bars"]}
    assert bars["codex:reported"]["reset_conflict"] is True, bars
    fixture = tmp_path / "view.json"
    fixture.write_text(json.dumps(view), encoding="utf-8")
    harness = test_quotas.NODE_WIDGET_MATRIX.split("(async () => {")[0]
    result = subprocess.run([str(node), "-e", harness + NODE_CONFLICT], cwd=Path(__file__).parent,
                            env={**os.environ, "WIDGET_PATH": str(Path(os.environ.get(
                                "QUOTAS_REVIEW_WIDGET_PATH", Path(__file__).with_name("widget.js")))),
                                 "CONFLICT_FIXTURE": str(fixture)},
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr



# ---------------------------------------------------------------------------
# 0.14.1 review 4: every list of dates shows the resolved fact; the forecast's assumption is labelled as one.

def _replayed(tmp_path, correction):
    """A share read at 70% with +72 h, then — without a share — the same source moves its date (+6 h), ends the cycle, or
    (control: None) says nothing; the answer replays the 70%/+72 h reading."""
    t1, t2 = N - 1800, N - 900
    store = _store_with(tmp_path, [(t1, [readout("reported", t1, .3, N + 72 * H)]),
                                   (t2, [readout("reported", t2, None, correction)])])
    now = payload([readout("active", N, .4, N + 60 * H), readout("reported", t1, .3, N + 72 * H)], PROFILES,
                  harnesses=(HARNESS,))
    return plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True, analytics=True)


@pytest.mark.parametrize("correction, fact", [(N + 6 * H, N + 6 * H), (N - 60, None)], ids=["moved", "ended"])
def test_a_measured_shares_corrected_date_is_what_every_list_shows(tmp_path, correction, fact):
    out, base = _replayed(tmp_path / "c", correction), _replayed(tmp_path / "n", None)
    chart, bar = out["chart"], _bar(out, "reported")
    assert bar["state"] == "current" and bar["left"] == pytest.approx(.7) and bar["reset_assumed"] is True, bar
    assert [e["at"] for e in chart["calendar"]] == ([fact] if fact else [])
    listed = [(r["iso"], r["counted"], r["reported"]) for r in chart["reported_resets"]]
    assert qs.iso_exact(N + 72 * H) not in [iso for iso, _c, _r in listed], listed   # an assumption is no reported time
    if fact:
        assert (qs.iso_exact(fact), 0, 1) in listed and bar["reported_reset"] == qs.iso_exact(fact)
    else:
        assert "reported_reset" not in bar
    assert chart["assumed_resets"] == 1 and base["chart"]["assumed_resets"] == 0
    # The numbers are the forecast's own, with or without the correction.
    for field in ("scenarios", "reset_events", "y_max", "analytics"):
        assert chart[field] == base["chart"][field], field
    assert out["summary"]["groups"][0]["measured"] == base["summary"]["groups"][0]["measured"]
    # Control: confirmed, the reading's own date is listed once, as counted.
    assert (qs.iso_exact(N + 72 * H), 1, 0) in [(r["iso"], r["counted"], r["reported"]) for r in base["chart"]["reported_resets"]]


def test_a_small_date_correction_is_not_the_forecast_assumption(tmp_path):
    """One source moves its date by 60 s (inside the sources' own 120 s
    reconciliation): the resolved fact is a different instant, so the
    account's own time is the forecast's assumption and every list shows
    the resolved date."""
    t1, t2 = N - 1800, N - 900
    fact = N + 2 * H + 60
    store = _store_with(tmp_path, [(t1, [readout("reported", t1, .3, N + 2 * H)]),
                                   (t2, [readout("reported", t2, None, fact)])])
    now = payload([readout("active", N, .4, N + 60 * H), readout("reported", t1, .3, N + 2 * H)], PROFILES,
                  harnesses=(HARNESS,))
    out = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True, analytics=True)
    bar = _bar(out, "reported")
    listed = [(r["iso"], r["counted"], r["reported"]) for r in out["chart"]["reported_resets"]]
    assert bar["reset_assumed"] is True, bar
    assert bar["reported_reset"] == qs.iso_exact(fact), bar
    assert dates(out) == [fact], out["chart"]["calendar"]
    assert (qs.iso_exact(fact), 0, 1) in listed, listed
    assert (qs.iso_exact(N + 2 * H), 1, 0) not in listed, listed
    assert out["chart"]["assumed_resets"] == 1


def test_a_replayed_date_reads_the_same_with_and_without_the_account_list(tmp_path):
    store = _store_with(tmp_path, [(T, [readout("reported", T, .3, N + 72 * H)]),
                                   (N - 900, [readout("reported", N - 900, None, N + 6 * H)])])
    replay = [readout("active", N, .4, N + 60 * H), readout("reported", T, .3, N + 72 * H)]
    seen = []
    for profiles, reads in ((PROFILES, None), ((), {"catalog": "ok", "accounts": "unavailable", "quota": "ok"})):
        now = payload(replay, profiles, harnesses=(HARNESS,), reads=reads)
        out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, horizon="7d",
                                  name_accounts=True)
        bar = _bar(out, "reported")
        seen.append((bar.get("reported_reset"), bar.get("reset_assumed"), dates(out)))
    assert seen[0] == seen[1] == (qs.iso_exact(N + 6 * H), True, [N + 6 * H]), seen


def test_a_replay_a_microsecond_older_never_overwrites_the_correction(tmp_path):
    t1 = N - 900.0
    store = _store_with(tmp_path, [(N - 1800, [readout("reported", N - 1800, .3, N + 72 * H)]),
                                   (N - 600, [readout("reported", t1, None, N + 6 * H)]),
                                   (N - 300, [readout("reported", t1 - 0.000001, None, N + 72 * H)])])
    omitted = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), omitted, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    assert dates(out) == [N + 6 * H], out["chart"]["calendar"]
    # The same instant delivered again with another date still corrects it.
    plugin.persist_sweep(store, payload([readout("reported", t1, None, N + 5 * H)], PROFILES, harnesses=(HARNESS,)),
                         "", N - 120)
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), omitted, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    assert dates(out) == [N + 5 * H], out["chart"]["calendar"]


def test_a_moment_means_the_same_before_and_after_it_is_stored(tmp_path):
    """app reports +21 600 s and +21 710 s at one observation, cli +21 490 s: read from the answer, and read back after the
    window is omitted, the same date."""
    rows = [readout("reported", T, .3, N + 21600), readout("reported", T, .3, N + 21710),
            readout("reported", T, .3, N + 21490, "cli")]
    store = quota_history.HistoryStore(tmp_path)
    live = payload([readout("active", N, .4, N + 60 * H)] + rows, PROFILES, harnesses=(HARNESS,))
    before = dates(plugin.reserve_view(store, live, N, N, harness=HARNESS, horizon="7d", name_accounts=True))
    plugin.persist_sweep(store, payload(rows, PROFILES, harnesses=(HARNESS,)), "", T)
    omitted = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    after = dates(plugin.reserve_view(quota_history.HistoryStore(tmp_path), omitted, N, N, harness=HARNESS,
                                      horizon="7d", name_accounts=True))
    assert before == after == [N + 21490], (before, after)


def test_a_cut_look_back_leaves_the_window_unknown_never_an_overruled_date(tmp_path):
    """0.14.1 marked +72 h; 0.14.0 then corrected it to +6 h and wrote 33 shares without a date, more than one look reads.
    That window's date is unknown — neither the overruled +72 h nor another source's older date — and a newer read wins."""
    store = _store_with(tmp_path, [(N - 5 * H, [readout("reported", N - 5 * H, .2, N + 72 * H),
                                                readout("reported", N - 5 * H, None, N + 72 * H, "cli")])])
    _old_writer(store, [readout("reported", N - 4 * H, .25, N + 6 * H)], N - 4 * H)
    for k in range(33):
        _old_writer(store, [readout("reported", N - 3 * H + k * 120, .3 + k / 1000, None)], N - 3 * H + k * 120)
    now = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = widget_reserve(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, name_accounts=True)
    bar = _bar(out, "reported")
    assert dates(out) == [] and out["chart"]["calendar_partial"] is True, out["chart"]["calendar"]
    assert bar.get("dates_incomplete") is True and "reported_reset" not in bar, bar
    assert out["summary"]["history"]["truncated"] is False
    plugin.persist_sweep(store, payload([readout("reported", N - 60, None, N + 9 * H, "rollout")], PROFILES,
                                        harnesses=(HARNESS,)), "", N - 60)
    out = widget_reserve(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, name_accounts=True)
    assert dates(out) == [N + 9 * H], out["chart"]["calendar"]


def test_a_cap_removes_a_whole_window_so_no_peer_outlives_its_refutation(tmp_path, monkeypatch):
    """cli ended the cycle; app then repeated its older +72 h. A cap that must remove one mark removes that window's two
    (not the other account's newer one), and the +72 h does not come back."""
    store = _store_with(tmp_path, [(N - 3 * H, [readout("reported", N - 3 * H, .5, N + 72 * H)]),
                                   (N - 2 * H, [readout("reported", N - 2 * H, None, N - 2 * H + 60, "cli")]),
                                   (N - H, [readout("reported", N - 3 * H, None, N + 72 * H)]),
                                   (N - 1800, [readout("active", N - 1800, .4, N + 60 * H)])])
    omitted = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    assert dates(plugin.reserve_view(quota_history.HistoryStore(tmp_path), omitted, N, N, harness=HARNESS,
                                     horizon="7d", name_accounts=True)) == []
    monkeypatch.setattr(quota_history, "MAX_DATE_MARKS", 2)
    store._sweeps_until_prune = 0
    plugin.persist_sweep(store, payload([], PROFILES, harnesses=(HARNESS,)), "", N - 900)
    assert [v[1] for v in marks(tmp_path).values()] == [N + 60 * H], "the other account's mark stays"
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), omitted, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    assert dates(out) == [] and out["chart"]["calendar_partial"] is True, out["chart"]["calendar"]


def test_the_look_never_pulls_more_rows_than_its_budget(tmp_path):
    store = quota_history.HistoryStore(tmp_path)
    for k, ratio in enumerate((.55, .6, .65)):
        _old_writer(store, [readout("reported", N - 3 * H + k * 600, ratio, None)], N - 3 * H + k * 600)
    salt = store.read(lambda s: {}, N).salt
    subject, series = qs.pseudo_id(salt, HARNESS, "reported"), next(iter(marks_free_series(tmp_path)))
    conn = store._connect(create=False)
    try:
        scan = {"budget": 1}
        first, found, cut = quota_history.HistoryStore._source_runs(conn, subject, series, "app", None, N, False, scan)
        assert first is None and found is None and scan["budget"] == 0, "one row read, no more"
        assert cut == pytest.approx(N - 3 * H + 1200), "the window is unknown up to the one row it saw"
        scan = {"budget": 0}
        _first, _found, cut = quota_history.HistoryStore._source_runs(conn, subject, series, "app", None, N, False, scan)
        assert cut == N and scan["budget"] == 0, "nothing left to read: unknown up to the watermark"
    finally:
        conn.close()


NODE_ASSUMED = r"""
const click = (env, key) => byFocus(env.root, key).listeners.click[0]({ stopPropagation() {} });
(async () => {
  const view = JSON.parse(require('fs').readFileSync(process.env.ASSUMED_FIXTURE, 'utf8'));
  const group = view.reserve.summary.groups[0];
  const key = 'bar:' + group.key + ':codex:reported';
  const env = await boot(view);
  await settle();
  if (byFocus(env.root, key).getAttribute('aria-pressed') !== 'true') click(env, key);
  await settle();
  const card = classes(env.root, 'q-card').map((n) => n.textContent).join(' | ');
  // The card states the reported fact, and the forecast's refill only as its assumption.
  assert.match(card, /reported reset .*the forecast assumes a refill/, card);
  assert.doesNotMatch(card, /Resets in/, card);
  assert.match(byFocus(env.root, key).getAttribute('aria-label'), /the forecast assumes a refill/);
  // The ladder lists the reported date as a date (no amount), not the assumed refill as a reported step.
  const steps = classes(env.root, 'q-step');
  const mine = steps.filter((n) => /reported/.test(n.getAttribute('aria-label')));
  assert.ok(mine.length === 1 && mine[0].className.split(' ').includes('cal'), mine.map((n) => n.getAttribute('aria-label')).join(' | '));
  // The plot's reset marks are the forecast's: never called reported while one of them is an assumption.
  if (byFocus(env.root, 'scenario:no_new_use').getAttribute('aria-pressed') !== 'true') click(env, 'scenario:no_new_use');
  await settle();
  const legend = classes(env.root, 'calm-legend').map((n) => n.textContent).join(' | ');
  assert.match(legend, /reset in the forecast/, legend);
  assert.doesNotMatch(legend, /reported reset(?! · not counted)/, legend);   // the calendar's own legend item stays
  env.disposeHooks[0]();
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exitCode = 1; });
"""


def test_node_a_corrected_date_is_reported_and_the_forecasts_refill_is_its_assumption(tmp_path):
    node = _node()
    assert node is not None, "a Node runtime is required for widget tests"
    view = plugin.build_view(payload([readout("active", N, .4, N + 60 * H), readout("reported", N - 1800, .3, N + 72 * H)],
                                     PROFILES, harnesses=(HARNESS,)), "")
    view["reserve"] = _replayed(tmp_path / "c", N + 6 * H)
    fixture = tmp_path / "view.json"
    fixture.write_text(json.dumps(view), encoding="utf-8")
    harness = test_quotas.NODE_WIDGET_MATRIX.split("(async () => {")[0]
    result = subprocess.run([str(node), "-e", "Date.now = () => %d;\n" % int(N * 1000) + harness + NODE_ASSUMED],
                            cwd=Path(__file__).parent,
                            env={**os.environ, "WIDGET_PATH": str(Path(os.environ.get(
                                "QUOTAS_REVIEW_WIDGET_PATH", Path(__file__).with_name("widget.js")))),
                                 "ASSUMED_FIXTURE": str(fixture)},
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr



# ---------------------------------------------------------------------------
# 0.14.1 review 5: the newest observation's date; a factual next reset; delivery; legacy corrections; unknown stays said.

def test_agreeing_sources_a_fraction_apart_keep_the_counted_reset(tmp_path):
    """Two fresh sources of one account agree on the reset 0.6 s apart, the newer observation with the later instant (the
    reading the numbers count): no assumption, no calendar date, the reset counted once."""
    rows = [readout("reported", N - 30, .3, N + 25 * H + .6, "rollout"), readout("reported", N - 200, .3, N + 25 * H, "app")]
    now = payload([readout("active", N, .4, N + 60 * H)] + rows, PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    bar = _bar(out, "reported")
    assert bar["state"] == "current" and "reset_assumed" not in bar and "reported_reset" not in bar, bar
    assert dates(out) == [] and out["chart"]["assumed_resets"] == 0
    assert [(r["counted"], r["reported"]) for r in out["chart"]["reported_resets"]
            if r["iso"] == qs.iso_exact(N + 25 * H + .6)] == [(1, 0)]


def test_a_last_known_share_whose_reset_a_newer_report_ended_has_no_confirmed_time(tmp_path):
    store = _store_with(tmp_path, [(N - 2 * H, [readout("reported", N - 2 * H, .6, N + 72 * H)]),
                                   (N - H, [readout("reported", N - H, None, N - H + 60, "cli")])])
    omitted = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    bar = _bar(plugin.reserve_view(store, omitted, N, N, harness=HARNESS, horizon="7d", name_accounts=True), "reported")
    assert bar["state"] == "last_known" and "reported_reset" not in bar and bar["reset_assumed"] is True, bar


def test_a_cut_look_with_no_date_keeps_the_current_share_s_date_unknown(tmp_path):
    """A file 0.14.0 wrote: one dated run, then 33 without a date. The share read now (50%, no date) is counted; its date
    is unknown (the look stopped short of the dated run), never "no reset reported"."""
    store = quota_history.HistoryStore(tmp_path)
    _old_writer(store, [readout("reported", N - 5 * H, .2, N + 72 * H)], N - 5 * H)
    for k in range(33):
        _old_writer(store, [readout("reported", N - 3 * H + k * 120, .3 + k / 1000, None)], N - 3 * H + k * 120)
    now = payload([readout("active", N, .4, N + 60 * H), readout("reported", N - 15, .5, None)], PROFILES,
                  harnesses=(HARNESS,))
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), now, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    bar = _bar(out, "reported")
    assert bar["state"] == "current" and bar["left"] == pytest.approx(.5) and bar.get("dates_incomplete") is True, bar
    assert out["chart"]["calendar_partial"] is True


def test_the_next_reported_reset_is_the_resolved_date_and_the_refill_stays_the_forecast_s(tmp_path):
    """A 70%/+72 h reading, then a 60 s later date from the same source: the summary's next reported reset is the later
    date; the forecast's first refill and its amount stay the reading's own, said as the forecast's."""
    t1, t2 = N - 1800, N - 900
    store = _store_with(tmp_path, [(t1, [readout("reported", t1, .3, N + 72 * H)]),
                                   (t2, [readout("reported", t2, None, N + 72 * H + 60)])])
    now = payload([readout("reported", t1, .3, N + 72 * H)], PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(store, now, N, N, harness=HARNESS, horizon="7d", name_accounts=True)
    group = out["summary"]["groups"][0]
    assert group["next_reset"]["at"] == qs.iso_exact(N + 72 * H) and group["next_reset_returns"] == pytest.approx(.3)
    assert group["next_reported"] == {"at": qs.iso_exact(N + 72 * H + 60), "accounts": 1}
    text = qs._headline(group, {})
    assert "next reported reset " + qs.iso_exact(N + 72 * H + 60) in text
    assert "the forecast's first refill " + qs.iso_exact(N + 72 * H) in text


@pytest.mark.parametrize("read_at, fact", [(N - 2, N + 6 * H), (N, N + 72 * H)], ids=["read_before_the_sweep", "read_after"])
def test_this_answer_is_delivered_when_it_was_read(tmp_path, read_at, fact):
    """The answer read at N-2 says +72 h for observation T1; at N-1 the collector stored that moment's correction (+6 h):
    the later delivery speaks. Read after the sweep, the answer is the newer delivery."""
    store = _store_with(tmp_path, [(N - 1, [readout("reported", T, None, N + 6 * H)])])
    now = payload([readout("active", N, .4, N + 60 * H), readout("reported", T, .3, N + 72 * H)], PROFILES,
                  harnesses=(HARNESS,))
    out = plugin.reserve_view(store, now, read_at, N, harness=HARNESS, horizon="7d", name_accounts=True)
    bar = _bar(out, "reported")
    assert ([qs.parse_instant(bar["reported_reset"])] if bar.get("reported_reset") else [N + 72 * H]) == [fact], bar
    assert bar.get("reset_assumed", False) is (fact != N + 72 * H)


@pytest.mark.parametrize("undated_after", [False, True], ids=["first_dated", "undated_newer"])
def test_an_old_writer_s_replay_a_microsecond_older_does_not_outrank_the_newer_observation(tmp_path, undated_after):
    """0.14.0 admitted a replay one microsecond older (+72 h) after the newer observation (+6 h) as a correction."""
    store = quota_history.HistoryStore(tmp_path)
    t = N - 3 * H
    _old_writer(store, [readout("reported", t, .3, N + 6 * H)], t)
    _old_writer(store, [readout("reported", t - 0.000001, .35, N + 72 * H)], t + 120)
    if undated_after:
        _old_writer(store, [readout("reported", t + 600, .4, None)], t + 600)
    omitted = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), omitted, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    assert dates(out) == [N + 6 * H], out["chart"]["calendar"]


def test_an_old_writer_s_one_sweep_contradiction_is_no_date(tmp_path):
    store = quota_history.HistoryStore(tmp_path)
    _old_writer(store, [readout("reported", T, .3, N + 6 * H), readout("reported", T, .3, N + 72 * H)], T)
    omitted = payload([readout("active", N, .4, N + 60 * H)], PROFILES, harnesses=(HARNESS,))
    out = plugin.reserve_view(quota_history.HistoryStore(tmp_path), omitted, N, N, harness=HARNESS, horizon="7d",
                              name_accounts=True)
    assert dates(out) == [] and _bar(out, "reported").get("reset_conflict") is True
