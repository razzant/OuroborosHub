"""Hard limits of the phone line, enforced in the companion and never by the model.

* numbers are E.164; outgoing calls need an allowed country prefix (an empty
  list forbids every outgoing call) and never reach the built-in blocked
  prefixes (premium-rate, satellite and international shared-cost ranges),
  whatever the allow list says;
* one call at a time; a pause between dials; a daily cap on calls (both
  directions); a maximum duration (default 600 s, at most 1800 s);
* incoming calls: ``off`` (default), ``allowlist`` (listed numbers only) or ``all``.
"""

from __future__ import annotations

import datetime as _dt
import math
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

from .config import (DEFAULT_LIMITS, E164, INBOUND_POLICIES, LIMIT_RANGES, MAX_CALL_SECONDS_CAP,
                     clean_number, prefix_value, read_json_object, write_json_atomic)

# Ranges where one call can cost real money or reach no person. The list is a floor;
# the owner can only add to it (``extra_blocked_prefixes``).
BLOCKED_PREFIXES: Tuple[str, ...] = (
    "+870", "+871", "+872", "+873", "+874",   # Inmarsat
    "+881", "+882", "+883",                   # global satellite and international networks
    "+888",                                   # OCHA / disaster relief
    "+979",                                   # international premium rate
    "+991",                                   # ITPCS trial
    "+808",                                   # international shared cost
    "+1900", "+1976",                         # North American premium rate
    "+7809", "+7803",                         # Russian premium-rate ranges (8-809, 8-803)
    "+449",                                   # UK 09 premium rate
    "+3389",                                  # France 089x premium rate
    "+49900", "+49137",                       # Germany premium / televoting
    "+3989",                                  # Italy 89x premium rate
)

class PolicyRefusal(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _number_invalid() -> PolicyRefusal:
    return PolicyRefusal("PHONE_NUMBER_INVALID",
                         "The number must be in international E.164 form, such as +74951234567.")


def normalize_number(raw: str) -> str:
    """E.164 or a refusal; spaces, dashes, dots and parentheses are dropped, ``00`` becomes ``+``."""
    text = clean_number(str(raw or ""))
    if text.startswith("00"):
        text = "+" + text[2:]
    if not E164.fullmatch(text):
        raise _number_invalid()
    return text


CALLER_LITERAL = re.compile(r"^[+0-9*#]{1,32}$")


def caller_identity(raw: str) -> str:
    """How an incoming caller is named and compared: E.164 when the network gave an international number
    (``+...`` or ``00...``), otherwise the digits exactly as given (a national ``8916...`` stays ``8916...``,
    the country is never guessed), and ``unknown`` for anything that is not digits, ``+``, ``*`` or ``#``."""
    text = re.sub(r"[-.()]", "", str(raw or ""))
    if not CALLER_LITERAL.match(text):
        return "unknown"
    if text.startswith("+") or text.startswith("00"):
        try:
            return normalize_number(text)
        except PolicyRefusal:
            return text
    return text


def _prefixes(values: Iterable[Any]) -> List[str]:
    return [prefix for value in values or [] if (prefix := prefix_value(str(value)))]


@dataclass
class Limits:
    max_call_seconds: int = 600
    calls_per_day: int = 20
    dial_cooldown_seconds: int = 30
    ring_timeout_seconds: int = 45

    @classmethod
    def from_config(cls, raw: Dict[str, Any]) -> "Limits":
        merged = {**DEFAULT_LIMITS, **{k: v for k, v in (raw or {}).items() if k in DEFAULT_LIMITS}}

        def bounded(key):
            low, high = LIMIT_RANGES[key]
            raw_val = merged[key]
            if isinstance(raw_val, bool):
                value = DEFAULT_LIMITS[key]
            else:
                try:
                    text = str(raw_val).strip()
                    value = int(raw_val) if isinstance(raw_val, int) else (
                        int(text) if text and (text.lstrip("-").isascii() and text.lstrip("-").isdigit()) else None
                    )
                    if value is None:
                        value = DEFAULT_LIMITS[key]
                except (TypeError, ValueError):
                    value = DEFAULT_LIMITS[key]
            return max(low, min(high, value))

        return cls(**{key: bounded(key) for key in LIMIT_RANGES})


class Policy:
    def __init__(self, config: Dict[str, Any], state_dir: Path):
        outbound = config.get("outbound") or {}
        inbound = config.get("inbound") or {}
        self.allowed_prefixes = _prefixes(outbound.get("allowed_prefixes"))
        self.blocked_prefixes = tuple(BLOCKED_PREFIXES) + tuple(_prefixes(outbound.get("extra_blocked_prefixes")))
        self.inbound_policy = str(inbound.get("policy") or "off")
        if self.inbound_policy not in INBOUND_POLICIES:
            self.inbound_policy = "off"
        allow = []
        for value in inbound.get("allowlist") or []:
            text = clean_number(str(value))
            identity = caller_identity(text)
            if identity != "unknown":
                allow.append(identity)  # E.164 entries normalised, national ones literal
        self.inbound_allowlist = tuple(dict.fromkeys(allow))
        self.limits = Limits.from_config(config.get("limits") or {})
        self.usage = UsageCounter(Path(state_dir) / "usage.json")
        self.last_dial_at = 0.0

    def check_outbound(self, number: str, now: float) -> str:
        if not E164.fullmatch(number):
            raise _number_invalid()
        if any(number.startswith(p) for p in self.blocked_prefixes):
            raise PolicyRefusal("PHONE_NUMBER_BLOCKED",
                                "This number is in a premium-rate or satellite range that the phone line never calls.")
        if not self.allowed_prefixes:
            raise PolicyRefusal("PHONE_OUTBOUND_DISABLED",
                                "Outgoing calls are off: the owner has not allowed any country prefix in the "
                                "telephony settings.")
        if not any(number.startswith(p) for p in self.allowed_prefixes):
            raise PolicyRefusal("PHONE_NUMBER_NOT_ALLOWED",
                                f"Outgoing calls are allowed only to {', '.join(self.allowed_prefixes)}.")
        self._check_monotonic_cooldown(now)
        self.usage.check(self.limits.calls_per_day, cooldown_seconds=self.limits.dial_cooldown_seconds)
        return number

    def _check_monotonic_cooldown(self, now: float) -> None:
        wait = self.limits.dial_cooldown_seconds - (now - self.last_dial_at)
        if self.last_dial_at and wait > 0:
            raise _cooldown(math.ceil(wait))

    def reserve_outbound(self, now: float) -> int:
        """After all other admission checks, debit just before passing control to the provider."""
        self._check_monotonic_cooldown(now)
        used = self.usage.reserve(self.limits.calls_per_day, cooldown_seconds=self.limits.dial_cooldown_seconds)
        self.last_dial_at = now
        return used

    def reserve_inbound(self) -> int:
        return self.usage.reserve(self.limits.calls_per_day)

    def inbound_decision(self, number: str) -> Tuple[bool, int, str]:
        """(accept, SIP status for a refusal, reason)."""
        if self.inbound_policy == "off":
            return False, 480, "inbound_off"
        try:
            self.usage.check(self.limits.calls_per_day)
        except PolicyRefusal as exc:
            return inbound_usage_refusal(exc)
        if self.inbound_policy == "allowlist":
            identity = caller_identity(number)
            if identity == "unknown" or identity not in self.inbound_allowlist:
                return False, 603, "caller_not_allowed"
        return True, 0, ""


def inbound_usage_refusal(exc: PolicyRefusal) -> Tuple[bool, int, str]:
    if exc.code == "PHONE_DAILY_LIMIT":
        return False, 486, "daily_limit"
    if exc.code == "PHONE_SETTINGS_UNAVAILABLE":
        return False, 480, "settings_unavailable"
    return False, 480, "usage_unavailable"


def _cooldown(seconds: int) -> PolicyRefusal:
    return PolicyRefusal("PHONE_COOLDOWN", f"The line allows the next call in {seconds} s.")


def _usage_unavailable() -> PolicyRefusal:
    return PolicyRefusal("PHONE_USAGE_UNAVAILABLE", "The saved phone usage could not be read or updated. "
                         "New calls need an available usage record.")


_LAST_DIAL = "last_dial_utc_ns"
_SECOND = 10 ** 9


class UsageCounter:
    """One companion owns the budget. Legacy ISO-date counts stay flat; the optional
    integer UTC dial timestamp lives beside them so old readers still see day counts.
    Legacy files cannot tell us when a dial happened before the first recorded reservation.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._seen = False

    def _read(self) -> Dict[str, int]:
        try:
            data = read_json_object(self.path, missing_ok=not self._seen)
            if data is None:
                return {}
            self._seen = True
            for key, value in data.items():
                if type(value) is not int or value < 0:
                    raise ValueError("invalid usage count")
                if key == _LAST_DIAL:
                    if not value:
                        raise ValueError("invalid last dial timestamp")
                elif _dt.date.fromisoformat(key).isoformat() != key:
                    raise ValueError("invalid usage date")
            return data
        except (OSError, ValueError, RecursionError) as exc:
            self._seen = True
            raise _usage_unavailable() from exc

    @staticmethod
    def _day(now: int) -> str:
        return _dt.date.fromtimestamp(now // _SECOND).isoformat()

    @classmethod
    def _admit(cls, data: Dict[str, int], now: int, max_calls: int, cooldown_seconds: int) -> str:
        last_dial = data.get(_LAST_DIAL)
        if cooldown_seconds and last_dial is not None:
            remaining = cooldown_seconds * _SECOND - (now - last_dial)
            if remaining > 0:
                raise _cooldown((remaining + _SECOND - 1) // _SECOND)
        day = cls._day(now)
        if data.get(day, 0) >= max_calls:
            raise PolicyRefusal("PHONE_DAILY_LIMIT", f"Today's limit of {max_calls} calls is used up.")
        return day

    def today(self) -> int:
        with self._lock:
            return self._read().get(self._day(time.time_ns()), 0)

    def check(self, max_calls: int, *, cooldown_seconds: int = 0) -> None:
        with self._lock:
            self._admit(self._read(), time.time_ns(), max_calls, cooldown_seconds)

    def reserve(self, max_calls: int, *, cooldown_seconds: int = 0) -> int:
        with self._lock:
            data = self._read()
            now = time.time_ns()
            day = self._admit(data, now, max_calls, cooldown_seconds)
            data[day] = data.get(day, 0) + 1
            if cooldown_seconds:
                data[_LAST_DIAL] = now
            try:
                write_json_atomic(self.path, data)
            except (OSError, ValueError) as exc:
                # A rename whose durability is unknown can still have debited the attempt. Never refund it.
                raise _usage_unavailable() from exc
            self._seen = True
            return data[day]
