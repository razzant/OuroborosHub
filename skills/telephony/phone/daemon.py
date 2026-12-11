"""The ``phone_line`` companion: runs the line, the call manager and the control channel.

Environment (set by the host): ``HOST_SERVICE_URL``, ``HOST_SERVICE_TOKEN``,
``OUROBOROS_SKILL_STATE_DIR`` and, once the owner saved and granted it,
``TELEPHONY_SIP_PASSWORD``. The settings document is re-read every few seconds;
a change restarts the line between calls, never during one.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any, Dict, Optional

from . import config as cfg
from .control import ControlServer
from .manager import STOP_SECONDS, CallManager
from .peer import HostClient, HostToken

log = logging.getLogger("telephony")
RELOAD_CHECK_SECONDS = 3.0


class Daemon:
    def __init__(self, state_dir: Path, host: Optional[HostClient], password: str):
        self.state_dir = state_dir
        self.host = host
        self.password = password
        self.manager: Optional[CallManager] = None
        self._fingerprint = ""
        self._settings_error = ""
        self._stop = asyncio.Event()
        self._reload_lock = asyncio.Lock()

    async def _start_manager(self, config: Dict[str, Any]) -> None:
        previous = self.manager
        last_dial = previous.policy.last_dial_at if previous is not None else 0.0
        self.manager = CallManager(self.state_dir, config, self.password, self.host, last_dial_at=last_dial)
        if previous is not None:
            self.manager.policy.usage = previous.policy.usage
        await self.manager.start()
        self._fingerprint = cfg.fingerprint(config)

    async def handle(self, op: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if op == "reload":
            await self._maybe_reload(force=True)
            status = self._status()
            if self._settings_error:
                return {**self._settings_refusal(), "status": status}
            return {"ok": True, "status": status}
        if op == "status":
            return self._status(_proof(args) if "proof" in args else None)
        manager = self.manager
        if manager is None:
            if self._settings_error:
                return self._settings_refusal()
            return {"ok": False, "code": "PHONE_LINE_NOT_READY", "message": "the line is starting"}
        if op == "dial":
            proof = _proof(args)
            return await manager.dial(number=str(args.get("number") or ""), purpose=str(args.get("purpose") or ""),
                                      brief=str(args.get("brief") or ""),
                                      owner_approved=args.get("owner_approved") is True,
                                      live_call_id=proof["owner_call_id"], task_id=proof["task_id"])
        if op == "hangup":
            return await manager.hangup(**_handle(args), proof=_proof(args))
        if op == "dtmf":
            return await manager.dtmf(str(args.get("digits") or ""), **_handle(args), proof=_proof(args))
        return {"ok": False, "code": "PHONE_CONTROL_UNKNOWN", "message": f"unknown operation {op!r}"}

    def _settings_refusal(self) -> Dict[str, Any]:
        return {"ok": False, "code": cfg.ConfigUnavailable.code, "message": self._settings_error}

    def _status(self, proof: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        if self.manager is None:
            if self._settings_error:
                return self._settings_refusal()
            return {"ok": False, "code": "PHONE_LINE_NOT_READY", "message": "the line is starting"}
        status = self.manager.status(proof)
        if self._settings_error:
            status["settings_error"] = {"code": cfg.ConfigUnavailable.code, "message": self._settings_error}
        return status

    async def _maybe_reload(self, force: bool = False) -> None:
        """Restart the line on changed settings (``force``: whatever they are), never during a call. Reloads take
        turns (the periodic check and a control request may meet): each one reads the settings and the line it
        would replace only once the reload lock is its own, so no line another reload just started is ever
        replaced without being stopped."""
        async with self._reload_lock:
            if self._stop.is_set():
                return  # the companion is stopping: no new line
            try:
                missing_ok = self.manager is None or self._fingerprint == cfg.fingerprint(cfg.DEFAULTS)
                config = cfg.load(self.state_dir, missing_ok=missing_ok)
            except cfg.ConfigUnavailable as exc:
                if self._settings_error != str(exc):
                    log.warning("phone line settings not applied: %s", exc)
                self._settings_error = str(exc)
                if self.manager is not None:
                    self.manager.settings_error = self._settings_error
                return
            unchanged = cfg.fingerprint(config) == self._fingerprint
            if unchanged:
                self._settings_error = ""
                if self.manager is not None:
                    self.manager.settings_error = ""
            if not force and unchanged:
                return
            manager = self.manager
            if manager is None:
                await self._start_manager(config)
            else:
                async with manager._lock:  # a dial under way finishes first
                    if self.manager is not manager or manager.busy or self._stop.is_set():
                        return  # never during a call, nor while the last one is still being closed: the next check
                    manager._stopping = True
                    await manager.stop()
                    if self._stop.is_set():
                        return
                    await self._start_manager(config)
            self._settings_error = ""
        log.info("phone line (re)started from settings")

    async def _check_settings(self) -> None:
        """The periodic check. It may wait for a dial to finish; a SIGTERM meanwhile goes straight on to the stop,
        and the check, still waiting, then finds the companion stopping and gives up."""
        check = asyncio.ensure_future(self._maybe_reload())
        stopping = asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait({check, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
        if check.done():
            check.result()  # settings read failures are reported in status; unexpected failures still surface
        else:
            check.add_done_callback(_report_late_check)

    async def run(self) -> None:
        control = ControlServer(self.state_dir, self.handle)
        await self._maybe_reload()
        await control.start()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self._stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), RELOAD_CHECK_SECONDS)
                except asyncio.TimeoutError:
                    await self._check_settings()
        finally:
            # The supervisor kills the companion 5 s after SIGTERM: the line goes first, within one deadline for
            # all of it, so its BYE or CANCEL, the call's record and the unregistration never wait behind a control
            # request (on Python 3.12 a server's wait_closed waits for its handlers, and a dial waiting for
            # admission can take tens of seconds); the control channel then gets at most a second of its own.
            control.close()
            deadline = time.monotonic() + STOP_SECONDS
            try:
                stopped = []
                while self.manager is not None and self.manager not in stopped:  # and one a reload just started
                    stopped.append(self.manager)
                    await self.manager.stop(deadline)  # joins a reload's stop of the same line
            finally:
                await control.stop()


def host_from_env() -> Optional[HostClient]:
    """The Host Service client from the spawn environment, or None (the line then takes no calls). The token is
    taken out of this process's environment into an opaque ``HostToken``; an address that is not the loopback
    Host Service is refused rather than given the token."""
    url = os.environ.get("HOST_SERVICE_URL", "")
    try:
        token = HostToken.from_env(consume=True)
    except ValueError:
        log.warning("no Host Service token: the line takes no calls")
        return None
    try:
        return HostClient(url, token)
    except ValueError as exc:
        log.warning("Host Service address refused: %s", exc)
        return None


def _proof(args: Dict[str, Any]) -> Dict[str, str]:
    """The tool context facts the plugin derived from the host's task record (never tool arguments)."""
    raw = args.get("proof") if isinstance(args.get("proof"), dict) else {}
    return {key: str(raw.get(key) or "").strip()[:200] for key in ("task_id", "owner_call_id", "voice_call_id")}


def _handle(args: Dict[str, Any]) -> Dict[str, str]:
    """A call's handle as the line issued it. It is compared whole: account_id is ``<login>@<domain>``, and the
    settings allow a login of up to 64 characters and a domain of up to 200, so a permitted account_id is up to
    265 characters long. The control message itself is bounded (control.MAX_MESSAGE_BYTES)."""
    return {key: str(args.get(key) or "").strip() for key in ("account_id", "conversation_id", "call_ref")}


def _report_late_check(check: asyncio.Task) -> None:
    if not check.cancelled() and check.exception() is not None:
        log.warning("settings check failed while the line stopped: %s", check.exception())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ouroboros telephony line companion")
    parser.add_argument("--state-dir", default=os.environ.get("OUROBOROS_SKILL_STATE_DIR", ""))
    parser.add_argument("--log-level", default=os.environ.get("TELEPHONY_LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if not args.state_dir:
        log.error("no state directory (OUROBOROS_SKILL_STATE_DIR)")
        return 2
    host = host_from_env()
    password = os.environ.get(cfg.PASSWORD_KEY, "")
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    asyncio.run(Daemon(state_dir, host, password).run())
    return 0
