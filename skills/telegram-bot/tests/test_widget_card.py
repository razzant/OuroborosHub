"""The Widgets card: a parseable widget.js, bridge-only requests and real status fields."""
import asyncio
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

from test_plugin import FakeApi
from telegram_bot.status_summary import card_summary, summarize, summarize_owner

SKILL = pathlib.Path(__file__).resolve().parents[1]
WIDGET = SKILL / "widget.js"
NODE = shutil.which("node") or os.environ.get("OUROBOROS_PLAYWRIGHT_NODE_SELECTED") or ""


def _registered(tmp_path):
    spec = importlib.util.spec_from_file_location("telegram_bot_widget_card_test", SKILL / "plugin.py",
                                                  submodule_search_locations=[str(SKILL)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    api = FakeApi(tmp_path)
    module.register(api)
    return module, api


@pytest.mark.skipif(not NODE or not pathlib.Path(NODE).exists(), reason="node is not installed")
def test_widget_parses():
    subprocess.run([NODE, "--check", str(WIDGET)], check=True)


def _project(*payloads):
    script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const end = src.lastIndexOf('    var kit = K.mount({');
if (end < 0) process.exit(1);
const project = vm.runInNewContext(src.slice(0, end) + 'groupForm = () => null; return toModel; })()');
process.stdout.write(JSON.stringify(JSON.parse(fs.readFileSync(0, 'utf8')).map(data => project(data, {}, {}))));
"""
    result = subprocess.run([NODE, "-e", script, str(WIDGET)], input=json.dumps(payloads), text=True,
                            capture_output=True, check=True)
    return json.loads(result.stdout)


EMPTY_QUEUES = dict.fromkeys(("inbox_waiting", "inbox_leased", "inbox_retained", "inbox_submitted", "inbox_failed",
                             "reactions_withheld", "outbox_waiting", "outbox_held", "outbox_leased", "outbox_delivered",
                             "outbox_failed", "outbox_uncertain"), 0)


def _with_owner(payload, owner):
    owner = {**owner, **summarize_owner(owner)}
    return {**payload, "owner_bot": owner, "card": card_summary(payload, owner)}


@pytest.mark.skipif(not NODE or not pathlib.Path(NODE).exists(), reason="node is not installed")
def test_owner_only_widget_keeps_separate_delivery_records_in_card_and_details():
    owner = {"runtime_state": "polling", "poll_result": "ok", "store": "none", "bot_label": "@personal"}
    clean = {**EMPTY_QUEUES, "link": "waiting_for_token", "runtime_state": "waiting_for_token",
             "connect": None, "connect_unavailable": "Bot token missing"}
    old = {**clean, "outbox_failed": 2, "outbox_waiting": 1, "outbox_uncertain": 3}
    alone, retained = _project(_with_owner(clean, owner), _with_owner(old, owner))
    assert alone["items"] == [] and alone["facts"] == [["Bot", "@personal"]]
    assert alone["details"]["groups"][-1]["rows"] == []
    assert retained["items"] == []  # old totals, not a new failure or a request to set a token
    summary = "1 waiting · 2 not delivered · 3 outcome unknown"
    assert ["Separate bot · Outgoing", summary] in retained["facts"]
    separate = retained["details"]["groups"][-1]
    assert separate["title"] == "A separate bot" and separate["rows"][1][:2] == ["Outgoing", summary]
    assert "2 not delivered" not in json.dumps(retained["details"]["groups"][0])


@pytest.mark.skipif(not NODE or not pathlib.Path(NODE).exists(), reason="node is not installed")
def test_widget_explains_sender_policy_attention_and_keeps_lane_counters_separate():
    clean = {**EMPTY_QUEUES, "link": "connected", "runtime_state": "polling", "poll_result": "ok",
             "host_checked": True, "places_version": 1, "reaction_context": "available", "recent_problems": {}}
    owner = {**EMPTY_QUEUES, "runtime_state": "polling", "poll_result": "ok", "store": "read",
             "senders_filtered": 4}
    filtered = {**clean, "sender_filter": "allowlist", "senders_filtered": 2}
    tokenless = {**filtered, "link": "waiting_for_token", "runtime_state": "waiting_for_token"}
    invalid = {**clean, "sender_filter": "invalid_list"}
    unreadable = {**tokenless, "sender_filter": "unreadable_file"}
    standalone, both, owner_led, invalid_ui, unreadable_ui, all_senders, legacy, owner_skips = _project(
        {**filtered, **summarize(filtered)}, _with_owner(filtered, owner),
        _with_owner(tokenless, owner), {**invalid, **summarize(invalid)}, _with_owner(unreadable, owner),
        {**clean, **summarize(clean), "sender_filter": "all", "senders_filtered": 0},
        {**clean, **summarize(clean)},
        _with_owner({**filtered, "senders_filtered": 0}, owner),
    )

    def rows(model, title):
        return {row[0]: row[1] for group in model["details"]["groups"] if group["title"] == title
                for row in group["rows"]}

    for active in (standalone, both, owner_led, owner_skips):
        assert active["items"] == []  # expected sender skips do not ask for attention
        assert "sender filter" in active["factsNote"] and active["factsNote"] != legacy["factsNote"]
    assert rows(standalone, "Queues")["Allowed senders"] == "Only listed people"
    assert rows(both, "Queues")["Skipped by sender filter"] == "2 from the stored inbox"
    assert rows(both, "Your own bot in groups")["Skipped by sender filter"] == "4 from the stored inbox"
    assert rows(owner_led, "Your own bot in groups")["Allowed senders"] == "Only listed people"
    assert rows(owner_led, "A separate bot")["Skipped by sender filter"] == "2 from the stored inbox"
    assert rows(owner_led, "Your own bot in groups")["Skipped by sender filter"] == "4 from the stored inbox"
    assert rows(all_senders, "Queues")["Allowed senders"] == "Everyone"
    assert rows(all_senders, "Queues")["Skipped by sender filter"] == "0 from the stored inbox"
    assert "Allowed senders" not in rows(legacy, "Queues") and "Skipped by sender filter" not in rows(legacy, "Queues")
    assert legacy["factsNote"] and legacy["factsNote"] == all_senders["factsNote"]
    for model, detail, actions in ((invalid_ui, "invalid_list", ("Save allowed senders",)),
                                   (unreadable_ui, "unreadable_file", ("settings.json", "backup"))):
        item = model["items"][0]
        assert (item["kind"], item["detail"], item["tone"]) == ("senders", detail, "warn")
        assert item["headline"].lower() in model["status"]["text"].lower()  # rendered as explanation only
        assert all(action in " ".join(item["lines"]) for action in actions)


def test_widget_follows_the_module_contract():
    source = WIDGET.read_text(encoding="utf-8")
    assert set(re.findall(r"['\"](/api/[^'\"]*)['\"]", source)) == {"/api/extensions/telegram-bot/"}
    assert "BASE + 'status'" in source and "BASE + 'settings/save'" in source
    assert "bridge.fetch" in source and "XMLHttpRequest" not in source and "WebSocket" not in source
    # onTheme, data-theme and __ouroWidgetOnDispose are the shared theme contract (tests/test_widget_theme_contracts.py).
    assert "html,body{margin:0;background:transparent}" in source
    assert "max_ticks" not in source and "refresh · showing" in source and "Try again" in source
    assert "ouro-widget-resize" not in source and "ResizeObserver" not in source
    assert "word-break:normal" in source and source.count("overflow-wrap:anywhere") == 1


def test_every_truthful_fact_of_the_old_card_is_kept():
    source = re.sub(r"'\s*\+\s*'", "", WIDGET.read_text(encoding="utf-8"))  # join split string literals
    for words in ("Telegram labels this account as a bot", "group coverage depends on privacy mode and admin",
                  "A bot cannot start a private chat with someone who never opened one",
                  "The Bot API cannot read earlier chat history", "separate Telegram participant connector",
                  "Management group ID", "Marks this room in event facts. Work instructions stay in the place notes; "
                  "no owner permissions are granted.", "Telegram offset", "Reactions in Host context"):
        assert words in source, words
    for field in ("inbox_waiting", "inbox_leased", "inbox_submitted", "inbox_failed", "outbox_waiting", "outbox_held",
                  "outbox_delivered", "outbox_failed", "outbox_uncertain", "telegram_offset", "bot_label",
                  "last_event_at", "last_delivery_at", "last_error", "reaction_context"):
        assert f"data.{field}" in source, field


KIT_BYTES = re.compile(rb"/\* transport-kit:begin.*?/\* transport-kit:end \*/", re.S)


def kit_blocks(path):
    """Every shared-kit block of a widget, as its raw bytes (no newline translation)."""
    return KIT_BYTES.findall(path.read_bytes())


def test_shared_kit_is_marked_once_and_matches_slack_when_both_are_present():
    ours = kit_blocks(WIDGET)
    assert len(ours) == 1
    # The two cards ship in separate PRs; a sibling file that exists must carry exactly one identical block.
    sibling = SKILL.parent / "slack-bridge" / "widget.js"
    if not sibling.exists():
        pytest.skip("slack-bridge's widget.js is not beside this skill")
    theirs = kit_blocks(sibling)
    assert len(theirs) == 1, "slack-bridge's widget.js must carry exactly one transport kit block"
    assert theirs[0] == ours[0]


def test_the_kit_comparison_reads_bytes_and_counts_blocks(tmp_path):
    block = kit_blocks(WIDGET)[0]
    crlf = tmp_path / "crlf.js"
    crlf.write_bytes(block.replace(b"\n", b"\r\n"))
    assert kit_blocks(crlf) != [block]  # a newline-translated copy is not the same bytes
    twice = tmp_path / "twice.js"
    twice.write_bytes(block + b"\n" + block)
    assert len(kit_blocks(twice)) == 2
    none = tmp_path / "none.js"
    none.write_bytes(b"(function () {})();")
    assert kit_blocks(none) == []


def test_every_status_field_the_card_reads_exists_on_the_route(tmp_path):
    module, api = _registered(tmp_path)
    try:
        payload = json.loads(asyncio.run(module._status_route(None)).body)
    finally:
        api.unload()
    read = set(re.findall(r"\bdata\.([a-z_]+)", WIDGET.read_text(encoding="utf-8")))
    # Present only in some states (plugin.py); owner_bot and card only while Ouroboros offers the owner's own bot.
    optional = {"identity", "connect_unavailable", "owner_bot", "card"}
    assert sorted(field for field in read - optional if field not in payload) == []


def _source():
    return re.sub(r"'\s*\+\s*'", "", WIDGET.read_text(encoding="utf-8"))  # join split string literals


def test_requests_go_only_through_the_bridge():
    source = WIDGET.read_text(encoding="utf-8")
    # No fallback to the frame's own fetch: without the bridge the card says so (and Save says why it failed).
    assert "window.fetch" not in source and "fetch(" not in source.replace("bridge.fetch", "")
    assert "The widget bridge is unavailable" in source
