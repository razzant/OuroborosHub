"""Free provider reads. Only typed, explicitly selected fields leave this module."""
import importlib
import json
import math
import os
import re
import ssl
import stat
import time
from http.client import HTTPException
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request

DEFAULT_RETRY_S = 60  # Only when a 429 names no readable Retry-After.
ACCESS_REFUSALS = {"key_rejected", "api_key_invalid", "key_expired", "not_management_key", "forbidden"}
BUNDLE_ERRORS = {
    "ca_bundle_unreadable": "Extra certificate bundle could not be read",
    "ca_bundle_invalid": "Extra certificate bundle holds no PEM certificate",
    "ca_bundle_der": "Extra certificate bundle is binary (DER): convert it to PEM",
    "ca_bundle_changed": "Extra certificate bundle changed while it was read",
}
MONEY_FIELDS = ("limit_usd", "remaining_usd", "spend_usd")
WINDOWS = (("day", "_daily"), ("week", "_weekly"), ("month", "_monthly"), ("lifetime", ""))
BUDGET_SCOPES = ("key_limit", "workspace", "guardrail", "workspace_limit", "guardrail_limit",
                 "guardrail_budget", "workspace_budget", "organization", "budget", "member", "api_key",
                 "workspace_default_member", "workspace_default_key")
ACL_SCAN_LIMIT = 512

URLS = {
    "openrouter": {"key": "https://openrouter.ai/api/v1/key", "credits": "https://openrouter.ai/api/v1/credits"},
    "openai": {"models": "https://api.openai.com/v1/models", "costs": "https://api.openai.com/v1/organization/costs"},
    "anthropic": {"models": "https://api.anthropic.com/v1/models?limit=1",
                  "usage": "https://api.anthropic.com/v1/organizations/usage_report/messages"},
    "xai": {"api_key": "https://api.x.ai/v1/api-key"},
    "gemini": {"models": "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"},
    "deepseek": {"balance": "https://api.deepseek.com/user/balance"},
}
INVALID_KEY_READS = {URLS["gemini"]["models"]: "gemini", URLS["xai"]["api_key"]: "xai"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Oversized(ValueError):
    """A response larger than this widget reads: a fixed cap, not a passing failure."""


class BundleError(Exception):
    """The extra certificate bundle cannot serve. ``reason`` says why; nothing names the path."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _bundle_identity(cafile):
    """The ordinary-file identity the core's CA reader compares around its reads.

    Anything but a regular file — missing, a folder, a device or pipe whose read could block —
    is unreadable here, as a plain open would refuse it.
    """
    info = os.stat(cafile)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"not a regular file: {cafile}")
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def https_context(bundle):
    """urllib's default HTTPS trust with the bundle's certificates added, built anew for each request.

    No bundle returns None: urllib then builds its own default handler exactly as without the setting.
    The path is expanded once, and the file is read as OpenSSL reads a CA file and counted alone, as
    the core counts it. Every read must see one ordinary file revision: the identity is compared
    around them, so a file swapped while it is being read is refused instead of silently accepted
    as a context mixing revisions. A file that cannot be read or adds no certificate also stops the
    request: the default trust alone would only repeat the failure it was set to cure. The caller
    builds it before read(), off its own lock, so nothing else waits on the file.
    """
    if not bundle:
        return None
    try:
        cafile = Path(bundle).expanduser()
        before = _bundle_identity(cafile)
    except (OSError, RuntimeError, ValueError):  # Unreadable file, unresolved home, or NUL in the path.
        raise BundleError("ca_bundle_unreadable") from None
    der = False
    try:
        with open(cafile, "rb") as file:
            der = re.match(rb"\x30[\x81-\x84]", file.read(2)) is not None  # An ASN.1 SEQUENCE: DER, never PEM.
        counted = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        counted.load_verify_locations(cafile=cafile)
        if not counted.cert_store_stats()["x509"]:
            raise BundleError("ca_bundle_invalid")
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=cafile)
    except ssl.SSLError:
        raise BundleError("ca_bundle_der" if der else "ca_bundle_invalid") from None
    except (OSError, ValueError):
        raise BundleError("ca_bundle_unreadable") from None
    try:
        after = _bundle_identity(cafile)
    except (OSError, ValueError):
        after = None
    if after != before:
        # A concurrent writer replaced the file between these reads; the next request re-reads it.
        raise BundleError("ca_bundle_changed")
    # As http.client prepares its own default context for HTTP/1.1.
    context.set_alpn_protocols(["http/1.1"])
    if context.post_handshake_auth is not None:
        context.post_handshake_auth = True
    return context


def _host(module, function):
    """The host's own answer (its process, its settings), or None when it cannot be asked."""
    try:
        return getattr(importlib.import_module("ouroboros." + module), function)()
    except ImportError:
        return None
    except AttributeError:
        return None


def tls_reason(error):
    """'tls_untrusted' for a certificate the trust store refuses, raised directly or wrapped by urllib's URLError,
    else None. (An SSLError's own `reason` is a string, so the error itself is checked first.)"""
    return "tls_untrusted" if any(isinstance(e, ssl.SSLCertVerificationError)
                                  for e in (error, getattr(error, "reason", None))) else None


def http(url, headers, timeout, cap=1024 * 1024, *, context=None):
    end = time.monotonic() + timeout
    try:
        no_proxy = _host("utils", "transport_no_proxy")
    except Exception:  # The widget cannot ask the host: keep the direct transport.
        no_proxy = None
    proxies = ProxyHandler() if no_proxy is False else ProxyHandler({})
    opener = build_opener(NoRedirect(), proxies, *([HTTPSHandler(context=context)] if context else []))
    try:
        response = opener.open(Request(url, headers=headers), timeout=timeout)
    except HTTPError as error:
        with error:
            # Preserve the HTTP result even if its optional error body cannot be read.
            hints = {}
            kind = INVALID_KEY_READS.get(url)
            if error.code in (401, 403) or (error.code == 400 and kind):
                try:
                    body = bytearray()
                    while len(body) < 4096 and time.monotonic() < end:
                        chunk = error.read1(4096-len(body))
                        if not chunk:
                            break
                        body.extend(chunk)
                    if error.code == 400:
                        hints = {"api_key_invalid": invalid_key(kind, json.loads(body))}
                    else:
                        hints = scope_hints(body.decode("utf-8", errors="replace"))
                except (OSError, ValueError, HTTPException, RecursionError):
                    pass
            return error.code, hints, {"retry-after": error.headers.get("Retry-After")}
    with response:
        status = response.status
        chunks = bytearray()
        while len(chunks) <= cap:
            chunk = response.read1(65536)
            if time.monotonic() >= end:
                raise TimeoutError
            if not chunk:
                break
            chunks.extend(chunk)
        data = bytes(chunks)
        if len(data) > cap:
            raise Oversized("oversized response")
        # Select metadata on the response side. Never propagate arbitrary headers.
        rates = {k.lower(): v for k, v in response.headers.items()
                 if k.lower().startswith(("x-ratelimit-", "anthropic-ratelimit-"))}
        try:
            return status, json.loads(data), rates
        except (ValueError, RecursionError):
            return status, None, {}


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def seconds(value):
    if not isinstance(value, str) or len(value) > 128:
        return None
    try:
        if value.endswith(("Z", "z")):
            value = value[:-1] + "+00:00"
        # Python 3.10's fromisoformat accepts only 3 or 6 fractional digits.
        value = re.sub(r"\.([0-9]+)(?=[+-][0-9]{2}:[0-9]{2}$)",
                       lambda m: "." + m[1][:6].ljust(6, "0"), value)
        dt = datetime.fromisoformat(value)
        return dt.timestamp() if dt.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def number(v):
    if isinstance(v, (int, float, str)) and not isinstance(v, bool):
        try:
            n = float(v)
            if math.isfinite(n):
                return n
        except (ValueError, OverflowError):
            pass
    return None


def budget(d):
    money = optional_numbers(d, MONEY_FIELDS)
    if "spend_usd" in money:
        money["spent_usd"] = money.pop("spend_usd")
    resets = seconds(d.get("resets_at"))
    interval = d.get("reset_interval")
    if interval is None and "reset_interval" in d:
        interval = "lifetime"
    elif interval not in ("daily", "weekly", "monthly", "lifetime"):
        interval = None
    return {**money,
            "includes_byok": d.get("include_byok") if isinstance(d.get("include_byok"), bool) else None,
            "scope": d.get("scope") if d.get("scope") in BUDGET_SCOPES else None,
            "interval": interval,
            "resets_at": timestamp(resets) if resets is not None else None}


def spend(data, prefix):
    values = optional_numbers(data, (prefix + suffix for _, suffix in WINDOWS))
    return {field + "_usd": values[prefix + suffix] for field, suffix in WINDOWS if prefix + suffix in values}


def optional_numbers(data, keys):
    """Missing, null, and zero differ. A present malformed number is not a reading."""
    if not isinstance(data, dict):
        raise ValueError("invalid numeric object")
    result = {}
    for key in keys:
        if key in data:
            result[key] = number(data[key])
            if data[key] is not None and result[key] is None:
                raise ValueError("invalid numeric value")
    return result


def object_list(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("invalid list of records")
    return value


def scope_hints(value):
    words = value.lower()
    return {"missing_usage_scope": "missing scopes: api.usage.read" in words,
            "admin_key_required": "admin api requires an admin api key" in words,
            # OpenRouter management keys (guides/overview/auth/management-api-keys): booleans only.
            "key_expired": "api key expired" in words,
            "not_management_key": "only management keys" in words,
            "workspace_scoped": "is scoped to a workspace" in words}


def invalid_key(kind, body):
    """Only classify advertised invalid-key forms; never forward the error text."""
    if not isinstance(body, dict):
        return False
    error = body.get("error")
    error = error if isinstance(error, dict) else {}
    if kind == "xai":
        return "api_key_invalid" in (body.get("code"), error.get("code"))
    if kind == "gemini":
        details = error.get("details")
        return ((isinstance(details, list) and any(isinstance(d, dict) and d.get("reason") == "API_KEY_INVALID"
                                                    for d in details[:32]))
                or (error.get("status") == "INVALID_ARGUMENT"
                    and error.get("message") == "API key not valid. Please pass a valid API key."))
    return False


def retry_at(value, now):
    """When a 429 allows the next attempt: the provider's Retry-After as sent (seconds or an HTTP date; a past
    date means a second). Only a missing or unreadable value, or one no timestamp can hold, waits the
    local minute. Never raises."""
    try:
        if not isinstance(value, str) or len(value) > 100:
            raise ValueError
        if value.isascii() and value.isdecimal():
            delay = int(value)
        else:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                raise ValueError
            delay = math.ceil(dt.timestamp() - now)
        return timestamp(now + max(1, delay))
    except (ValueError, TypeError, OverflowError, OSError):
        return timestamp(now + DEFAULT_RETRY_S)


def model_list_rates(kind, headers):
    facts = []
    if kind not in ("openai", "anthropic"):
        return facts
    for unit in ("requests", "tokens", "input-tokens", "output-tokens"):
        for field in ("limit", "remaining", "reset"):
            name = (f"x-ratelimit-{field}-{unit}" if kind == "openai"
                    else f"anthropic-ratelimit-{unit}-{field}")
            raw = headers.get(name)
            if not isinstance(raw, str) or len(raw) > 48:
                continue
            if field == "reset":
                instant = seconds(raw)
                if instant is not None:
                    value = timestamp(instant)
                elif re.fullmatch(r"(?:[0-9]{1,8}(?:\.[0-9]{1,3})?(?:ms|d|h|m|s)){1,5}", raw):
                    value = raw
                else:
                    continue
            elif re.fullmatch(r"[0-9]{1,12}", raw):
                value = str(int(raw))
            else:
                continue
            facts.append({"label": f"Model list · {unit.replace('-', ' ')} {field}", "value": value})
    return facts


def own_budget(layers, legacy):
    own = None
    for raw, parsed in layers:
        # An assigned guardrail can be scoped to an API key without being its own cap.
        if parsed["scope"] != "key_limit" or any(raw.get(k) is not None for k in ("guardrail_id", "budget_id")):
            continue
        if "limit_usd" not in parsed and parsed.get("remaining_usd") is None:
            continue
        if legacy is not None and (("limit_usd" in legacy and parsed.get("limit_usd") != legacy["limit_usd"]) or any(
                legacy.get(k) is not None and parsed.get(k) != legacy[k]
                for k in ("remaining_usd", "interval", "includes_byok"))):
            continue
        if own is not None and raw != own[0]:
            return None  # The evidence does not pick between multiple candidates.
        own = raw, parsed
    return own


def key_data(d):
    usage, byok = spend(d, "usage"), spend(d, "byok_usage")
    legacy = {target: d[source] for source, target in (("limit", "limit_usd"), ("limit_remaining", "remaining_usd"),
              ("limit_reset", "reset_interval"), ("include_byok_in_limit", "include_byok")) if source in d}
    limit = budget(dict(scope="key_limit", **legacy)) if "limit_usd" in legacy or legacy.get("remaining_usd") is not None else None
    effective = d.get("effective_budget")
    parsed_effective = budget(effective) if effective is not None else None
    layers = [(raw, budget(raw)) for raw in object_list(d["budgets"])] if d.get("budgets") is not None else []
    own = own_budget(layers + ([(effective, parsed_effective)] if parsed_effective is not None else []), limit)
    own_raw = None
    if own is not None:
        own_raw, limit = own
    if limit is not None:
        if "spent_usd" not in limit and limit.get("limit_usd") is not None and limit.get("remaining_usd") is not None:
            limit["spent_usd"] = number(limit["limit_usd"] - limit["remaining_usd"])
        if limit.get("limit_usd") is None and "limit" in d and d["limit"] is None:
            limit["no_limit"] = True
    extra = [parsed for raw, parsed in layers if raw != effective and raw != own_raw]
    f = d.get("free_model_daily_requests")
    free = optional_numbers(f, ("used", "limit", "remaining")) if f is not None else {}
    if not (limit is not None or any(row.get("limit_usd") is not None or row.get("remaining_usd") is not None
            for row in extra + [parsed_effective or {}])
            or any(n is not None for n in (*usage.values(), *byok.values(), *free.values()))):
        raise ValueError("invalid key response")
    facts = []
    for key, label in (("is_free_tier", "Free tier"), ("is_management_key", "Management key"),
                       ("is_provisioning_key", "Provisioning key")):
        if isinstance(d.get(key), bool):
            facts.append({"label": label, "value": "Yes" if d[key] else "No"})
    if "expires_at" in d and (d["expires_at"] is None or seconds(d["expires_at"]) is not None):
        facts.append({"label": "Expires", "value": "Never" if d["expires_at"] is None else timestamp(seconds(d["expires_at"]))})
    regions = d.get("allowed_data_regions")
    # /key documents global, europe and us; the older short forms stay readable.
    regions = [v for v in regions if v in ("global", "europe", "us", "eu", "us-east", "us-west")] if isinstance(regions, list) else []
    if regions:
        facts.append({"label": "Data regions", "value": ", ".join(regions)})
    return {"key_limit": limit, "budgets_extra": extra,
            **({"effective_budget": parsed_effective} if parsed_effective is not None and effective != own_raw else {}),
            "facts": facts, "provider_spend": dict(calendar="utc", week_start="monday", **usage, byok=byok) if usage or byok else None,
            "free_requests": dict(interval="daily", **free) if f is not None else None}


def decode(kind, endpoint, body):
    if not isinstance(body, dict) or "error" in body or body.get("type") == "error":
        raise ValueError("invalid response")
    if endpoint == "key":
        d = body["data"]
        return key_data(d), d.get("organization_id") if isinstance(d.get("organization_id"), str) else None
    if endpoint == "credits":
        d = body["data"]
        values = optional_numbers(d, ("total_credits", "total_usage"))
        if not any(v is not None for v in values.values()):
            raise ValueError("invalid credits response")
        credits = {"state": "ok", "scope": "account", "shared_with": []}
        for src, dst in (("total_credits", "total_usd"), ("total_usage", "used_usd")):
            if src in values:
                credits[dst] = values[src]
        if all(v is not None for v in (credits.get("total_usd"), credits.get("used_usd"))):
            credits["remaining_usd"] = number(credits["total_usd"] - credits["used_usd"])
        # Credit on active grants (optional fields) is separate from bought credit, may expire or be limited to some
        # uses, and is not counted here. While some may be left, the bought remainder is not all the account has.
        granted, spent = number(d.get("grant_credits")), number(d.get("grant_usage"))
        if granted is not None and granted > 0 and (spent is None or spent < granted):
            credits["uncounted_grants"] = True
        return {"credits": credits}, None
    facts = []
    def fact(label, value):
        if value is not None:
            facts.append({"label": label, "value": str(value)})
    if endpoint == "models":
        models = object_list(body.get("models" if kind == "gemini" else "data"))
        field = "name" if kind == "gemini" else "id"
        if any(not isinstance(m.get(field), str) or not m[field].strip() for m in models):
            raise ValueError("invalid model list")
        if kind == "openai" or (kind == "anthropic" and body.get("has_more") is False) or (kind == "gemini" and not body.get("nextPageToken")):
            fact("Models listed", len(models))
        return {"facts": facts}, None
    if endpoint == "api_key":
        scopes = body.get("acls")
        if isinstance(scopes, list):
            seen = scopes[:ACL_SCAN_LIMIT]
            allowed = [s for s in ("api-key:model:*", "api-key:endpoint:*") if s in seen]
            if allowed:
                fact("Scopes", ", ".join(allowed))
            for unit in ("model", "endpoint"):
                prefix = f"api-key:{unit}:"
                count = len({s for s in seen if isinstance(s, str) and s.startswith(prefix)
                             and len(s) > len(prefix) and s != prefix + "*"})
                if count:
                    fact(f"Specific {unit} scopes", f"At least {count}" if len(scopes) > len(seen) else count)
        flags = [body.get(k) for k in ("team_blocked", "api_key_blocked", "api_key_disabled")]
        if not any(isinstance(f, bool) for f in flags):
            raise ValueError("invalid key flags")
        for k, flag in zip(("Team blocked", "Key blocked", "Key disabled"), flags):
            if isinstance(flag, bool):
                fact(k, "Yes" if flag else "No")
        blocked = True if any(f is True for f in flags) else (False if all(f is False for f in flags) else None)
        return {"facts": facts, "blocked": blocked}, None
    if endpoint == "balance":
        available = body.get("is_available")
        balances = []
        if not isinstance(available, bool):
            raise ValueError("missing balance availability")
        for b in object_list(body["balance_infos"]):
            currency = b.get("currency")
            amounts = optional_numbers(b, ("total_balance", "granted_balance", "topped_up_balance"))
            if currency not in ("USD", "CNY") or amounts.get("total_balance") is None:
                raise ValueError("invalid native balance")
            balances.append({"currency": currency, **amounts})
        return {"balances": balances, "is_available": available}, None
    if endpoint in ("costs", "usage"):
        for bucket in object_list(body["data"])[:1]:
            if endpoint == "costs":
                since = number(bucket.get("start_time"))
                until = number(bucket.get("end_time"))
            else:
                since, until = seconds(bucket.get("starting_at")), seconds(bucket.get("ending_at"))
            if since is None or until is None or until <= since:
                raise ValueError("missing usage bucket bounds")
            period = timestamp(since) + " to " + timestamp(until)
            fact("First returned bucket", period)
            for r in object_list(bucket["results"]):
                if endpoint == "costs":
                    amount = r.get("amount")
                    money = optional_numbers(amount, ("value",))
                    currency = amount.get("currency")
                    if not isinstance(currency, str) or not re.fullmatch(r"[a-zA-Z]{3}", currency) or money.get("value") is None:
                        raise ValueError("invalid organization cost")
                    unit = currency.upper()
                    fact("Bucket organization cost (" + unit + ")", money["value"])
                else:
                    counts = optional_numbers(r, ("uncached_input_tokens", "cache_read_input_tokens", "output_tokens"))
                    if not any(v is not None for v in counts.values()):
                        raise ValueError("invalid usage counts")
                    for k, count in counts.items():
                        fact("Bucket organization " + k.replace("_", " "), count)
        return {"facts": facts}, None
    raise ValueError("unsupported metadata response")


def read(kind, key, endpoint, now, timeout, trust=None):
    url = URLS[kind][endpoint]
    if endpoint == "costs":
        url += "?" + urlencode({"start_time": int(now-86400), "limit": 1})
    if endpoint == "usage":
        url += "?" + urlencode({"starting_at": timestamp(now-86400), "limit": 1})
    headers = {"Authorization": "Bearer " + key}
    if kind == "anthropic":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    elif kind == "gemini":
        headers = {"x-goog-api-key": key}
    started = time.monotonic()
    attempt = {"attempt_at": timestamp(now), "status": None, "reason": None, "retry_at": None}
    fields, account = {}, None
    try:
        if isinstance(trust, BundleError):
            raise trust
        status, body, response_headers = http(url, headers, timeout, context=trust)
        response_headers = response_headers or {}
        retry = response_headers.get("retry-after")
        attempt["status"] = status
        if status == 200:
            try:
                fields, account = decode(kind, endpoint, body)
            except (ValueError, KeyError, TypeError, OSError, OverflowError):
                attempt["reason"] = "invalid_response"
            if endpoint == "models":
                rates = model_list_rates(kind, response_headers)
                if not attempt["reason"]:
                    fields["facts"].extend(rates)
                    fields["reported_model_list_rates"] = bool(rates)
        else:
            reason = {401: "key_rejected", 402: "payment_required", 403: "forbidden", 429: "rate_limited"}.get(status, "provider_error")
            if status == 400 and url in INVALID_KEY_READS and isinstance(body, dict) and (
                    body.get("api_key_invalid") is True or invalid_key(kind, body)):
                reason = "api_key_invalid"
            if status in (401, 403) and endpoint in ("usage", "costs") and isinstance(body, dict):
                # Provider scope evidence is separate from the actual HTTP refusal.
                hints = scope_hints(str(body.get("error", ""))[:4096])
                if endpoint == "costs" and (body.get("missing_usage_scope") is True or hints["missing_usage_scope"]):
                    attempt["scope_hint"] = "api.usage.read"
                if endpoint == "usage" and (body.get("admin_key_required") is True or hints["admin_key_required"]):
                    attempt["scope_hint"] = "admin_or_org_key"
            attempt["reason"] = reason
            if status == 429:
                attempt["retry_at"] = retry_at(retry, now + (time.monotonic() - started))
    except BundleError as error:
        attempt["reason"] = error.reason
    except TimeoutError:
        attempt["reason"] = "request_timeout"
    except URLError as error:
        attempt["reason"] = tls_reason(error) or (
            "request_timeout" if isinstance(error.reason, TimeoutError) else "unreachable")
    except OSError as error:
        attempt["reason"] = tls_reason(error) or "unreachable"
    except HTTPException:
        attempt["reason"] = "provider_error"
    except Oversized:
        attempt["reason"] = "response_cap"
    except (ValueError, RecursionError):
        attempt["reason"] = "invalid_response"
    elapsed = time.monotonic() - started
    attempt["latency_ms"] = round(elapsed * 1000)
    if elapsed > timeout and not attempt["reason"]:
        attempt["reason"] = "request_timeout"
        return attempt, {}, None
    if not attempt["reason"]:
        attempt["ok_at"] = timestamp(now + elapsed)
        attempt["read_started_at"] = attempt["attempt_at"]
    return attempt, fields, account
