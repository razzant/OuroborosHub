"""Mail a stopped companion was passing on: whose claims a starting mailbox worker may end."""
import asyncio
import contextlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from lib import store as store_module
from lib.store import EmailStore
from test_kept_connection import message, queue
from test_presence_v2_intake import FIRST, SECOND, Bridge, V2Host, _until, ack, heard, view
from test_transport import FakeClient, FakeIMAP


def rows(path, table):
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY id")]


def test_a_starting_worker_ends_the_claims_of_dead_processes_and_nothing_else(tmp_path, monkeypatch):
    store = EmailStore(tmp_path)
    # The third is this process's own PID: an earlier worker of this mailbox, or a companion of an earlier container.
    dead, running, earlier = 10**8 + 1, 10**8 + 2, os.getpid()
    for uid, pid in enumerate((dead, running, earlier, earlier), 1):
        store.ingest(message(uid))
        with monkeypatch.context() as patch:
            patch.setattr(os, "getpid", lambda: pid)
            item = store.claim_inbox()
        assert item.uid == uid
        store.set_host_reference(item.row_id, item.lease_token, f"continuing:{uid}")
    with contextlib.closing(sqlite3.connect(store.path)) as db, db:  # 0.11.1 names no process: its owner may still run
        db.execute("UPDATE inbox SET lease_token='0123abcd' WHERE uid=4")
    store.ingest(message(5))
    paused = store.claim_inbox(submitted=False)
    store.retry_inbox(paused.row_id, paused.lease_token, "Host is busy", 3600)
    queue(store, "claimed")
    queue(store, "leaving")
    store.claim_outbox()
    assert store.mark_sending(store.claim_outbox())
    inbox, outbox = rows(store.path, "inbox"), rows(store.path, "outbox")

    assert store.expire_dead_claims(gone=lambda pid: pid == dead) == 2

    # Only the time of two claims: event, order, attempts, references and files stay, and so does a pause.
    assert rows(store.path, "inbox") == [{**row, "lease_until": 0} if row["uid"] in (1, 3) else row for row in inbox]
    assert rows(store.path, "outbox") == outbox  # it may already have gone out
    assert [store.claim_inbox().uid, store.claim_inbox().uid, store.claim_inbox()] == [1, 3, None]


@contextlib.contextmanager
def held_by_another_process(root, *, runs):
    """A real process takes the next mail of this mailbox; then it ends, or it waits until this block closes its input."""
    script = ("import sys; sys.path.insert(0, sys.argv[1]); from lib.store import EmailStore; "
              "print(EmailStore(sys.argv[2]).claim_inbox().uid, flush=True); sys.stdin.read()")
    with subprocess.Popen([sys.executable, "-c", script, str(Path(__file__).resolve().parents[1]), str(root)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as holder:
        assert holder.stdout.readline().strip() == b"1"
        if not runs:
            holder.communicate(timeout=10)
        yield
        assert (holder.poll() is None) is runs


@contextlib.asynccontextmanager
async def mailbox(root, monkeypatch, host):
    monkeypatch.setenv("EMAIL_USER", "bot@example.org")
    bridge = Bridge(root, host, FakeClient(FakeIMAP(1800000000)))
    bridge.runtime.poll = lambda: 0
    try:
        yield bridge
    finally:
        await bridge.close()


@pytest.mark.parametrize("runs", [False, True], ids=["dead", "still-running"])
def test_new_mail_of_a_dead_process_is_passed_on_at_once_and_of_a_running_one_never(tmp_path, monkeypatch, runs):
    async def run():
        host = V2Host()
        host.turns[FIRST] = host.turns[SECOND] = lambda body: heard(body, "turn-1")
        async with mailbox(tmp_path, monkeypatch, host) as bridge:
            bridge.receive(1)
            with held_by_another_process(tmp_path, runs=runs):
                bridge.receive(2, thread=("<1>",), subject="Re: Question")  # behind it, in its thread
                held, stop = bridge.row(), asyncio.Event()
                task = asyncio.create_task(bridge.runtime.run(stop))
                try:
                    if runs:
                        await asyncio.sleep(1.5)  # an idle loop looks for mail every second
                        assert host.posts == [] and bridge.row() == held and not task.done()
                    else:
                        await _until(lambda: set(bridge.inbox().values()) == {"completed"}, task)
                        assert host.posts == [FIRST, SECOND]
                finally:
                    stop.set()
                    await asyncio.wait_for(task, 10)

    asyncio.run(run())


def test_an_answer_a_dead_process_was_reading_is_read_again_and_sent_once(tmp_path, monkeypatch):
    async def run():
        host = V2Host()
        host.turns[FIRST] = lambda body: ack("turn-1", body)
        async with mailbox(tmp_path, monkeypatch, host) as bridge:
            bridge.receive(1)
            assert await bridge.runtime.process_inbox("intake")
            host.work["turn-1"] = [view("turn-1", [], status="completed", outcome="message", text="Answer",
                                        output_ref="out-1", reply_anchor=host.anchor(FIRST))]
            with held_by_another_process(tmp_path, runs=False):
                stop = asyncio.Event()
                task = asyncio.create_task(bridge.runtime.run(stop))
                try:
                    await _until(lambda: bridge.inbox() == {"<1>": "completed"} and bridge.client.sent, task)
                    await asyncio.sleep(1.2)  # one more pass of every loop
                finally:
                    stop.set()
                    await asyncio.wait_for(task, 10)
            assert host.posts == [FIRST] and [mail["body"] for mail in bridge.mail()] == ["Answer"]

    asyncio.run(run())


@pytest.mark.parametrize(("error", "gone"), [(None, False), (ProcessLookupError, True), (PermissionError, False),
                                             (OSError, False)])
def test_posix_calls_a_process_gone_only_when_there_is_none(monkeypatch, error, gone):
    def signal(pid, number):
        assert (pid, number) == (4242, 0)  # 0 asks; any other number would reach the process
        if error:
            raise error()

    monkeypatch.setattr(store_module, "_IS_WINDOWS", False)
    monkeypatch.setattr(store_module.os, "kill", signal)
    assert store_module._process_gone(4242) is gone


@pytest.mark.parametrize(("handle", "error", "code", "gone"), [
    (0, 87, None, True), (0, 5, None, False), (0, 1450, None, False),  # no such PID, access denied, no resources
    (7, 0, 0, True), (7, 0, 259, False), (7, 0, None, False),  # it has ended, it runs, its state could not be read
])
def test_windows_calls_a_process_gone_only_on_a_clear_answer(monkeypatch, handle, error, code, gone):
    asked, closed = [], []

    def open_process(*asks):
        asked.append(asks)
        return handle

    def exit_code(_handle, answer):
        answer.value = code
        return code is not None

    kernel32 = SimpleNamespace(OpenProcess=open_process, GetExitCodeProcess=exit_code,
                               CloseHandle=lambda value: closed.append(value))
    wintypes = SimpleNamespace(DWORD=SimpleNamespace, BOOL=None, HANDLE=None)
    ctypes = SimpleNamespace(WinDLL=lambda *_, **__: kernel32, POINTER=lambda kind: kind, byref=lambda value: value,
                             get_last_error=lambda: error, wintypes=wintypes)
    monkeypatch.setitem(sys.modules, "ctypes", ctypes)
    monkeypatch.setitem(sys.modules, "ctypes.wintypes", wintypes)
    monkeypatch.setattr(store_module, "_IS_WINDOWS", True)
    monkeypatch.setattr(store_module.os, "kill", lambda *_: pytest.fail("no signal on Windows: it would end the process"))
    assert store_module._process_gone(4242) is gone
    assert asked == [(0x1000, False, 4242)] and closed == ([handle] if handle else [])
