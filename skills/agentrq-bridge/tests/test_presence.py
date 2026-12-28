import importlib.util
import io
import json
from pathlib import Path
import pickle
import sys
import urllib.error
import urllib.request
from urllib.response import addinfourl

import pytest

spec = importlib.util.spec_from_file_location("agentrq_presence", Path(__file__).resolve().parents[1] / "presence.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.fixture
def host_wire(monkeypatch):
    """Run urllib's real proxy, redirect and error handling with no sockets."""
    calls, replies = [], []

    def send(handler, request):
        calls.append(request)
        code, payload, headers = replies.pop(0)
        response = addinfourl(io.BytesIO(json.dumps(payload).encode()), headers, request.full_url, code)
        response.msg = "synthetic"
        return response

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": "http://proxy.invalid:8080"})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", send)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", send)
    return calls, replies


@pytest.mark.parametrize("current", [True, False])
def test_host_token_stays_in_direct_request_headers(tmp_path, monkeypatch, host_wire, capsys, current):
    calls, replies = host_wire
    env = {"SKILL_TOKEN": "synthetic-legacy", "OUROBOROS_HOST_SERVICE_PORT": "8770"}
    if current:
        env.update(HOST_SERVICE_URL="http://localhost:8780/", HOST_SERVICE_TOKEN="synthetic-current")
    monkeypatch.setattr("os.environ", env)
    monkeypatch.setattr("signal.signal", lambda *args: None)
    monkeypatch.setitem(sys.modules, "presence", module)
    listener_spec = importlib.util.spec_from_file_location("listener", Path(spec.origin).with_name("listener.py"))
    listener = importlib.util.module_from_spec(listener_spec)
    listener_spec.loader.exec_module(listener)
    token = listener.SKILL_TOKEN
    inbox = module.PresenceInbox(tmp_path, listener.HOST_BASE, token, lambda task, text: {"ok": True})
    raw = "synthetic-current" if current else "synthetic-legacy"
    assert raw not in str(token) + repr(token) + f"{token:>30}" + repr(vars(inbox))
    for encode in (json.dumps, pickle.dumps):
        with pytest.raises(TypeError):
            encode(token)
    replies.extend([
        (200, {"ok": True}, {}),
        (429, {"ok": False, "disposition": "retry"}, {}),
        (200, {"status": "pending", "turn_ref": "turn"}, {}),
        (200, {"status": "completed", "outcome": "message", "text": "answer"}, {}),
        (200, {"state": "active"}, {}),
    ])
    path = inbox.enqueue(module.provider_event({"taskId": "task"}, "https://workspace.example"))
    inbox.process(path)
    assert json.loads(path.read_text())["error"] == "retry"
    inbox.process(path)
    assert json.loads(path.read_text())["state"] == "completed" and len(calls) == 5
    for request in calls:
        assert request.host == ("127.0.0.1:8780" if current else "127.0.0.1:8770")
        assert request.get_header("X-skill-token") == raw and request.timeout == 30
        assert raw not in request.full_url + str(request.data)
    assert raw not in path.read_text() + str(capsys.readouterr())


def test_host_refuses_redirects_even_with_a_disposition(tmp_path, host_wire):
    calls, replies = host_wire
    inbox = module.PresenceInbox(tmp_path, "http://[::1]:8767", "synthetic-token", None)
    for location in ("/other", "http://other.invalid/"):
        replies.append((302, {"disposition": "retry"}, {"location": location}))
        with pytest.raises(urllib.error.HTTPError) as error:
            inbox._request("GET", "/identity")
        assert error.value.code == 302
    assert [req.full_url for req in calls] == ["http://[::1]:8767/identity"] * 2


def test_host_checks_origin_before_revealing_token(tmp_path, monkeypatch, host_wire):
    monkeypatch.setattr(module.HostToken, "use_in_request", lambda self: pytest.fail("unexpected header"))
    for origin in ("http://other.invalid:8767", "http://user@127.0.0.1:8767", "https://127.0.0.1:8767",
                   "http://127.0.0.1", "http://127.0.0.1:0", "http://127.0.0.1:65536",
                   "http://127.0.0.1:8767/api", "http://127.0.0.1:8767?x", "http://127.0.0.1:8767#y"):
        with pytest.raises(ValueError):
            module.PresenceInbox(tmp_path, origin, "synthetic-token", None)._request("GET", "/identity")


def test_provider_facts_and_identity_preserve_full_notification():
    params = {"type": "message.created", "taskId": "task", "sender": "human", "text": "/panic " + "x" * 600}
    event = module.provider_event(params, "https://user:secret@workspace.example/mcp?token=secret")
    assert event["account_id"] == "https://workspace.example/mcp"
    assert event["facts"] == ["any_message", "direct_message"]
    assert event["text"] == params["text"] and event["message"] == params
    assert module.provider_event(params, "https://workspace.example/mcp")["source_event_id"] == event["source_event_id"]
    different = module.provider_event({**params, "text": params["text"] + "z"}, "https://workspace.example/mcp")
    assert different["source_event_id"] != event["source_event_id"]
    assert module.provider_event({"type": "status.updated", "taskId": "task"}, "https://workspace.example")["facts"] == []
    assert module.provider_event({"type": "task.created", "assignee": "agent"}, "https://workspace.example")["facts"] == ["direct_message"]


@pytest.mark.parametrize("state", ["silent", "paused"])
def test_held_reply_survives_restart_and_active_delivers_once(tmp_path, state):
    sent, calls = [], []
    event = module.provider_event({"type": "message.created", "taskId": "task", "sender": "human", "text": "hello"}, "https://workspace.example")
    inbox = module.PresenceInbox(tmp_path, "http://127.0.0.1:8767", "token", lambda task, text: sent.append((task, text)) or {"ok": True})
    path = inbox.enqueue(event)
    assert inbox.enqueue(event) == path
    place_state = [state]
    def request(method, route, payload=None):
        calls.append((method, route, payload))
        if route.startswith("/presence/place?"):
            return {"state": place_state[0], "label": "AgentRQ"}
        if route == "/identity":  # a Host without continuation version 2: the request bytes stay
            return {"ok": True, "presence_continuation_version": 1}
        assert route == "/presence/turn" and payload == {"event": event}
        return {"status": "completed", "outcome": "message", "text": "answer", "turn_ref": "turn"}
    inbox._request = request
    inbox.process(path)
    held = json.loads(path.read_text())
    assert held["state"] == "held" and held["error"].startswith("Held:") and not sent
    fresh = module.PresenceInbox(tmp_path, inbox.base, "token", inbox.reply)
    fresh._request = request
    place_state[0] = "active"
    fresh.process(path)
    fresh.process(path)
    assert sent == [("task", "answer")]
    assert len([call for call in calls if call[0] == "POST"]) == 1
    assert json.loads(path.read_text())["state"] == "completed"


PLACE_POLICY_WORDS = ("Held: Ouroboros did not answer whether this place allows sending. "
                      "Nothing was sent yet; it retries by itself and no approval is needed.")
ACCESS_REFUSED_WORDS = ("Held: Ouroboros refused this skill's request, so nothing was sent; "
                        "check the skill's access in Skills.")


@pytest.mark.parametrize("answer,words", [
    ({"state": "silent", "label": "Team board"}, "Held: Team board is silent"),
    ({"state": "paused"}, "Held: AgentRQ is paused"),
    ({"ok": False, "error": "disk", "code": "places_unavailable", "disposition": "retry"}, PLACE_POLICY_WORDS),
    # The Host's 403 carries a diagnostic, not words for a person; only the owner can lift it in Skills.
    ({"ok": False, "error": "skill 'agentrq-bridge' lacks grant 'presence'", "code": "presence_auth_blocked",
      "disposition": "blocked"}, ACCESS_REFUSED_WORDS),
    ({"ok": True}, PLACE_POLICY_WORDS),  # an answer that names no state says nothing about sending
    ({"ok": False, "error": "Connect this place in Consciousness > Places.", "code": "place_not_connected",
      "disposition": "blocked"}, "Held: Connect this place in Consciousness > Places."),
])
def test_a_hold_says_what_the_host_answered_and_retries_by_itself(tmp_path, answer, words):
    sent = []
    event = module.provider_event({"type": "message.created", "taskId": "task", "sender": "human", "text": "hello"}, "https://workspace.example")
    inbox = module.PresenceInbox(tmp_path, "http://127.0.0.1:8767", "token", lambda task, text: sent.append((task, text)) or {"ok": True})
    path = inbox.enqueue(event)
    place = [answer]
    def request(method, route, payload=None):
        if route.startswith("/presence/place?"):
            return place[0]
        if route == "/identity":
            return {"ok": True, "presence_continuation_version": 1}
        return {"status": "completed", "outcome": "message", "text": "answer", "turn_ref": "turn"}
    inbox._request = request
    inbox.process(path)
    held = json.loads(path.read_text())
    assert held["state"] == "held" and held["error"] == words and not sent
    place[0] = {"state": "active"}
    inbox.observe_pending()  # the listener's own pass, not a person's action
    assert sent == [("task", "answer")] and json.loads(path.read_text())["state"] == "completed"


def test_retained_and_deferred_work_keep_original_references(tmp_path):
    inbox = module.PresenceInbox(tmp_path, "http://127.0.0.1:8767", "token", lambda *args: pytest.fail("silent outcome"))
    path = inbox.enqueue(module.provider_event({"type": "task.created", "taskId": "task", "assignee": "agent"}, "https://workspace.example"))
    replies = iter([
        {"ok": False, "disposition": "retained", "turn_ref": "turn/1"},
        {"status": "unresolved", "turn_ref": "turn/1", "child_work_ref": "child/2"},
        {"status": "completed", "outcome": "silent"},
        {"status": "completed", "outcome": "silent"},
    ])
    routes = []
    def request(method, route, payload=None):
        if route == "/identity":
            return {"ok": True, "presence_continuation_version": 1}
        routes.append(route)
        return next(replies)
    inbox._request = request
    for _ in range(3):
        inbox.process(path)
    # The original turn keeps being read beside the child it named, each until its own end.
    assert routes == ["/presence/turn", "/presence/work/turn%2F1", "/presence/work/turn%2F1", "/presence/work/child%2F2"]
    assert json.loads(path.read_text())["state"] == "completed"


def test_ambiguous_reply_is_not_replayed(tmp_path):
    sent = []
    def reply(*args):
        sent.append(args)
        raise TimeoutError("response lost")
    inbox = module.PresenceInbox(tmp_path, "http://127.0.0.1:8767", "token", reply)
    path = inbox.enqueue(module.provider_event({"taskId": "task", "text": "hello"}, "https://workspace.example"))
    inbox._request = lambda method, route, payload=None: {"state": "active"} if route.startswith("/presence/place?") else {
        "ok": True} if route == "/identity" else {"status": "completed", "outcome": "message", "text": "answer"}
    inbox.process(path)
    inbox.process(path)
    assert len(sent) == 1 and json.loads(path.read_text())["state"] == "uncertain"
