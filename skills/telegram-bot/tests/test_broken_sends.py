"""A request that broke off while it was being sent is made again; one whose answer was lost never is (0.21.1).

Real connections to a server on this machine that ends each of them at a chosen point and says whether it had the whole
request by then. The rule stands on two facts of the running system: what urllib wraps in URLError never was a whole
request at the server, and what comes unwrapped may have been one.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import queue
import random
import select
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time

import pytest

from telegram_bot import api
from telegram_bot.api import TelegramClient
from telegram_bot.runtime import TelegramTransportRuntime

from test_runtime import Logger
from test_unknown_outcomes import CHAT, Host, _drain, _queue, _reports, _tools

BIG = 16 * 1024 * 1024  # more than both ends' buffers hold, so its writes wait for the server to read


class Server:
    """Telegram's side of the wire. Each connection ends as the next entry of ``plan`` says:

    ``hello`` is reset during the TLS handshake, ``half`` while the request is still being written, ``any`` at a random
    moment; ``whole`` is reset and ``closed`` closed in order once the whole request came, both without an answer;
    ``answer`` gets Telegram's yes. ``seen`` has one entry per connection: the method of its request if that came whole,
    else ``""``.
    """

    def __init__(self, certificate=None):
        self.plan, self.seen, self.whole = queue.Queue(), queue.Queue(), []
        self.tls = None
        if certificate:
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.tls.load_cert_chain(*certificate)
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.url = f"http{'s' if certificate else ''}://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return  # the test is over
            data = b""
            try:
                connection.settimeout(10)
                data = self._end(connection, self.plan.get(timeout=10))
            except OSError:
                pass  # the client was gone first
            finally:
                method = self._method(data)
                self.whole += [method] if method else []
                self.seen.put(method)

    def _end(self, connection, ending):
        if ending == "hello":
            connection.recv(1)
            self._reset(connection)
            return b""
        if self.tls:
            connection = self.tls.wrap_socket(connection, server_side=True)
        data, until = b"", time.monotonic() + (random.random() * 0.003 if ending == "any" else 10)
        while not self._method(data) and (ending != "half" or not data):
            waiting = self.tls and connection.pending()
            if not waiting and not select.select([connection], [], [], max(0.0, until - time.monotonic()))[0]:
                break
            piece = connection.recv(1024 * 1024)
            if not piece:
                break
            data += piece
        if ending in ("answer", "closed"):
            if ending == "answer":
                body = json.dumps({"ok": True, "result": self._result(self._method(data))}).encode()
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            connection.close()
        else:
            self._reset(connection)
        return data

    @staticmethod
    def _reset(connection):
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        connection.close()

    @staticmethod
    def _method(data):
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        length = next((int(line.split(":")[1]) for line in lines if line.lower().startswith("content-length:")), None)
        return lines[0].split()[1].rsplit("/", 1)[1] if length is not None and len(body) >= length else ""

    @staticmethod
    def _result(method):
        if method == "getMe":
            return {"id": 9, "is_bot": True, "username": "presence_bot", "first_name": "Presence"}
        return {"message_id": 700, "date": 1_800_000_000, "chat": {"id": int(CHAT), "type": "supergroup", "title": "Lab"},
                **({"document": {"file_id": "sent"}} if method == "sendDocument" else {"text": "hello there"})}


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """Made here for 127.0.0.1, so the repository keeps no key."""
    folder = tmp_path_factory.mktemp("tls")
    names = str(folder / "cert.pem"), str(folder / "key.pem")
    if not shutil.which("openssl"):
        pytest.skip("openssl makes this test's certificate")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1", "-out", names[0], "-keyout", names[1]],
                   check=True, capture_output=True, timeout=60)
    return names


@pytest.fixture
def serve(request, monkeypatch):
    servers = []

    def start(scheme):
        certificate = request.getfixturevalue("certificate") if scheme == "https" else None
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        if certificate:
            monkeypatch.setenv("SSL_CERT_FILE", certificate[0])
        servers.append(Server(certificate))
        return servers[-1]

    yield start
    for server in servers:
        server.listener.close()


@pytest.fixture
def big(tmp_path):
    path = tmp_path / "work" / "big.pdf"
    path.parent.mkdir()
    with open(path, "wb") as handle:
        handle.truncate(BIG)  # sparse
    return path


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_what_broke_off_while_it_was_sent_never_was_a_whole_request(serve, big, scheme):
    server, transport = serve(scheme), api.UrllibTelegramTransport
    endings = ["half"] * 4 + ["whole", "closed"] * 10 + ["any"] * 100 + ["hello"] * (20 if scheme == "https" else 0)
    random.shuffle(endings)
    for number, ending in enumerate(endings):
        server.plan.put(ending)
        with pytest.raises(api.TelegramApiError) as raised:
            if ending == "half":
                transport._post_multipart(f"{server.url}/bot9:x/sendDocument", {"chat_id": CHAT}, "document", big, 10.0)
            else:
                transport._post_json(f"{server.url}/bot9:x/sendMessage", {"chat_id": CHAT, "text": "a" * 300 * number},
                                     10.0, bool(number % 2))
        whole, not_sent = bool(server.seen.get(timeout=10)), isinstance(raised.value, api.TelegramRequestNotSent)
        assert not (not_sent and whole), (ending, raised.value)  # it would arrive twice
        if ending != "any":
            assert (not_sent, whole) == ((True, False) if ending in ("half", "hello") else (False, True)), raised.value


def test_a_progress_that_fails_after_the_last_write_does_not_make_a_whole_request_a_broken_one(serve, tmp_path):
    class Progress:
        begin = wrote = ended = staticmethod(lambda *_args: None)
        check_active = staticmethod(lambda: None)

        @staticmethod
        def sent():
            raise OSError(28, "No space left on device")

    server, path = serve("http"), tmp_path / "a.pdf"
    path.write_bytes(b"small")
    server.plan.put("answer")
    answer = api.UrllibTelegramTransport._post_multipart_files(
        f"{server.url}/bot9:x/sendDocument", {"chat_id": CHAT}, [("document", path)], 10.0, Progress())
    assert answer["ok"] is True and server.seen.get(timeout=10) == "sendDocument"


def _runtime(tmp_path, monkeypatch, server, method, endings):
    """The connector against ``server``: its requests for ``method`` end as ``endings`` says, all others are answered."""
    opened = api._open_post

    def open_post(request, *, timeout):
        server.plan.put(endings.pop(0) if endings and request.full_url.endswith(f"/{method}") else "answer")
        return opened(request, timeout=timeout)

    monkeypatch.setattr(api, "_open_post", open_post)
    return TelegramTransportRuntime(state_dir=tmp_path, token_provider=lambda: "9:x", logger=Logger(), submitter=Host(),
                                    client_factory=lambda token: TelegramClient(token, api_server=server.url))


SENDS = [("message", "sendMessage", "https", "hello"), ("document", "sendDocument", "http", "half")]


@pytest.mark.parametrize("kind,method,scheme,ending", SENDS)
def test_a_send_that_broke_off_is_made_again_and_arrives_once(tmp_path, monkeypatch, serve, big, kind, method, scheme, ending):
    server = serve(scheme)
    delivery = _queue(_tools(tmp_path), tmp_path, kind, "once", **({"file_path": str(big)} if kind == "document" else {}))
    runtime = _runtime(tmp_path, monkeypatch, server, method, [ending] * 2)
    _drain(runtime)
    receipt = runtime.store.delivery_receipt(delivery)
    assert (receipt["state"], receipt["attempts"]) == ("delivered", 3), receipt
    assert server.whole.count(method) == 1


@pytest.mark.parametrize("kind,method,scheme,ending", SENDS)
def test_a_send_that_breaks_off_every_time_ends_failed_not_unknown(tmp_path, monkeypatch, serve, big, kind, method, scheme,
                                                                   ending):
    server = serve(scheme)
    delivery = _queue(_tools(tmp_path), tmp_path, kind, "once", **({"file_path": str(big)} if kind == "document" else {}))
    runtime = _runtime(tmp_path, monkeypatch, server, method, [ending] * 9)
    _drain(runtime)
    receipt = runtime.store.delivery_receipt(delivery)
    assert (receipt["state"], receipt["attempts"]) == ("failed", 5) and "URLError (" in receipt["error"], receipt
    assert _reports(runtime.store, delivery) == [("status", "failed")] and method not in server.whole


@pytest.mark.parametrize("ending", ["whole", "closed"])
@pytest.mark.parametrize("kind,method,scheme,_", SENDS)
def test_a_send_whose_answer_was_lost_is_never_made_again(tmp_path, monkeypatch, serve, kind, method, scheme, _, ending):
    server = serve(scheme)
    delivery = _queue(_tools(tmp_path), tmp_path, kind, "once")
    runtime = _runtime(tmp_path, monkeypatch, server, method, [ending])  # from then on Telegram would answer
    for _restart in range(3):
        _drain(runtime)
        runtime.store.release_own_leases()  # as a start does
    receipt = runtime.store.delivery_receipt(delivery)
    assert (receipt["state"], receipt["attempts"]) == ("uncertain", 1), receipt
    assert server.whole.count(method) == 1
