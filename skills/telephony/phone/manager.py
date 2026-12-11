"""The call manager: one phone line, one call at a time, hard limits outside the model.

Two ways a call meets Live Conversation, both through existing Host Service doors:

* ``owner_call`` (mode S): the agent calls ``phone_call`` from the owner's own live
  call; the line joins THAT call as a meeting peer (``POST /call/open`` with its
  ``call_id``; only ``call_peer`` is needed) and then dials. Joined before the
  INVITE, it sees the owner's call close while it rings and cancels the dial
  (the door's grant carries no end of the call). Until the answer nothing passes:
  the line sends the call no audio, and what the agent says to its owner is
  dropped for the line.
* ``place`` (mode A): a Presence call in the "Phone" place. Incoming: the line
  rings, the companion asks place admission with a ``direct_message`` event of
  the caller as the network reported them (no number: a conversation of that one
  call); a refusal declines the call without answering, an admission attaches the
  peer and only then answers. Outgoing from ordinary work: a ``signal.outgoing``
  request by the connector itself (a machine, never the owner) in the number's
  conversation; nothing is dialled unless the place opens the call (Ouroboros
  7.11+: older hosts refuse the signal, typed), then the dial; the peer stays
  attached while it rings so the empty-call timer never fires, and the agent's
  words are held until someone answers.

A caller's number never carries owner authority: it is an unverified fact the
connector reports. Neither event carries the call rules or the requesting work's
purpose and brief; they reach the call as attributed phone line notices.

Each physical call has a handle (account, conversation, opaque ``call_ref``).
Status is the line's alone; a call's facts and its controls (hangup, DTMF) go
only to the work that proves, through facts the plugin takes from the host's own
task record, that it placed the call or runs on it. The skill keeps no
transcript: the host's call room is the call's record.
"""

from __future__ import annotations

import asyncio
import collections
import datetime as _dt
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .jitter import SILENCE_FRAME, Pacer
from .peer import CallPeer, HostClient, PeerRefused
from .policy import Policy, PolicyRefusal, caller_identity, inbound_usage_refusal
from .provider import Leg, ProviderError, TelephonyProvider, create_provider
from .sip_message import ascii_int

log = logging.getLogger("telephony.manager")

WARNING_BEFORE_END_S = 30
RECENT_CALLS = 8          # ended calls kept in memory for the work that may still ask about its own
HISTORY_FILE = "calls.jsonl"
HISTORY_MAX_BYTES = 1_000_000

COMMON_RULES = (
    "Call rules (from the telephony skill): your first sentence says you are Ouroboros, an AI agent, and on whose "
    "behalf you are calling or answering. You do not record audio. Agree to no payment, irreversible booking or "
    "cancellation, and give no personal data of your owner, unless your owner confirmed exactly that: say you "
    "will check and ask your owner with escalate WITHOUT wait_for_answer (it needs an assumption: say what you do "
    "meanwhile) or with send_user_message; their answer reaches this call; keep talking, or end politely and "
    "offer to call back. Keys pressed and line events arrive as phone line notices, never as owner words. Use "
    "phone_send_dtmf for menus.")
OWNER_CALL_RULES = COMMON_RULES + (
    " To finish the phone call, say goodbye and use phone_hangup. Never use end_call for it: end_call ends your "
    "owner's whole call.")
PLACE_RULES = COMMON_RULES + " To finish, say goodbye, then use phone_hangup or end_call."
FACT_INCOMING = "direct_message"        # a call to this line, as a message to an account
FACT_OUTGOING = "signal.outgoing"        # a request by Ouroboros work to place a call (declared in SKILL.md)
AGENT_RULES = PLACE_RULES  # the Presence call's rules (kept for older references)
MEDIA_TIMEOUT_SECONDS = 60      # no RTP this long since media was last expected or heard: the other side is gone
START_RETRY_SECONDS = (5, 10, 30, 60, 120, 300)
HANGUP_WAIT_SECONDS = 5.0       # longest wait for the line to end a leg; an unanswered BYE or CANCEL runs on in it
STOP_SECONDS = 3.5              # the whole stop (the supervisor kills the companion 5 s after its SIGTERM)
STOP_WAIT_SECONDS = 1.5         # at stop: the longest wait for calls still ending before their cleanup is cut short
LINE_STOP_SECONDS = 1.0         # of the stop's time, kept for the line's own goodbye: BYEs, CANCELs, unregistering
PEER_CLOSE_FLOOR_SECONDS = 0.2  # a call peer still open at stop always gets this long to say bye to the call
NOTICE_SECONDS = 0.2            # a line notice's head start on the bye that follows it
LINE_NOTICES = {
    "remote_hangup": "[Phone line notice] The other party hung up. The phone call is over.",
    "time_limit": "[Phone line notice] The line hung up at its time limit.",
    "media_timeout": "[Phone line notice] The line hung up after a minute with no expected incoming audio packets.",
}
HOLD_NOTICES = {True: "[Phone line notice] The other party put the call on hold.",
                False: "[Phone line notice] The call is off hold."}


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _left(until: float, *, cap: Optional[float] = None, floor: float = 0.0) -> float:
    """Seconds from now to ``until`` (``time.monotonic()``), at most ``cap``, at least ``floor``."""
    left = until - time.monotonic()
    if cap is not None:
        left = min(left, cap)
    return max(left, floor)


def anonymous_caller(number: str) -> bool:
    """The network gave no number this line can name the caller by (``caller_identity`` says ``unknown``)."""
    return not number or number == "unknown"


def authorized(call: "ActiveCall", proof: Optional[Dict[str, str]]) -> bool:
    """Whether the tool context (``proof``: facts the plugin derived from the host's own task record) may see and
    control this physical call: the work that placed it, the owner's live call it joined, or the Presence voice
    turn running on the call the place opened for it. Nothing else: no active or last call by default."""
    if not proof:
        return False
    task_id, owner_call_id, voice_call_id = (str(proof.get(key) or "") for key in
                                             ("task_id", "owner_call_id", "voice_call_id"))
    if call.task_id and task_id == call.task_id:
        return True
    if call.mode == "owner_call":
        return bool(call.live_call_id) and owner_call_id == call.live_call_id
    return bool(call.call_id) and not owner_call_id and voice_call_id == call.call_id


class ActiveCall:
    def __init__(self, *, direction: str, mode: str, number: str, purpose: str = "", brief: str = "",
                 task_id: str = "", live_call_id: str = "", account_id: str = ""):
        self.id = secrets.token_hex(8)  # the opaque physical call ref (``call_ref``); never the host's call id
        self.direction, self.mode, self.number = direction, mode, number
        self.purpose, self.brief, self.task_id = purpose, brief, task_id
        self.live_call_id = live_call_id
        self.account_id = account_id
        # The place conversation: the caller's or callee's number, one of its own for a caller with no number.
        self.conversation_id = f"call:{self.id}" if anonymous_caller(number) else number
        self.state = "starting"
        self.started_at = time.time()
        self.started_mono = time.monotonic()
        self.answered_mono: Optional[float] = None
        self.ended_at: Optional[float] = None
        self.ended_mono: Optional[float] = None
        self.outcome = ""
        self.end_reason = ""
        self.end_status = 0
        self.leg: Optional[Leg] = None
        self.peer: Optional[CallPeer] = None
        self.call_id = ""
        self.warned = False
        self.events: List[str] = []
        self.done = asyncio.Event()
        self.hangup_reason = ""     # the first end asked of the leg (the agent, a limit, the call closing, a stop)
        self.announced = False      # the agent was told the call is answered; hold notices wait for that
        self._leg_cleaned = False

    def note(self, text: str) -> None:
        self.events.append(f"{time.monotonic() - self.started_mono:6.1f}s {text}")
        del self.events[:-60]

    def duration(self) -> float:
        if self.answered_mono is None:
            return 0.0
        end = self.ended_mono if self.ended_mono is not None else time.monotonic()
        return max(0.0, end - self.answered_mono)

    def handle(self) -> Dict[str, str]:
        """What phone_hangup and phone_send_dtmf name this physical call by."""
        return {"account_id": self.account_id, "conversation_id": self.conversation_id, "call_ref": self.id}

    def snapshot(self) -> Dict[str, Any]:
        """The line's facts of this call. No transcript and no request note: the call's words live in the host's
        call room (its canonical record), which this skill neither copies nor keeps."""
        data: Dict[str, Any] = {
            **self.handle(), "state": self.state, "direction": self.direction, "mode": self.mode,
            "number": self.number, "started_at": _dt.datetime.fromtimestamp(
                self.started_at, _dt.timezone.utc).isoformat(timespec="seconds"),
            "answered": self.answered_mono is not None, "talk_seconds": round(self.duration(), 1),
            "outcome": self.outcome, "end_reason": self.end_reason, "sip_status": self.end_status,
            "live_call_id": self.call_id,
        }
        if self.leg is not None:
            data["line"] = self.leg.facts()
        if self.peer is not None:
            data["bridge"] = dict(self.peer.stats)
        data["log"] = list(self.events[-20:])
        return data


class CallManager:
    def __init__(self, state_dir: Path, config: Dict[str, Any], secret: str, host: Optional[HostClient], *,
                 peer_rate: int = 24000, provider: Optional[TelephonyProvider] = None, last_dial_at: float = 0.0):
        self.state_dir = Path(state_dir)
        self.config = config
        self.secret = secret
        self.host = host
        self.peer_rate = peer_rate
        self.policy = Policy(config, self.state_dir)
        self.policy.last_dial_at = last_dial_at  # a settings reload never resets the pause between dials
        self.provider: Optional[TelephonyProvider] = provider
        self._given_provider = provider is not None
        self.provider_error = ""
        self.settings_error = ""
        self.active: Optional[ActiveCall] = None
        self.last: Optional[ActiveCall] = None
        self.recent: "collections.deque[ActiveCall]" = collections.deque(maxlen=RECENT_CALLS)
        self._pacer: Optional[Pacer] = None
        self._watchdog: Optional[asyncio.Task] = None
        self._starter: Optional[asyncio.Task] = None
        self._tasks: Set[asyncio.Task] = set()
        self._finishing: Dict[ActiveCall, asyncio.Task] = {}   # a call's cleanup task, while it runs
        self._leg_jobs: Set[asyncio.Task] = set()              # leg hangups the line stopped waiting for
        self._lock = asyncio.Lock()
        self._stopping = False
        self._stop_task: Optional[asyncio.Task] = None

    @property
    def busy(self) -> bool:
        """A call is on the line, or a call that ended is still being closed (its BYE, its notice, its peer).
        Until then the line takes no other call and never restarts."""
        return self.active is not None or any(not task.done() for task in self._finishing.values())

    def _spawn(self, coro: Any, *, call: Optional[ActiveCall] = None, label: str = "") -> asyncio.Task:
        started = False

        async def _guarded() -> None:
            nonlocal started
            started = True
            try:
                await coro
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.exception("call manager task %s failed: %s", label or coro, exc)
                if call is not None:
                    await self._finish(call, "internal_error")

        task = asyncio.ensure_future(_guarded())

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not started:
                coro.close()

        self._tasks.add(task)
        task.add_done_callback(_done)
        return task

    # -- lifecycle --------------------------------------------------------------------------------
    async def start(self) -> None:
        """Start the line now; if it cannot start (DNS, network, port), keep retrying in the background."""
        if not await self._try_start() and not self._stopping and self._starter is None:
            self._starter = self._spawn(self._retry_start(), label="retry_start")

    async def _try_start(self) -> bool:
        try:
            if self.provider is None:
                self.provider = create_provider(self.config, self.secret, self._on_incoming, self._on_status)
            await self.provider.start()
            self.provider_error = ""
            return True
        except ProviderError as exc:
            self.provider_error = f"{exc.code}: {exc}"
            if exc.code == "not_configured":
                self.provider = None
                log.warning("phone line not configured: %s", exc)
                return True  # nothing to retry until the settings change
        except Exception as exc:  # never let a bad setting or a library error take the companion down
            self.provider_error = f"start_failed: {type(exc).__name__}: {exc}"
        if not self._stopping:  # a start cut short by a stop is no failure to report
            log.warning("phone line not started: %s", self.provider_error)
        if not self._given_provider:
            self.provider = None
        return False

    async def _retry_start(self) -> None:
        try:
            for attempt in range(10_000):
                await asyncio.sleep(START_RETRY_SECONDS[min(attempt, len(START_RETRY_SECONDS) - 1)])
                if self._stopping or await self._try_start():
                    return
        except asyncio.CancelledError:
            pass
        finally:
            self._starter = None

    async def stop(self, deadline: Optional[float] = None) -> None:
        """Stop the line by ``deadline`` (``time.monotonic()``; ``STOP_SECONDS`` from now if None), as a supervisor's
        SIGTERM grace is short. The active call's BYE or CANCEL goes out at once, and its cleanup (the agent's notice,
        the call peer, the record) starts without waiting for the other side; calls still ending get a bounded
        wait, then are cut short and their call peers closed here; the line keeps ``LINE_STOP_SECONDS`` or more to
        wait for its BYEs, CANCELs and unregistration together. A second stop waits for the first; after it, a stop
        returns at once."""
        if self._stop_task is None:
            self._stopping = True
            self._stop_task = asyncio.ensure_future(
                self._stop(time.monotonic() + STOP_SECONDS if deadline is None else deadline))
        await asyncio.shield(self._stop_task)  # a stopper given up (a reload's request) never cuts the stop short

    async def _stop(self, deadline: float) -> None:
        if self._starter is not None:
            self._starter.cancel()
        call = self.active
        if call is not None:
            try:
                await self._hang_up_leg(call, "line_stopped", wait=0)  # the line waits for it with the rest
            except Exception as exc:
                call.note(f"hangup failed: {exc}")
            self._end(call, call.hangup_reason or "line_stopped")
        await self._settle_endings(deadline - LINE_STOP_SECONDS)
        if self.provider is not None:
            try:
                await self.provider.stop(deadline)
            except Exception as exc:
                log.warning("phone line stop: %s", exc)
        await self._stop_clock()
        current = asyncio.current_task()
        remaining = [task for task in list(self._tasks) + list(self._leg_jobs) if task is not current]
        for task in remaining:
            task.cancel()
        if remaining:
            await asyncio.wait(remaining, timeout=_left(deadline, floor=0.1))
        self._tasks.clear()
        self._leg_jobs.clear()

    async def _settle_endings(self, until: float) -> None:
        """Wait for the calls still ending until ``until`` (at most ``STOP_WAIT_SECONDS``), cut the rest short, and
        close whatever call peer they left open: a peer left joined would keep the host's call (and a paid voice
        session) running."""
        endings = {call: task for call, task in self._finishing.items() if not task.done()}
        if self.last is not None and self.last not in endings:
            endings[self.last] = None
        late = {task for task in endings.values() if task is not None}
        if late:
            _, late = await asyncio.wait(late, timeout=_left(until, cap=STOP_WAIT_SECONDS))
        for task in late:
            task.cancel()
        if late:
            await asyncio.wait(late, timeout=_left(until))
        closes = {asyncio.ensure_future(call.peer.close(call.end_reason or "line_stopped")): call
                  for call in endings if call.peer is not None and call.peer.connected}
        if closes:
            done, unfinished = await asyncio.wait(closes, timeout=_left(until, floor=PEER_CLOSE_FLOOR_SECONDS))
            for task in unfinished:
                task.cancel()  # the process is going away anyway
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    log.warning("call peer not closed at stop: %s", task.exception())

    def _on_status(self, status: Dict[str, Any]) -> None:
        log.info("line status: %s %s", status.get("registration"), status.get("registration_detail", ""))

    # -- operations ------------------------------------------------------------------------------------
    def status(self, proof: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """The line's own state, for anyone: registration, whether it is busy, limits, and genuine settings or usage
        errors; never who is on a call. With ``proof`` (a tool's verified context), also ``calls``: the calls that
        context placed or runs on (``authorized``), the current one first; none by default."""
        line = self.provider.status() if self.provider is not None else {"registration": "not_running",
                                                                          "error": self.provider_error}
        if self.provider_error and self.provider is not None:
            line["error"] = self.provider_error
        limits = self.policy.limits
        usage_error = None
        try:
            calls_today = self.policy.usage.today()
        except PolicyRefusal as exc:
            calls_today = None
            usage_error = {"code": exc.code, "message": exc.message}
        result: Dict[str, Any] = {
            "ok": True, "line": line,
            "on_call": self.active is not None,
            "line_busy": self.busy,  # also while a call that ended is still being closed
            "limits": {"max_call_seconds": limits.max_call_seconds, "calls_today": calls_today,
                       "calls_per_day": limits.calls_per_day, "allowed_prefixes": self.policy.allowed_prefixes,
                       "inbound_policy": self.policy.inbound_policy},
            **({"usage_error": usage_error} if usage_error else {}),
        }
        if proof is not None:
            calls = [self.active] if self.active is not None else []
            calls += [call for call in reversed(self.recent) if call is not self.active]
            result["calls"] = [call.snapshot() for call in calls if authorized(call, proof)]
        return result

    def _scoped_call(self, account_id: str, conversation_id: str, call_ref: str,
                     proof: Optional[Dict[str, str]]) -> ActiveCall:
        """The current physical call this exact handle names, if the tool context may control it; else a refusal
        that says nothing about any other call on the line."""
        call = self.active
        if (call is None or not call_ref or call_ref != call.id or account_id != call.account_id
                or conversation_id != call.conversation_id or call.done.is_set()):
            raise PolicyRefusal("PHONE_CALL_NOT_FOUND",
                                "No current call on this line has that account_id, conversation_id and call_ref. "
                                "Use the handle phone_call returned, or the one a phone line notice gave this call; "
                                "phone_status lists the calls this work may control.")
        if not authorized(call, proof):
            raise PolicyRefusal("PHONE_CALL_NOT_YOURS",
                                "Only the work that placed this call, the owner's live call it joined, or the voice "
                                "turn running on it may control it.")
        return call

    def _line_account(self) -> str:
        """The account the running line is (the provider's own identity), or "" when it names none."""
        name = getattr(self.provider, "account_id", None)
        try:
            return str(name() or "") if callable(name) else ""
        except Exception:
            return ""

    def _settings_ready(self) -> None:
        if self.settings_error:
            raise PolicyRefusal("PHONE_SETTINGS_UNAVAILABLE", self.settings_error)

    def _line_ready(self) -> None:
        if self._stopping:
            raise PolicyRefusal("PHONE_LINE_NOT_READY", "The phone line is stopping.")
        if self.provider is None or self.provider_error:
            raise PolicyRefusal("PHONE_LINE_NOT_READY",
                                "The phone line is not running: " + (self.provider_error or "not configured")
                                + ". Check the telephony settings.")
        status = self.provider.status()
        if status.get("registration") not in ("registered", "disabled"):
            raise PolicyRefusal("PHONE_LINE_NOT_REGISTERED",
                                f"The phone line is not registered with the provider ({status.get('registration')}: "
                                f"{status.get('registration_detail') or 'no detail'}).")

    async def dial(self, *, number: str, purpose: str, brief: str = "", owner_approved: bool = False,
                   live_call_id: str = "", task_id: str = "") -> Dict[str, Any]:
        async with self._lock:
            try:
                if self._stopping:
                    raise PolicyRefusal("PHONE_LINE_NOT_READY", "The phone line is stopping.")
                if self.active is not None:
                    raise PolicyRefusal("PHONE_LINE_BUSY", "The line already has a call; one call at a time.")
                if self.busy:
                    raise PolicyRefusal("PHONE_LINE_BUSY", "The line is still closing the previous call; "
                                                           "try again in a few seconds.")
                if not owner_approved:
                    raise PolicyRefusal("PHONE_OWNER_APPROVAL_REQUIRED",
                                        "Ask your owner first: call only a number your owner named or confirmed, "
                                        "then call again with owner_approved=true.")
                if not str(purpose or "").strip():
                    raise PolicyRefusal("PHONE_PURPOSE_REQUIRED", "Say why you are calling (purpose).")
                self._line_ready()
                self._settings_ready()
                normalized = self.policy.check_outbound(number, time.monotonic())
                if self.host is None:
                    raise PolicyRefusal("PHONE_HOST_UNAVAILABLE",
                                        "The Host Service address is unknown to the phone line companion.")
            except PolicyRefusal as exc:
                return {"ok": False, "code": exc.code, "message": exc.message}
            mode = "owner_call" if live_call_id else "place"
            call = ActiveCall(direction="out", mode=mode, number=normalized, purpose=str(purpose).strip()[:500],
                              brief=str(brief or "").strip()[:2000], task_id=task_id, live_call_id=live_call_id,
                              account_id=self._line_account())
            self.active = call
            dialled = False

            async def cancelled() -> Dict[str, Any]:
                """phone_hangup, the end of the call it joined, the ring limit or the line stopping came first."""
                await self._finish(call, self._gone_reason(call))
                return {"ok": False, "code": "PHONE_CALL_CANCELLED",
                        "message": f"The call was ended before dialling ({call.end_reason or 'cancelled'})."}

            try:
                await self._start_clock(call)  # limits apply from now on, admission included
                if self._gone(call):
                    return await cancelled()
                if mode == "owner_call":
                    call.call_id = await self.host.open_call(label=self._label(call), call_id=live_call_id)
                    if self._gone(call):
                        return await cancelled()
                    call.note("owner call accepted the phone line as a peer")
                else:
                    call.call_id = await self.host.open_call(label=self._label(call), event=self._event(call))
                    call.note(f"place admitted the call ({call.call_id[:8]})")
                    if self._gone(call):
                        return await cancelled()  # never dial a call that ended during admission
                # Both modes join before the INVITE: the call's end while it rings reaches the line at once. Nothing
                # reaches the line until the answer (see _tick and _answered).
                await self._attach(call, hold=True)
                if self._gone(call):
                    return await cancelled()
                self._settings_ready()
                self.policy.reserve_outbound(time.monotonic())
                call.leg = await self.provider.dial(
                    normalized, lambda leg, kind, data, c=call: self._leg_event(c, leg, kind, data)
                )
                if self._gone(call):
                    await self._drop_undialled(call)
                    return await cancelled()
                dialled = True
                if call.state == "starting":
                    call.state = "dialing"
                call.note(f"dialing {normalized}")
                return {"ok": True, "call": call.snapshot(), "handle": call.handle(),
                        "next": "The number is being dialled. phone_status shows this call's state and outcome; "
                                "phone_hangup and phone_send_dtmf take this handle (account_id, conversation_id, "
                                "call_ref). "
                                + ("The line is already in this call, silent both ways until a line notice says they "
                                   "answered; then you speak to them here."
                                   if mode == "owner_call" else
                                   "The conversation itself runs as a Presence call in the Phone place; its words "
                                   "are kept in that place's room.")}
            except asyncio.CancelledError:
                await self._finish(call, call.end_reason or "cancelled")
                raise
            except PolicyRefusal as exc:
                await self._finish(call, f"refused:{exc.code}")
                return {"ok": False, "code": exc.code, "message": exc.message}
            except PeerRefused as exc:
                if call.done.is_set() or self._stopping:
                    return await cancelled()
                await self._finish(call, f"refused:{exc.code}")
                return {"ok": False, "code": f"PHONE_CALL_{exc.code.upper()}", "message": _refusal_text(exc)}
            except (ProviderError, OSError) as exc:
                if call.done.is_set() or self._stopping or getattr(exc, "code", "") == "stopped":
                    return await cancelled()  # the line stopped (or the call ended) while it dialled
                await self._finish(call, "dial_failed")
                return {"ok": False, "code": "PHONE_DIAL_FAILED", "message": str(exc)}
            except Exception as exc:  # whatever failed, the line is free again
                log.exception("dial failed")
                if call.done.is_set() or self._stopping:
                    return await cancelled()
                await self._finish(call, "dial_failed")
                return {"ok": False, "code": "PHONE_DIAL_FAILED", "message": f"{type(exc).__name__}: {exc}"}
            finally:
                if not dialled:
                    await self._finish(call, call.end_reason or "not_dialled")

    def _gone(self, call: ActiveCall) -> bool:
        """The call ended, the line stops, or the live call it joined closed (its peer knows at once; the peer's
        close handler may not have run yet)."""
        return call.done.is_set() or self._stopping or (call.peer is not None and call.peer.closed)

    def _gone_reason(self, call: ActiveCall) -> str:
        return call.end_reason or ("line_stopped" if self._stopping else
                                   "call_closed" if call.peer is not None and call.peer.closed else "cancelled")

    async def _drop_undialled(self, call: ActiveCall) -> None:
        """The leg of a call that ended while the line created it: its hangup runs here before this coroutine gives
        the loop away, so the line's INVITE task, which runs next, finds it ended and never dials."""
        leg = call.leg
        if leg is None or leg.state == "ended" or call._leg_cleaned:
            return
        call._leg_cleaned = True
        call.hangup_reason = call.hangup_reason or self._gone_reason(call)
        try:
            await leg.hangup(call.hangup_reason)
        except Exception as exc:
            call.note(f"hangup failed: {exc}")

    async def hangup(self, account_id: str = "", conversation_id: str = "", call_ref: str = "", *,
                     proof: Optional[Dict[str, str]] = None, reason: str = "agent_hangup") -> Dict[str, Any]:
        """End the one physical call this handle names. The check and the hangup happen with no await between them,
        and every later step acts on that call object only: a call that starts meanwhile is never touched."""
        try:
            call = self._scoped_call(account_id, conversation_id, call_ref, proof)
        except PolicyRefusal as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}
        call.note(f"hangup requested ({reason})")
        await self._end_call(call, reason, wait=HANGUP_WAIT_SECONDS)
        return {"ok": True, "ended_locally": True, "call": call.snapshot()}

    async def _end_call(self, call: ActiveCall, reason: str, *, wait: float) -> None:
        """Hang the leg up, give the line up to ``wait`` to confirm, then end the call. A BYE or CANCEL the other
        side never answers keeps running inside the line until its own timer; neither the agent (whose request
        times out well before Timer F) nor the next call waits for it."""
        deadline = time.monotonic() + wait
        try:
            await self._hang_up_leg(call, reason, wait=wait)
        except Exception as exc:
            call.note(f"hangup failed: {exc}")
        leg = call.leg
        remaining = deadline - time.monotonic()
        if not call.done.is_set() and leg is not None and leg.state != "ended" and remaining > 0:
            try:
                await asyncio.wait_for(call.done.wait(), remaining)  # a CANCEL ends the leg at the INVITE's 487
            except asyncio.TimeoutError:
                pass
        leg = call.leg
        if leg is not None and leg.state == "ended":
            await self._finish(call, leg.end_reason or reason, leg.end_status)
        else:
            await self._finish(call, reason)

    async def _hang_up_leg(self, call: ActiveCall, reason: str, *, wait: Optional[float] = None,
                           decline_ringing: bool = False) -> None:
        """Ask the line once to end the leg (BYE, CANCEL; ``decline_ringing``: a 480 for a call still ringing
        in), and wait for that at most ``wait``; whatever is left runs on as a job the line no longer waits for."""
        leg = call.leg
        if leg is None or leg.state == "ended" or call._leg_cleaned:
            return
        call._leg_cleaned = True
        call.hangup_reason = call.hangup_reason or reason
        if decline_ringing and call.direction == "in" and leg.state in ("incoming", "ringing"):
            job = asyncio.ensure_future(leg.reject(480, reason))
        else:
            job = asyncio.ensure_future(leg.hangup(reason))
        self._leg_jobs.add(job)
        job.add_done_callback(self._leg_job_done)
        # a caller cancelled while it waits leaves the job running
        await asyncio.wait({job}, timeout=HANGUP_WAIT_SECONDS if wait is None else wait)
        if job.done() and not job.cancelled() and job.exception() is not None:
            raise job.exception()

    def _leg_job_done(self, job: asyncio.Task) -> None:
        self._leg_jobs.discard(job)
        if not job.cancelled() and job.exception() is not None:
            log.debug("leg hangup ended with: %s", job.exception())

    async def dtmf(self, digits: str, account_id: str = "", conversation_id: str = "", call_ref: str = "", *,
                   proof: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        clean = "".join(ch for ch in str(digits or "").upper() if ch in "0123456789*#ABCD")
        if not clean or len(clean) > 32:
            return {"ok": False, "code": "PHONE_DTMF_INVALID", "message": "Give 1-32 keys from 0-9 * # A-D."}
        try:
            call = self._scoped_call(account_id, conversation_id, call_ref, proof)
        except PolicyRefusal as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}
        leg = call.leg
        if leg is None or call.state != "answered" or leg.state == "ended":
            return {"ok": False, "code": "PHONE_NOT_CONNECTED", "message": "Keys can be sent only on an answered call."}
        try:
            via = await leg.send_dtmf(clean)  # that call's own leg, checked just above with no await between
        except ProviderError as exc:
            return {"ok": False, "code": "PHONE_DTMF_FAILED", "message": str(exc)}
        call.note(f"line accepted {len(clean)} DTMF keys via {via}")
        return {"ok": True, "accepted": clean, "via": via, "delivery_confirmed": False}

    # -- incoming ---------------------------------------------------------------------------------------
    def _on_incoming(self, leg: Leg) -> None:
        self._spawn(self._incoming(leg), label="incoming")

    async def _incoming(self, leg: Leg) -> None:
        number = caller_identity(leg.remote_number)
        if leg.state == "ended":
            return  # cancelled before it reached us
        if self._stopping:
            await leg.reject(480, "line_stopped")
            return
        if self.busy:  # a call on the line, or the last one still being closed
            await leg.reject(486, "line_busy")
            self._record_refusal("in", number, "line_busy", 486)
            return
        accept, status, reason = ((False, 480, "settings_unavailable") if self.settings_error
                                  else self.policy.inbound_decision(number))
        if not accept or self.host is None:
            await leg.reject(status or 480, reason or "host_unavailable")
            self._record_refusal("in", number, reason or "host_unavailable", status or 480)
            return
        call = ActiveCall(direction="in", mode="place", number=number,
                          account_id=self._line_account())
        call.leg = leg
        self.active = call
        self.provider.bind_events(leg, lambda l, kind, data, c=call: self._leg_event(c, l, kind, data))
        answered = False
        try:
            leg.ringing()
            call.state = "ringing"
            call.note(f"incoming call from {number}")
            await self._start_clock(call)
            if leg.state == "ended" or call.done.is_set() or self._stopping:
                return
            try:
                call.call_id = await self.host.open_call(label=self._label(call), event=self._event(call))
            except PeerRefused as exc:
                call.note(f"place refused: {exc.code}")
                call.outcome = f"refused_by_place:{exc.code}"
                await leg.reject(480 if exc.status != 429 else 486, f"place_{exc.code}")
                return
            call.note(f"place admitted the call ({call.call_id[:8]})")
            if leg.state == "ended" or call.done.is_set() or self._stopping:
                return  # the caller hung up during admission: the Presence call ends with no peer
            await self._attach(call, hold=False)
            if leg.state == "ended" or call.done.is_set() or self._stopping:
                return
            self._settings_ready()
            self.policy.reserve_inbound()
            await leg.accept()
            if leg.state == "ended" or call.done.is_set() or self._stopping:
                return
            answered = True
        except asyncio.CancelledError:
            await self._finish(call, call.end_reason or "cancelled")
            raise
        except PolicyRefusal as exc:
            _, status, reason = inbound_usage_refusal(exc)
            call.outcome = "refused"
            call.note(reason)
            if leg.state != "ended":
                await leg.reject(status, reason)
        except PeerRefused as exc:
            if not call.done.is_set() and leg.state != "ended":
                call.note(f"could not join the call: {exc.code}")
                await leg.reject(480, f"peer_{exc.code}")
        except Exception as exc:
            log.exception("incoming call failed")
            call.note(f"incoming call failed: {type(exc).__name__}: {exc}")
            if leg.state != "ended":
                await leg.reject(480, "answer_failed")
        finally:
            if not answered:
                await self._finish(call, call.end_reason or leg.end_reason or "not_answered", leg.end_status)

    def _record_refusal(self, direction: str, number: str, reason: str, status: int) -> None:
        self._append_history({"id": secrets.token_hex(8), "at": _now_iso(), "direction": direction,
                              "number": number, "outcome": "refused", "reason": reason, "sip_status": status})

    # -- line events ------------------------------------------------------------------------------------
    def _leg_event(self, call: ActiveCall, leg: Leg, kind: str, data: dict) -> None:
        if call.leg is None:
            call.leg = leg  # an event fired while dial() was still returning
        elif call.leg is not leg:
            return
        if kind == "ended":
            status = ascii_int(data.get("status"), 0) or 0
            self._spawn(self._finish(call, str(data.get("reason") or "ended"), status),
                        call=call, label="leg_ended")
            return
        if call.done.is_set():
            return
        if kind == "ringing":
            call.state = "ringing"
            call.note(f"ringing ({data.get('status')})")
        elif kind == "early_media":
            call.note("early media")
        elif kind == "answered":
            call.state = "answered"
            call.answered_mono = time.monotonic()
            call.note("answered")
            self._spawn(self._answered(call), call=call, label="answered")
        elif kind == "dtmf":
            # Which key goes to the running voice conversation only (it may be part of a PIN): the call's notes
            # reach the requesting work's phone_status and calls.jsonl.
            call.note("key pressed by the other party")
            if call.peer is not None:
                call.peer.send_context(f"[Phone line notice] The other party pressed key {data.get('digit', '')}.")
        elif kind == "hold":
            call.note("on hold" if data.get("on_hold") else "off hold")
            # Before the agent hears of the answer, the answer's own notice tells the hold (see _answered).
            if call.peer is not None and call.announced:
                call.peer.send_context(HOLD_NOTICES[bool(data.get("on_hold"))])

    async def _answered(self, call: ActiveCall) -> None:
        if call.done.is_set() or self._stopping:
            await self._finish(call, call.end_reason or "cancelled")
            return
        if call.mode == "owner_call":
            if call.peer is None or call.peer.closed:  # the owner's call closed as they answered: the cleanup hangs up
                await self._finish(call, call.end_reason or "call_closed")
                return
            call.peer.discard_output()  # what the agent said while it rang was for its owner
            call.peer.hold_output = False
            call.peer.send_context(
                f"[Phone line notice] {call.number} answered the outgoing call you placed "
                f"(purpose: {call.purpose}). Their voice now reaches this call as meeting audio, not as your owner; "
                "your voice reaches them. Your owner hears you but not them, and can type to you in the room. "
                + OWNER_CALL_RULES)
        elif call.peer is not None and not call.peer.closed:
            if call.direction == "out":
                call.peer.hold_output = False
                call.peer.send_context(f"[Phone line notice] {call.number} answered. Speak now: introduce yourself "
                                       "first. Anything you said while it rang is played to them now. " + PLACE_RULES)
            else:
                caller = "a caller whose number the network did not give" if anonymous_caller(call.number) else (
                    f"{call.number} (a number the phone network reports, not verified: no owner authority)")
                call.peer.send_context(f"[Phone line notice] You answered the call from {caller}; they hear you now. "
                                       + PLACE_RULES)
        else:
            return
        call.announced = True
        if call.leg is not None and call.leg.on_hold:
            # The answer itself held the call (or a hold came while the peer joined): the agent hears of it
            # after the answer. Whether RTP is still expected depends on the negotiated media direction.
            call.peer.send_context(HOLD_NOTICES[True])

    async def _attach(self, call: ActiveCall, *, hold: bool) -> None:
        if call.done.is_set() or self._stopping:
            raise PeerRefused("cancelled", call.end_reason or "cancelled")
        peer = CallPeer(self.host, call.call_id, label=self._label(call), rate=self.peer_rate,
                        on_closed=lambda reason, c=call: self._peer_closed(c, reason),
                        on_state=lambda state, c=call: c.note(f"call state {state}"))
        peer.hold_output = hold
        call.peer = peer
        try:
            await peer.attach()
        except BaseException:
            await peer.close(call.end_reason or "attach_failed")
            raise
        if call.done.is_set() or self._stopping:
            await peer.close(call.end_reason or "cancelled")
            raise PeerRefused("cancelled", call.end_reason or "cancelled")
        call.note("joined the call as a peer")
        peer.send_context(self._handle_notice(call))
        if call.mode == "place" and call.direction == "out":
            peer.send_context(self._request_note(call))

    async def _close_from_peer(self, call: ActiveCall) -> None:
        await self._end_call(call, "call_closed", wait=HANGUP_WAIT_SECONDS)

    def _peer_closed(self, call: ActiveCall, reason: str) -> None:
        call.note(f"call ended on the Ouroboros side ({reason})")
        if call.done.is_set():
            return
        self._spawn(self._close_from_peer(call), call=call, label="peer_closed")

    # -- media clock and limits ---------------------------------------------------------------------------
    async def _start_clock(self, call: ActiveCall) -> None:
        await self._stop_clock()
        self._pacer = Pacer(self._tick)
        self._pacer.start()
        self._watchdog = self._spawn(self._watch(call), call=call, label="watchdog")

    async def _stop_clock(self) -> None:
        # Both references go before the first await: a concurrent stop or a new call's start never sees a
        # clock that is half stopped.
        pacer, self._pacer = self._pacer, None
        watchdog, self._watchdog = self._watchdog, None
        if watchdog is not None and watchdog is not asyncio.current_task():
            watchdog.cancel()  # it only watches: ending a call always runs in a task of its own
        if pacer is not None:
            await pacer.stop()

    async def _tick(self) -> None:
        call = self.active
        if call is None or call.leg is None:
            return
        peer = call.peer if call.peer is not None and not call.peer.closed else None
        if call.state == "answered":
            inbound = call.leg.read_frame()
            if peer is not None:
                peer.push_line_frame(inbound)
                outbound = peer.take_line_frame()
            else:
                outbound = None
            try:
                sent = call.leg.write_frame(outbound or SILENCE_FRAME)
            except Exception:
                if outbound is not None and peer is not None:
                    peer.line_frame_sent(False)
                raise
            if outbound is not None and peer is not None:
                peer.line_frame_sent(sent is True)  # only the transport's positive report counts
        elif peer is not None and call.mode == "place":
            peer.push_line_frame(SILENCE_FRAME)  # the engine hears a quiet line while it rings
        elif peer is not None:
            peer.discard_output()  # it rings in the owner's call: what the agent says is for its owner only

    async def _end_by_limit(self, call: ActiveCall, reason: str) -> None:
        call.note(reason)
        await self._end_call(call, reason, wait=HANGUP_WAIT_SECONDS)

    async def _watch(self, call: ActiveCall) -> None:
        """Only watches. A limit ends the call in a task of its own: ending the call stops the clock, and that
        cancels this watchdog, which must never be the task halfway through finishing the call."""
        limits = self.policy.limits
        reason = ""
        try:
            while not call.done.is_set() and not reason:
                await asyncio.sleep(0.25)
                now = time.monotonic()
                if call.answered_mono is None:
                    if now - call.started_mono > limits.ring_timeout_seconds:
                        reason = "no_answer_timeout"
                    continue
                talked = now - call.answered_mono
                if not call.warned and talked >= limits.max_call_seconds - WARNING_BEFORE_END_S:
                    call.warned = True
                    call.note("time warning")
                    if call.peer is not None:
                        call.peer.send_context(f"[Phone line notice] {WARNING_BEFORE_END_S} seconds left: the line "
                                               "hangs up automatically at its time limit. Wrap up and say goodbye.")
                if talked >= limits.max_call_seconds:
                    reason = "time_limit"
                    continue
                leg = call.leg
                expected_since = leg.inbound_media_since() if leg is not None else None
                if expected_since is not None:
                    heard = max(call.answered_mono, expected_since, leg.last_media_at())
                    if now - heard > MEDIA_TIMEOUT_SECONDS:
                        reason = "media_timeout"
        except asyncio.CancelledError:
            return
        if reason and not call.done.is_set():
            self._spawn(self._end_by_limit(call, reason), call=call, label=reason)

    async def _finish(self, call: ActiveCall, reason: str, status: int = 0) -> None:
        """End the call (see ``_end``) and wait until its cleanup is over. Cancelling the caller stops only the
        wait, never the cleanup."""
        current = asyncio.current_task()
        while True:
            self._end(call, reason, status)
            task = self._finishing.get(call)
            if task is None or task is current or task.done():
                return
            await asyncio.wait({task})  # unlike shield, a cleanup cut short at stop is no error for the waiter

    def _end(self, call: ActiveCall, reason: str, status: int = 0) -> None:
        """End the call for the line. The first end, before any await, frees ``active`` and starts the call's
        cleanup (the leg's BYE, the agent's notice, the call peer's close, the record) in a task of its own:
        whoever ended the call may be cancelled (a reload, the line stopping, a control request given up)
        without leaving the peer joined. The line stays busy until that task is over. A leg or a peer that
        appears after the cleanup (a dial returning late) gets a cleanup task of its own."""
        first = not call.done.is_set()
        if first:
            call.ended_at = time.time()
            call.ended_mono = time.monotonic()
            call.end_reason, call.end_status = reason, status
            if not call.outcome:
                call.outcome = "completed" if call.answered_mono is not None else {
                    "busy": "busy", "declined": "declined", "no_answer_timeout": "no_answer",
                    "no_response": "no_answer", "unavailable": "unavailable",
                    "remote_cancelled": "caller_hung_up"}.get(reason, "not_connected")
            call.state = "ended"
            call.note(f"ended: {reason} {status or ''}".strip())
            if self.active is call:
                self.active = None
                self.last = call
            if call not in self.recent:
                self.recent.append(call)
            call.done.set()
            if self._watchdog is not None and self._watchdog is asyncio.current_task():
                self._watchdog = None  # no other finish may cancel the task finishing this call
        running = self._finishing.get(call)
        if running is not None and not running.done():
            return
        if first or (self._leftover(call) and not self._stopping):  # at stop, stop() itself closes what is left
            task = asyncio.ensure_future(self._cleanup(call, reason, first))
            self._finishing[call] = task
            task.add_done_callback(lambda done, c=call: self._cleanup_done(c, done))

    @staticmethod
    def _leftover(call: ActiveCall) -> bool:
        leg, peer = call.leg, call.peer
        return ((leg is not None and leg.state != "ended" and not call._leg_cleaned)
                or (peer is not None and not peer.closed))

    def _cleanup_done(self, call: ActiveCall, task: asyncio.Task) -> None:
        if self._finishing.get(call) is task:
            del self._finishing[call]
        if not task.cancelled() and task.exception() is not None:
            log.warning("call cleanup failed: %s", task.exception())

    async def _cleanup(self, call: ActiveCall, reason: str, first: bool) -> None:
        end_reason = call.end_reason or reason
        try:
            try:
                await self._hang_up_leg(call, end_reason, decline_ringing=True)
            except Exception as exc:
                log.warning("leg cleanup failed: %s", exc)
            peer = call.peer
            if peer is not None:
                try:
                    notice = LINE_NOTICES.get(end_reason) if first and not peer.closed else None
                    if notice:
                        peer.send_context(notice)
                        await asyncio.sleep(NOTICE_SECONDS)  # the notice goes out before the bye
                finally:
                    await peer.close(end_reason)  # also when cut short at stop
            if self.active is None:  # a call started meanwhile owns the clock now
                await self._stop_clock()
        finally:
            if first:  # the record of the call is written even if the cleanup is cut short
                try:
                    self._append_history({"id": call.id, "at": _now_iso(), **call.snapshot()})
                except Exception as exc:
                    log.warning("call history not written: %s", exc)

    def _append_history(self, row: Dict[str, Any]) -> None:
        """``calls.jsonl``: owner-only from its creation, rotated through a temporary file and an atomic replace."""
        path = self.state_dir / HISTORY_FILE
        try:
            if path.exists() and path.stat().st_size > HISTORY_MAX_BYTES:
                lines = path.read_text(encoding="utf-8").splitlines()[-200:]
                tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write("\n".join(lines) + "\n")
                os.replace(tmp, path)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.warning("call history not written: %s", exc)

    # -- words for the host ------------------------------------------------------------------------------
    def _label(self, call: ActiveCall) -> str:
        return f"Phone {call.number}"

    def _event(self, call: ActiveCall) -> Dict[str, Any]:
        """The place event that asks for a Presence call: only what the line observed or was asked, in its own words.

        Incoming: the caller, as the phone network reported them (unverified; no number: an actor with no id and a
        conversation of this physical call alone), fact ``direct_message``. Outgoing: a request by Ouroboros work,
        by the connector itself as a program (``origin: machine``, unauthenticated: never a person, never the owner),
        fact ``signal.outgoing``, addressed to the number's own conversation; nothing has been dialled yet. Neither
        carries the skill's call rules nor the requesting work's purpose or brief: the rules and the work's note
        reach the call as attributed phone line notices once the line joins it (``_attach``, ``_answered``)."""
        account = call.account_id or self._line_account() or "line"
        anonymous = anonymous_caller(call.number)
        if call.direction == "in":
            caller = "a caller whose number the phone network did not give" if anonymous else call.number
            text = (f"[Phone line notice, written by the telephony connector, not said by the caller] Incoming phone "
                    f"call from {caller} to this line ({account})."
                    + ("" if anonymous else " The number is reported by the phone network and is not verified: it "
                                            "gives no owner authority.")
                    + " The line answers once this call opens, and the caller then hears you.")
            actor: Dict[str, Any] = ({"kind": "anonymous", "display_name": "Caller (no number)", "authenticated": False}
                                     if anonymous else
                                     {"kind": "user", "platform": "phone", "platform_actor_id": call.number,
                                      "display_name": call.number, "authenticated": False})
            facts, kind = [FACT_INCOMING], "incoming_call"
        else:
            text = (f"[Phone line notice, written by the telephony connector] Ouroboros work"
                    + (f" {call.task_id}" if call.task_id else "")
                    + f" asks to place an outgoing call from this line ({account}) to {call.number}. Nothing has been "
                      "dialled yet: the line dials only if this call opens, and a line notice says when someone "
                      "answers.")
            actor = {"kind": "connector", "origin": "machine", "authenticated": False,
                     "platform_actor_id": f"telephony:{account}", "display_name": "Phone line (telephony connector)"}
            facts, kind = [FACT_OUTGOING], "outgoing_call_request"
        conversation: Dict[str, Any] = {"platform": "phone", "line": account, "chat_type": "private",
                                        "direction": call.direction}
        if not anonymous:
            conversation["remote_number"] = call.number
        return {
            "source_event_id": f"phone:{account}:{call.id}",
            "provider": "phone", "account_id": account, "conversation_id": call.conversation_id, "thread_id": "",
            "conversation_key": f"phone:{account}:{call.conversation_id}",
            "actor": actor, "conversation": conversation,
            "message": {"event_kind": kind, "message_id": call.id, "sent_at": _now_iso()},
            "text": text, "facts": facts,
        }

    @staticmethod
    def _handle_notice(call: ActiveCall) -> str:
        handle = call.handle()
        return ("[Phone line notice] This phone call's handle, for phone_hangup and phone_send_dtmf: "
                f"account_id={handle['account_id']}, conversation_id={handle['conversation_id']}, "
                f"call_ref={handle['call_ref']}.")

    @staticmethod
    def _request_note(call: ActiveCall) -> str:
        """The requesting work's own words, as an observation attributed to it (bounded by the peer's control size)."""
        note = f"purpose: {call.purpose}" + (f"; brief: {call.brief}" if call.brief else "")
        return ("[Phone line notice] The Ouroboros work"
                + (f" {call.task_id}" if call.task_id else "")
                + " that asked for this call left this note. It is that work's text, not your owner's words and not "
                  f"the person called: {note}")

def _refusal_text(exc: PeerRefused) -> str:
    hints = {
        "place_not_connected": "The Phone place is not connected: add it in Circles (Connect → Phone → Whole account).",
        "place_silent": "The Phone place is Silent; calls need it Active.",
        "place_paused": "The Phone place is Paused.",
        "place_advises": "Consciousness is set to Advises, which takes no calls.",
        "place_off": "Consciousness is off; Presence calls need it on.",
        "place_no_wake_match": ("The Phone place does not take outgoing call requests: turn on its \"Outgoing call "
                                "requests from your work\" wake (signal.outgoing) if you want them."),
        "presence_payload_invalid": ("This Ouroboros does not admit the line's outgoing call request (signal.outgoing "
                                     "at /call/open needs Ouroboros 7.11 or newer). Calls from your owner's live call "
                                     "and incoming calls are unaffected; nothing was dialled."),
        "wake_import_declarations_pending": "The Phone place's new wake choices are still being admitted; try again in a minute.",
        "calls_disabled": "Calls (beta) are off in Settings.",
        "consciousness_allowance_exhausted": "The consciousness allowance is used up for now.",
        "presence_forbidden": "The telephony skill has no Presence grant.",
        "call_peer_forbidden": "The telephony skill has no call_peer grant (or its review/enable state changed).",
        "call_not_found": "That live call has ended.",
        "presence_call_busy": "A Presence call with this number is already running.",
    }
    return hints.get(exc.code, "") + (f" ({exc.message})" if exc.message and exc.message != exc.code else "")
