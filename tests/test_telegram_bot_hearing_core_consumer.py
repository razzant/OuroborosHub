"""telegram_stop_hearing and telegram_hear_again inside a real core's own turns (local opt-in; CI selects it).

    OUROBOROS_PRESENCE_CORE_ROOT=/path/to/ouroboros python -m pytest -q -rs tests/test_telegram_bot_hearing_core_consumer.py

Without that variable this is reported as skipped, never as passed. The skill is installed and loaded as in
test_telegram_bot_typing_core_consumer.py; core admits a private message, builds the turn and its facts of the speaker,
dispatches the calls through its place guard, and writes the line to Main through its own route. Skill-token
authentication, the focus allowance and the LLM safety check are stubbed; nothing leaves the machine.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CORE_ENV = "OUROBOROS_PRESENCE_CORE_ROOT"
BOT, ANN, BOB, OWNER, ELSEWHERE = "9", 41, 42, 77, 78  # the last: my human too, but confirmed for another bot only


@pytest.fixture(scope="module")
def facts(tmp_path_factory):
    core = os.environ.get(CORE_ENV, "").strip()
    if not core:
        pytest.skip(f"{CORE_ENV} is not set; no core dispatched telegram_stop_hearing")
    tmp_path = tmp_path_factory.mktemp("hearing-core")
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"),
        "OUROBOROS_APP_ROOT": str(tmp_path / "app"), "OUROBOROS_DATA_DIR": str(tmp_path / "data"),
        "OUROBOROS_SETTINGS_PATH": str(tmp_path / "data" / "settings.json"), "OUROBOROS_REPO_DIR": str(tmp_path / "repo"),
        "PYTHONPATH": str(Path(core).resolve()), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),  # never inside the core checkout
    }
    for name in ("home", "app", "data", "repo", "skills"):
        (tmp_path / name).mkdir(exist_ok=True)
    run = subprocess.run([sys.executable, __file__, str(tmp_path)], env=env, cwd=tmp_path,
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-6000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_the_turn_a_private_message_woke_can_stop_hearing_its_person_beside_a_silent_group(facts):
    assert facts["errors"] == {}
    # The Silent group holds a call that names no chat of this bot, and this one names its own.
    assert facts["without_the_bot"]["status"] == "blocked"
    assert facts["other"]["code"] == "other_address"
    assert (facts["stop"]["state"], facts["stop"]["chat_id"]) == ("applied", str(ANN))
    assert facts["kept"] == {"ann": 0, "bob": 1}


def test_work_that_grew_out_of_the_turn_and_my_human_are_refused(facts):
    assert facts["promoted"]["code"] == facts["delegated"]["code"] == "not_this_turn"
    assert facts["owner"]["code"] == "my_human"
    if facts["told"]:  # this core says whose account it is (speaker_owner_account); an older one can't
        assert facts["elsewhere"]["code"] == "my_human"
    else:
        assert facts["elsewhere"]["state"] == "applied"


def test_main_has_the_line_or_the_answer_says_that_it_has_not(facts):
    if not facts["takes_lines"]:  # an older core has no such line; the decision holds all the same
        assert facts["stop"]["line_in_main"].startswith("not written yet: ") and facts["main"] == []
        return
    assert facts["stop"]["line_in_main"] == "written"
    line, *others = facts["main"]
    assert len(others) == (not facts["told"])  # the second decision, where this core could not tell whose account it was
    assert line.startswith(f"Stopped hearing “Ann” (ID {ANN}) in the bot's private chat. Reason: Insults ")


def test_main_brings_the_person_back_and_a_strangers_turn_cannot(facts):
    assert facts["stranger_asks"]["code"] == facts["stranger_reads"]["code"] == "not_here"
    assert facts["back"]["state"] == "applied" and facts["back"]["not_received"] == 1
    assert facts["heard_again"] == 1


def _drive(root):
    import ast
    import asyncio
    import queue
    import types
    from urllib.parse import urlsplit

    import httpx

    sys.path.insert(0, str(ROOT / "tests"))
    from test_telegram_bot_typing_core_consumer import _install

    from ouroboros import dialogue_store, places as p, presence_admission, presence_context, safety
    from ouroboros.consciousness_authority import consciousness_origin_metadata
    from ouroboros.dialogue_provenance import presence_binding_authority_metadata, presence_root_carrier
    from ouroboros.extension_surface_names import extension_surface_name
    from ouroboros.gateway import host_service
    from ouroboros.presence_runner import run_presence_turn
    from ouroboros.skill_loader import find_skill
    from ouroboros.task_results import write_task_result
    from ouroboros.tools.registry import ToolContext, ToolRegistry
    from supervisor import message_bus

    safety.check_safety = lambda *_args, **_kwargs: (True, "")  # the LLM supervisor is not under test
    data, errors = _install(root)
    plugin = next(module for module in list(sys.modules.values()) if getattr(module, "_RUNTIME", None) is not None)
    runtime = plugin._RUNTIME
    package = type(runtime).__module__.rsplit(".", 1)[0]
    host_module = sys.modules[f"{package}.host"]

    everybody = p.connect_place(data, connector="telegram-bot", provider="telegram", account_id=BOT, wakes=["direct_message"])
    p.edit_place(data, everybody.place_id, "set_state", author="owner", state="active")
    p.edit_place(data, everybody.place_id, "confirm_owner_account", author="owner", platform_actor_id=str(OWNER))
    another = p.connect_place(data, connector="telegram-bot", provider="telegram", account_id="10")
    p.edit_place(data, another.place_id, "confirm_owner_account", author="owner", platform_actor_id=str(ELSEWHERE))
    group = p.connect_place(data, connector="telegram-bot", provider="telegram", account_id=BOT, conversation_id="-100500")
    p.edit_place(data, group.place_id, "set_state", author="owner", state="silent")
    presence_admission.focus_enabled = lambda _root: True
    presence_admission.focus_allowance = lambda _root: {"status": "available", "remaining_usd": 2, "settled_usd": 1}
    presence_context._own_work_section = lambda *_args: ""
    message_bus.DATA_DIR, message_bus.try_get_bridge = data, lambda: types.SimpleNamespace()

    installed = find_skill(data, "telegram-bot", repo_path=str(root / "skills"))

    async def authenticated(_ctx, raw_token, permission="", **_kwargs):
        assert raw_token  # the token core issued to this skill
        return "telegram-bot", {}
    host_service._authenticated = authenticated
    try:
        from ouroboros.gateway import host_project_notice
    except ImportError:
        host_project_notice = None
    else:
        host_project_notice._authenticated = authenticated
    # The line's own permission is read from the grant as it stands.
    host_service.HostServiceContext._assert_active_token = lambda *_args: installed

    registry = ToolRegistry(repo_dir=root / "repo", drive_root=data)
    commands, answers, started = queue.Queue(), queue.Queue(), queue.Queue()

    def context(metadata, task_id, contract=None, kind="presence"):
        return ToolContext(repo_dir=root / "repo", drive_root=data, task_id=task_id, task_metadata=metadata,
                           task_contract=contract or {}, current_task_type=kind)

    def parsed(result):
        for read in (json.loads, ast.literal_eval):
            try:
                value = read(result.text)
            except (ValueError, SyntaxError):
                continue
            if isinstance(value, dict):
                return value
        return {"status": result.status, "text": result.text}

    def run(ctx, name, args):
        return parsed(registry.copy_for(ctx).execute_result(extension_surface_name("telegram-bot", name), args))

    class Agent:
        def handle_task(self, task):
            ctx = context(dict(task["metadata"]), str(task["id"]), task.get("task_contract"))
            started.put(ctx)
            while (command := commands.get(timeout=120)) is not None:
                answers.put(run(ctx, *command))
            write_task_result(data, task["id"], "completed", metadata=task["metadata"], result="")
            return [{"type": "presence_result", "outcome": "silent", "text": "", "work_ref": ""}]

    def runner(**kwargs):
        return run_presence_turn(repo_dir=root / "repo", drive_root=data, agent_factory=lambda **_: Agent(), **kwargs)

    asgi = httpx.ASGITransport(app=host_service.create_host_service_app(data, presence_runner=runner))

    class HostTransport:
        async def request_json(self, method, url, *, headers, payload, timeout_sec):
            parts = urlsplit(url)
            async with httpx.AsyncClient(transport=asgi, base_url="http://host", timeout=60.0) as client:
                response = await client.request(method, parts.path + (f"?{parts.query}" if parts.query else ""),
                                                headers=headers, json=payload)
            if response.status_code >= 400:
                raise host_module.PresenceHostHTTPError(response.status_code, str(response.json().get("error")), response.json())
            return response.json()

    runtime.submitter.transport = HostTransport()

    def comes(number, sender):
        runtime._commit_raw_update({"update_id": number, "message": {
            "message_id": 10 + number, "date": 1_700_000_000 + number, "text": f"words {number}",
            "chat": {"id": sender, "type": "private"},
            "from": {"id": sender, "is_bot": False, "first_name": {ANN: "Ann", BOB: "Bob"}.get(sender, "Me")}}},
            account=BOT, username="presence_bot", download_limit=20 * 1024**2, group_only=False)
        return int(runtime.store.inbox_event(f"telegram:{BOT}:{number}") is not None)

    async def turn(number, sender):
        assert comes(number, sender)
        request = asyncio.create_task(runtime.process_one_inbox())
        return request, await asyncio.to_thread(started.get, True, 60)

    async def ask(name, **args):
        commands.put((name, args))
        while True:  # the runtime goes on meanwhile, as it does beside a real turn
            await runtime.process_one_delivery_report()
            try:
                return answers.get(timeout=0.05)
            except queue.Empty:
                continue

    async def scenario():
        await runtime.submitter.discover_delivery_support()
        out, own = {}, {"account_id": BOT, "chat_id": str(ANN)}
        request, ctx = await turn(1, ANN)
        meta = {**ctx.task_metadata, "task_id": ctx.task_id}
        out["promoted"] = await asyncio.to_thread(run, context(
            {**presence_root_carrier(meta), **consciousness_origin_metadata(meta, started_root=True)}, "later", kind="task"),
            "telegram_stop_hearing", {**own, "reason": "Insults"})
        out["delegated"] = await asyncio.to_thread(run, context(
            {**presence_binding_authority_metadata(meta), **consciousness_origin_metadata(meta)}, "child", kind="task"),
            "telegram_stop_hearing", {**own, "reason": "Insults"})
        out["without_the_bot"] = await ask("telegram_typing", chat_id=str(ANN))
        out["other"] = await ask("telegram_stop_hearing", account_id=BOT, chat_id=str(BOB), reason="Insults")
        out["stop"] = await ask("telegram_stop_hearing", **own, reason="Insults")
        commands.put(None)
        await request
        out["kept"] = {"ann": comes(2, ANN), "bob": 0}

        request, _ctx = await turn(3, BOB)
        out["kept"]["bob"] = 1
        out["stranger_asks"] = await ask("telegram_hear_again", **own)
        out["stranger_reads"] = await ask("telegram_not_heard")
        commands.put(None)
        await request
        request, _ctx = await turn(4, OWNER)
        out["owner"] = await ask("telegram_stop_hearing", account_id=BOT, chat_id=str(OWNER), reason="Insults")
        commands.put(None)
        await request
        out["back"] = await asyncio.to_thread(run, context({"source": "chat"}, "main", kind="task"), "telegram_hear_again", own)
        request, _ctx = await turn(5, ANN)  # and her new message wakes a turn again
        out["heard_again"] = 1
        commands.put(None)
        await request
        request, ctx = await turn(6, ELSEWHERE)
        out["told"] = "speaker_owner_account" in ctx.task_metadata
        out["elsewhere"] = await ask("telegram_stop_hearing", account_id=BOT, chat_id=str(ELSEWHERE), reason="Insults")
        commands.put(None)
        await request
        return out

    out = asyncio.run(scenario())
    rows = [found.row for found in dialogue_store.iter_rows(data, "chat")]
    return {**out, "errors": errors, "takes_lines": host_project_notice is not None, "main": [
        row["agent_note_text"] for row in rows
        if row.get("chat_id") == 1 and row.get("system_type") == "project_notice"]}


if __name__ == "__main__":
    print(json.dumps(_drive(Path(sys.argv[1])), ensure_ascii=False, default=str))
