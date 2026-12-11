"""The line's settings document: ``config.json`` in the skill's state directory.

Everything except the SIP password lives here; the password is the Settings
secret ``TELEPHONY_SIP_PASSWORD`` (``secret_fields``), which reaches only the
companion's environment. The form in the skill's settings section writes this
file; the companion re-reads it when it changes.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CONFIG_FILE = "config.json"
PASSWORD_KEY = "TELEPHONY_SIP_PASSWORD"
PROFILES = ("generic", "twilio")
MIN_TRUSTED_PREFIX = 8   # a trusted CIDR range is at most a /8 (16.7 million addresses)
INBOUND_POLICIES = ("off", "allowlist", "all")
DEFAULT_LIMITS = {"max_call_seconds": 600, "calls_per_day": 20, "dial_cooldown_seconds": 30,
                  "ring_timeout_seconds": 45}
MAX_CALL_SECONDS_CAP = 1800
LIMIT_RANGES = {"max_call_seconds": (60, MAX_CALL_SECONDS_CAP), "calls_per_day": (1, 200),
                "dial_cooldown_seconds": (5, 3600), "ring_timeout_seconds": (10, 120)}
E164 = re.compile(r"\+[1-9][0-9]{6,14}")
_SAVE_LOCK = threading.Lock()  # the host settings writer, not the read-only companion

DEFAULTS: Dict[str, Any] = {
    "provider": "sip",
    "profile": "generic",
    "sip": {"registrar": "", "port": 5060, "domain": "", "username": "", "auth_username": "",
            "display_name": "", "outbound_proxy": "", "register": True, "expires": 300, "caller_id": "",
            "dial_domain": "", "local_host": "", "local_port": 0, "trusted_sources": [], "sdp_address": "auto"},
    "outbound": {"allowed_prefixes": [], "extra_blocked_prefixes": []},
    "inbound": {"policy": "off", "allowlist": []},
    "limits": DEFAULT_LIMITS,
}

# Flat form fields <-> nested document.
FORM_FIELDS: Tuple[Tuple[str, Tuple[str, ...], str], ...] = (
    ("profile", ("profile",), "str"),
    ("registrar", ("sip", "registrar"), "str"),
    ("port", ("sip", "port"), "int"),
    ("domain", ("sip", "domain"), "str"),
    ("username", ("sip", "username"), "str"),
    ("auth_username", ("sip", "auth_username"), "str"),
    ("display_name", ("sip", "display_name"), "str"),
    ("caller_id", ("sip", "caller_id"), "str"),
    ("outbound_proxy", ("sip", "outbound_proxy"), "str"),
    ("expires", ("sip", "expires"), "int"),
    ("register", ("sip", "register"), "bool"),
    ("trusted_sources", ("sip", "trusted_sources"), "list"),
    ("allowed_prefixes", ("outbound", "allowed_prefixes"), "list"),
    ("extra_blocked_prefixes", ("outbound", "extra_blocked_prefixes"), "list"),
    ("inbound_policy", ("inbound", "policy"), "str"),
    ("inbound_allowlist", ("inbound", "allowlist"), "list"),
    ("max_call_seconds", ("limits", "max_call_seconds"), "int"),
    ("calls_per_day", ("limits", "calls_per_day"), "int"),
    ("dial_cooldown_seconds", ("limits", "dial_cooldown_seconds"), "int"),
)


def _merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


class ConfigUnavailable(ValueError):
    code = "PHONE_SETTINGS_UNAVAILABLE"


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("repeated field in state document")
    return result


def _invalid_constant(_value):
    raise ValueError("non-finite number in state document")


def read_json_object(path: Path, *, missing_ok: bool = True) -> Optional[Dict[str, Any]]:
    """Report a missing first-run file separately from a damaged or empty document."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if not missing_ok or path.is_symlink():  # a dangling state link is not a first run
            raise
        return None
    data = json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
    if not isinstance(data, dict):
        raise ValueError("expected a state document object")
    return data


def write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    """Publish once the owner-only sibling is flushed; sync the rename on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        tmp = None
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _load_document(state_dir: Path, *, missing_ok: bool = True) -> Dict[str, Any]:
    try:
        data = read_json_object(Path(state_dir) / CONFIG_FILE, missing_ok=missing_ok) or {}
        _sections(data)
    except (OSError, ValueError, RecursionError) as exc:
        raise ConfigUnavailable("The phone line settings could not be read. The saved file was left unchanged.") from exc
    return _merge(DEFAULTS, data)


def load(state_dir: Path, *, missing_ok: bool = True) -> Dict[str, Any]:
    config = _load_document(state_dir, missing_ok=missing_ok)
    try:
        validate(config)
    except ValueError as exc:
        raise ConfigUnavailable(f"The saved phone line settings are invalid: {exc}") from exc
    return config


def _save_document(state_dir: Path, config: Dict[str, Any]) -> None:
    try:
        write_json_atomic(Path(state_dir) / CONFIG_FILE, config)
    except (OSError, ValueError, RecursionError) as exc:
        raise ConfigUnavailable("Could not confirm that the phone line settings were saved.") from exc


def save(state_dir: Path, config: Dict[str, Any]) -> None:
    """Save a complete validated settings document."""
    validate(config)
    with _SAVE_LOCK:
        _load_document(state_dir)  # don't replace unreadable settings with a new document
        _save_document(state_dir, config)


def update_from_form(state_dir: Path, form: Dict[str, Any]) -> Dict[str, Any]:
    with _SAVE_LOCK:
        current = _load_document(state_dir)
        updated = from_form(current, form)
        _save_document(state_dir, updated)
        return updated


def to_form(config: Dict[str, Any]) -> Dict[str, Any]:
    form: Dict[str, Any] = {}
    for name, path, kind in FORM_FIELDS:
        value: Any = config
        for key in path:
            value = value.get(key, "") if isinstance(value, dict) else ""
        if kind == "list":
            form[name] = "\n".join(str(v) for v in value)
        elif kind == "bool":
            form[name] = bool(value)
        else:
            form[name] = str(value)
    return form


def _split_lines(text: Any) -> List[str]:
    if isinstance(text, list) and all(isinstance(item, str) for item in text):
        items = text
    elif isinstance(text, str):
        items = re.split(r"[\n,;]+", text)
    else:
        raise ValueError("must be text or a list of text values")
    return [item.strip() for item in items if item.strip()]


def from_form(current: Dict[str, Any], form: Dict[str, Any]) -> Dict[str, Any]:
    """Apply submitted form fields to ``current``; raises ValueError naming a bad field."""
    config = copy.deepcopy(current)
    known = {name for name, _, _ in FORM_FIELDS}
    unknown = set(form) - known
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    for name, path, kind in FORM_FIELDS:
        if name not in form:
            continue
        raw = form[name]
        if kind == "int":
            text = str(raw).strip()
            if not text:
                continue
            if not (text.isascii() and text.isdigit()):
                raise ValueError(f"{name} must be a whole number")
            try:
                value: Any = int(text)
            except ValueError:
                raise ValueError(f"{name} is too large") from None
        elif kind == "list":
            try:
                value = _split_lines(raw)
            except ValueError as exc:
                raise ValueError(f"{name} {exc}") from None
        elif kind == "bool":
            text = str(raw).strip().lower()
            if text not in ("true", "1", "on", "yes", "false", "0", "off", "no"):
                raise ValueError(f"{name} must be true or false")
            value = text in ("true", "1", "on", "yes")
        else:
            value = _line_text(name, raw).strip()
        target = config
        for key in path[:-1]:
            target = target.setdefault(key, {})
        target[path[-1]] = value
    validate(config)
    if config["profile"] == "twilio" and "expires" in form and str(form["expires"]).strip():
        expires = config["sip"]["expires"]
        config["sip"]["expires"] = min(max(expires, 600), 3600)
    return config


HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*\.?$")
SIP_USER = re.compile(r"^[A-Za-z0-9_.!~*'()&=+$,%-]{1,64}$")   # RFC 3261 user chars without ; ? / @ : < >
DISPLAY = re.compile(r'^[^"\\<>\x00-\x1f\x7f]{0,64}$')


def _host_ok(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
        return True
    except ValueError:
        if ":" in text or all(part.isdigit() for part in text.rstrip(".").split(".")):
            return False
        return bool(HOST.match(text))


def _hostport_ok(text: str) -> bool:
    host, colon, port = text.partition(":")
    return _host_ok(host) and (not colon or (port.isascii() and port.isdigit() and 0 < int(port) < 65536))


def _line_text(name: str, value: Any) -> str:
    if not isinstance(value, str) or len(value) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{name} must be one short line without control characters")
    return value


def _sections(config: Dict[str, Any]) -> None:
    for section in ("sip", "outbound", "inbound", "limits"):
        if section in config and not isinstance(config[section], dict):
            raise ValueError(f"{section} must be an object")


def _text_list(section: Dict[str, Any], key: str, field: str):
    values = section.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
        raise ValueError(f"{field} must be a list of text values")
    return values


def clean_number(text: str) -> str:
    return re.sub(r"[\s\-().]", "", text)


def prefix_value(text: str) -> str:
    text = clean_number(text)
    if not text.startswith("+"):
        text = "+" + text
    return text if re.fullmatch(r"\+[1-9][0-9]{0,14}", text) else ""


def _check_interval(section: Dict[str, Any], key: str, low: int, high: int) -> None:
    if key in section and (type(section[key]) is not int or not low <= section[key] <= high):
        raise ValueError(f"{key} must be a whole number from {low} to {high}")


def validate(config: Dict[str, Any]) -> None:
    """Everything that reaches SIP headers or sockets: a bad value is refused here, never at the line's start."""
    _sections(config)
    profile = config.get("profile", "generic")
    if profile not in PROFILES:
        raise ValueError("profile must be generic or twilio")
    sip = config.get("sip", {})
    for key in ("registrar", "domain", "dial_domain"):
        value = _line_text(key, sip.get(key, ""))
        if value and not _host_ok(value):
            raise ValueError(f"{key} must be a host name or an IPv4 address")
    registrar = sip.get("registrar", "")
    if profile == "twilio" and registrar and not registrar.rstrip(".").lower().endswith(".twilio.com"):
        raise ValueError("a Twilio SIP Domain registrar ends with .twilio.com, e.g. mydomain.sip.twilio.com")
    proxy = _line_text("outbound_proxy", sip.get("outbound_proxy", ""))
    if proxy and not _hostport_ok(proxy):
        raise ValueError("outbound_proxy must be an IPv4 address or host name, optionally with a port 1-65535")
    for key in ("local_host", "sdp_address"):
        value = _line_text(key, sip.get(key, ""))
        if not value or (key == "sdp_address" and value in ("auto", "local")):
            continue
        try:
            ipaddress.IPv4Address(value)
        except ValueError:
            raise ValueError(f"{key} must be an IPv4 address") from None
    _check_interval(sip, "port", 1, 65535)
    _check_interval(sip, "local_port", 0, 65535)
    if "expires" in sip and (type(sip["expires"]) is not int or sip["expires"] < 1):
        raise ValueError("expires must be a positive whole number")
    if "register" in sip and type(sip["register"]) is not bool:
        raise ValueError("register must be true or false")
    for key in ("username", "auth_username", "caller_id"):
        value = _line_text(key, sip.get(key, ""))
        if value and not SIP_USER.fullmatch(value):
            raise ValueError(f"{key} may hold letters, digits and - _ . ! ~ * ' ( ) & = + $ , % only")
    if not DISPLAY.fullmatch(_line_text("display_name", sip.get("display_name", ""))):
        raise ValueError("display_name must be at most 64 characters without quotes, backslashes or < >")
    for source in _text_list(sip, "trusted_sources", "trusted_sources"):
        text = _line_text("trusted_sources", source).strip()
        if not text:
            continue
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError:
            if not _host_ok(text):
                raise ValueError("trusted_sources entries must be IPv4 addresses, IPv4 CIDR ranges or host names")
            continue
        if not isinstance(network, ipaddress.IPv4Network):
            raise ValueError("IPv6 trusted sources are not supported (the SIP line uses IPv4 UDP)")
        if network.prefixlen < MIN_TRUSTED_PREFIX:
            raise ValueError(f"trusted source is wider than /{MIN_TRUSTED_PREFIX} and would trust a large "
                             "part of the internet; list the provider's own ranges")
    outbound, inbound = config.get("outbound", {}), config.get("inbound", {})
    for key in ("allowed_prefixes", "extra_blocked_prefixes"):
        for entry in _text_list(outbound, key, key):
            if not prefix_value(_line_text(key, entry)):
                raise ValueError(f"{key} entries must be international prefixes of 1–15 digits (e.g. +1)")
    if inbound.get("policy", "off") not in INBOUND_POLICIES:
        raise ValueError("inbound_policy must be off, allowlist or all")
    for entry in _text_list(inbound, "allowlist", "inbound_allowlist"):
        number = clean_number(_line_text("inbound_allowlist", entry))
        if number.startswith("00"):
            number = "+" + number[2:]
        if not E164.fullmatch(number) and not re.fullmatch(r"(?!00)[0-9]{1,32}", number):
            raise ValueError("inbound_allowlist entries must be international numbers or literal national digits")
    for key, (low, high) in LIMIT_RANGES.items():
        _check_interval(config.get("limits", {}), key, low, high)


def fingerprint(config: Dict[str, Any]) -> str:
    return json.dumps(config, sort_keys=True)
