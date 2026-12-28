"""Both Host Service calls dial loopback directly, refuse a redirect and never show the token.

urllib and http.client run for real. Only `HTTPConnection.connect` is replaced, so a test sees the
address that would be dialled and the bytes that would be sent.
"""
from __future__ import annotations

import copy
import http.client
import importlib
import importlib.util
import io
import json
import logging
import pickle
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import anime_studio.host_bridge as host_bridge
import anime_studio.host_service as host_service

SKILL_DIR = Path(__file__).resolve().parent.parent
TOKEN = "synthetic-skill-token"
BAD_URL = "HOST_SERVICE_URL is not a loopback HTTP origin"


@pytest.fixture
def host(tmp_path, monkeypatch, caplog):
    """A companion's environment that also names a proxy, and a Host Service with one scripted answer."""
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    for name in ("no_proxy", "NO_PROXY", "HOST_SERVICE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOST_SERVICE_TOKEN", TOKEN)
    monkeypatch.setenv("OUROBOROS_SKILL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(host_bridge, "_attempted_job_ids", set())
    importlib.reload(host_service)  # its opener is built at import: build it with the proxy already set
    caplog.set_level(logging.INFO)
    service = SimpleNamespace(answer=b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", dialled=[], sent=[])

    def connect(connection):
        wire = bytearray()
        service.dialled.append((connection.host, connection.port))
        service.sent.append(wire)
        connection.sock = SimpleNamespace(
            sendall=wire.extend, makefile=lambda *_a, **_k: io.BytesIO(service.answer), close=lambda: None)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    return service


def _worker():
    """The companion module loaded by file path, outside the package, as the host starts it."""
    spec = importlib.util.spec_from_file_location("anime_worker_host_calls", SKILL_DIR / "scripts" / "anime_worker.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    return worker


def _finish_with_error(worker):
    """What the worker does with a failed job: save it, relay progress, ask for attention."""
    job = worker.Job(job_id="job1")
    job.progress.status = worker.JobStatus.ERROR
    worker._on_progress(job)
    worker._request_agent_attention(job)


def test_both_calls_dial_loopback_and_the_token_stays_in_their_headers(host, caplog, tmp_path):
    _finish_with_error(_worker())
    assert host.dialled == [("127.0.0.1", 8767)] * 2
    (relay, relayed), (inject, injected) = (bytes(wire).decode().split("\r\n\r\n") for wire in host.sent)
    assert relay.startswith("POST /ui/ws-message HTTP/1.1\r\n") and inject.startswith("POST /chat/inject HTTP/1.1\r\n")
    assert all(f"X-Skill-Token: {TOKEN}" in head.split("\r\n") for head in (relay, inject))
    assert json.loads(relayed)["message_type"] == "studio_progress" and json.loads(relayed)["data"]["job_id"] == "job1"
    assert json.loads(injected).items() >= {"chat_id": 0, "sender_label": "anime_studio"}.items()
    assert "{'ok': True, 'status': 200, 'error': ''}" in caplog.text
    saved = "".join(path.read_text(encoding="utf-8") for path in tmp_path.rglob("*") if path.is_file())
    assert "job1" in saved and TOKEN not in saved + relayed + injected + caplog.text


def test_a_redirect_is_a_refusal_and_is_not_followed(host, caplog):
    host.answer = b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9/next\r\nContent-Length: 0\r\n\r\n"
    worker = _worker()
    _finish_with_error(worker)
    assert host.dialled == [("127.0.0.1", 8767)] * 2
    assert worker._ws_relay_failures == 1 and "{'ok': False, 'status': 302," in caplog.text


@pytest.mark.parametrize("url, address", [
    ("http://127.0.0.1:4321/", ("127.0.0.1", 4321)),
    ("http://localhost:4321", ("127.0.0.1", 4321)),
    ("http://[::1]:4321", ("::1", 4321)),
])
def test_loopback_addresses_are_accepted(host, monkeypatch, url, address):
    monkeypatch.setenv("HOST_SERVICE_URL", url)
    assert host_bridge.request_agent_attention("job1", {})["ok"] and host.dialled == [address]


@pytest.mark.parametrize("name, value, reason", [
    ("HOST_SERVICE_URL", "https://127.0.0.1:8767", BAD_URL),
    ("HOST_SERVICE_URL", "file://localhost/tmp", BAD_URL),
    ("HOST_SERVICE_URL", "http://10.0.0.5:8767", BAD_URL),
    ("HOST_SERVICE_URL", "http://127.0.0.1.host.invalid:8767", BAD_URL),
    ("HOST_SERVICE_URL", "http://127.0.0.1@host.invalid:8767", BAD_URL),
    ("HOST_SERVICE_URL", "http://someone@127.0.0.1:8767", BAD_URL),
    ("HOST_SERVICE_URL", "http://127.0.0.1:8767/api", BAD_URL),
    ("HOST_SERVICE_URL", "http://127.0.0.1:8767?next=1", BAD_URL),
    ("HOST_SERVICE_TOKEN", "", "empty HOST_SERVICE_TOKEN"),
    ("HOST_SERVICE_TOKEN", f"{TOKEN}\nsecond line", "HOST_SERVICE_TOKEN cannot be sent as a header"),
])
def test_a_bad_address_or_token_is_refused_before_a_connection(host, monkeypatch, caplog, name, value, reason):
    monkeypatch.setenv(name, value)
    worker = _worker()
    worker._post_ws("studio_progress", {})
    refusal = {"ok": False, "status": None, "error": f"refused: {reason}"}
    # The second answer is the same: a refusal leaves the job's one attempt unused.
    assert [host_bridge.request_agent_attention("job1", {}) for _ in range(2)] == [refusal, refusal]
    assert host.dialled == [] and worker._ws_relay_failures == 0 and TOKEN not in caplog.text


def test_the_token_object_has_no_readable_form():
    token = host_service.SkillToken(TOKEN)
    assert token.use_in_request() == TOKEN
    assert {str(token), repr(token), f"{token}", "%s" % token, repr([token])[1:-1]} == {"<SkillToken redacted>"}
    for reveal in (pickle.dumps, copy.copy, copy.deepcopy, json.dumps, vars):
        with pytest.raises(TypeError) as refused:
            reveal(token)
        assert TOKEN not in str(refused.value)


def test_worker_and_bridge_load_from_the_skill_directory_too(host):
    code = "import runpy, host_bridge; runpy.run_path('scripts/anime_worker.py')"  # not as __main__: no loop starts
    subprocess.run([sys.executable, "-c", code], cwd=SKILL_DIR, check=True, timeout=60)
