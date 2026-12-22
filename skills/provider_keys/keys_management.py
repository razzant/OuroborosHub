"""Read-only OpenRouter management-key reads: credits, API keys, BYOK credentials and activity.

Only GET to fixed URLs. Pagination stays inside the caller's timeout; a 429 stops the reads behind it. /keys and /byok without
workspace_id answer for one workspace only, so each refresh lists the account's workspaces once
(/workspaces, organization keys only) and reads both lists per workspace. The caller prepares trust and rechecks the key before
every GET: once the binding is gone, no further request starts. A 429 on any of the shared list reads
(/workspaces, /keys, /byok) fences all of them for this key until its Retry-After (Fence). Only typed, selected fields
leave: names pass safe_text; key hashes, masked key labels, credential and workspace ids never leave.
"""
import datetime
import hashlib
import hmac
import json
import math
import re
import threading
import time
from urllib.error import URLError
from urllib.parse import urlencode

from . import keys_adapters as adapters
from .keys_settings import safe_text

BASE = "https://openrouter.ai/api/v1/"
URLS = {"credits": BASE + "credits", "keys": BASE + "keys", "byok": BASE + "byok", "activity": BASE + "activity"}
URLS_ALL = {**URLS, "workspaces": BASE + "workspaces"}
PAGE = 100            # /byok and /workspaces document limit 1..100; /keys has offset only.
MAX_PAGES = 10
PAGE_CAP = 1024 * 1024
ACTIVITY_CAP = 4 * 1024 * 1024
RESETS = ("daily", "weekly", "monthly")
UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,47}(?:/[a-z0-9][a-z0-9._-]{0,47})?")
DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
SEP = re.compile(r"\s*[·|]\s*")
AMOUNT = (re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?"),
          re.compile(r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s?(?:\$|USD|usd)"))
DAY = re.compile(r"(\d{1,2})(?:\.(\d{1,2}))?")
HASH = re.compile(r"[0-9a-f]{64}")


def parse_name(name):
    """`<anything> · $500 · 15` -> (500.0, 15). Each token must be wholly an amount or a day."""
    if not isinstance(name, str) or len(name) > 200:
        return None, None
    tokens = [t for t in SEP.split(name.strip()) if t]
    if len(tokens) < 2:
        return None, None
    amounts, days = [], []
    for token in tokens:
        for pattern in AMOUNT:
            m = pattern.fullmatch(token)
            if m:
                amounts.append(float(m[1].replace(",", "") + ("." + m[2] if m[2] else "")))
                break
        else:
            m = DAY.fullmatch(token)
            if m and 1 <= int(m[1]) <= 31 and (m[2] is None or 1 <= int(m[2]) <= 12):
                days.append(int(m[1]))
    amount = amounts[0] if len(amounts) == 1 and amounts[0] > 0 else None
    day = days[0] if len(days) == 1 else None
    return amount, day


def _number(row, field):
    values = adapters.optional_numbers(row, (field,))
    return values.get(field)


def _secrets(key, peers):
    return [s for s in (key, *peers) if s]


def _name(value, key, peers):
    return safe_text(value.strip() if isinstance(value, str) else value, _secrets(key, peers), None)


def _named(value, key, peers):
    """A key's name if it may be shown, and whether the filter kept one back: that key is not an unnamed one."""
    name = _name(value, key, peers)
    return {"name": name, "name_hidden": name is None and isinstance(value, str) and bool(value.strip())}


def key_hash(secret):
    """OpenRouter's key hash as documented (OAuth guide: SHA-256 of the key, lower-case hex; the `hash` of /keys and
    `api_key_hash` of activity). Computed and compared inside this route only; never stored or returned."""
    return hashlib.sha256(secret.encode()).hexdigest() if secret else ""


def _owned(row, hashes):
    """Per regular key: True when this row's hash is that key's; None for every key when the row names no readable
    hash. The masked label is not evidence: two keys can share its visible ends."""
    h = row.get("hash")
    if not (isinstance(h, str) and HASH.fullmatch(h)):
        return [None] * len(hashes)
    return [bool(x) and hmac.compare_digest(h, x) for x in hashes]


def decode_key(row, key, peers, hashes=()):
    windows = {}
    for window, suffix in (("day", "_daily"), ("week", "_weekly"), ("month", "_monthly")):
        windows[window] = {"usage_usd": _number(row, "usage" + suffix),
                           "byok_usd": _number(row, "byok_usage" + suffix)}
    reset = row.get("limit_reset")
    expires = adapters.seconds(row.get("expires_at"))
    own = _owned(row, hashes)
    return {
        **_named(row.get("name"), key, peers),
        "disabled": row.get("disabled") if isinstance(row.get("disabled"), bool) else None,
        "limit_usd": _number(row, "limit"), "remaining_usd": _number(row, "limit_remaining"),
        "no_limit": "limit" in row and row["limit"] is None,
        # A null reset is OpenRouter saying "never"; an absent or unknown one is not said.
        "reset": reset if reset in RESETS else "never" if "limit_reset" in row and reset is None else None,
        "includes_byok": row.get("include_byok_in_limit") if isinstance(row.get("include_byok_in_limit"), bool) else None,
        "expires_at": adapters.timestamp(expires) if expires is not None else None,
        "ouroboros": None if not hashes or None in own else any(own),
        "peer": own.index(True) if True in own else None,  # which regular key; not published (keys_snapshot)
        **windows,
    }


def decode_keys(rows, key, peers, hashes=()):
    """(keys, per regular key True/False/None, rows that could not be read). True: a row carries its hash. False:
    every row was read and none does. None: a row without a readable hash, or an unreadable row, leaves it open.
    One unreadable row costs only itself."""
    out, found, unsure, unreadable = [], [False] * len(hashes), False, 0
    for row in rows:
        try:
            out.append(decode_key(row, key, peers, hashes))
        except (ValueError, TypeError, OverflowError, OSError):
            unreadable += 1
            continue
        own = _owned(row, hashes)
        if None in own:
            unsure = True
        else:
            found = [a or b for a, b in zip(found, own)]
    listed = tuple(True if f else None if unsure or unreadable else False for f in found)
    return out, listed, unreadable


def decode_byok(rows, key, peers):
    """A provider slug may name a second slot of one provider (`anthropic/2`, `amazon-bedrock/claude-on-aws`).
    A slug this widget cannot read keeps its row, as provider None. `scope` is "global" for workspace_id null
    (OpenRouter: a global credential, not the default workspace), "workspace" for a workspace id; ids never leave."""
    out = []
    for row in rows:
        provider = row.get("provider")
        if not isinstance(provider, str) or not SLUG.fullmatch(provider):
            provider = None
        ws = row.get("workspace_id", "absent")
        scope = "global" if ws is None else "workspace" if isinstance(ws, str) and UUID.fullmatch(ws) else None
        raw = row.get("name")
        amount, day = parse_name(raw)
        out.append({"provider": provider, **_named(raw, key, peers), "amount_usd": amount,
                    "renew_day": day, "scope": scope,
                    "disabled": row.get("disabled") if isinstance(row.get("disabled"), bool) else None})
    return out


def decode_activity(rows, key, peers):
    """Sum rows per (UTC date, provider). Model and endpoint detail is not kept."""
    sums = {}
    for row in rows:
        date = row.get("date")
        m = DATE.fullmatch(date[:10]) if isinstance(date, str) else None
        if not m:
            raise ValueError("invalid activity date")
        calendar_date(m)  # 2026-02-30 is not a day: the whole report is unreadable, not silently short
        provider = _name(row.get("provider_name"), key, peers) or "Provider not reported"
        usage, byok = _number(row, "usage"), _number(row, "byok_usage_inference")
        cell = sums.setdefault((m[0], provider), [0.0, 0.0, 0, 0])
        if usage is not None:
            cell[0] += usage
        else:
            cell[2] += 1
        if byok is not None:
            cell[1] += byok
        else:
            cell[3] += 1
    return [{"date": d, "provider": p, "usage_usd": round(v[0], 6), "byok_usd": round(v[1], 6),
             "usage_missing": v[2], "byok_missing": v[3]} for (d, p), v in sorted(sums.items())]


def calendar_date(m):
    return datetime.date(int(m[1]), int(m[2]), int(m[3]))


class Unbound(Exception):
    """The guard saw access closed or the key removed, rotated or no longer granted: start nothing more."""


class Stop(Exception):
    """Why a list ended short without an error. page_cap: more pages than this widget reads (MAX_PAGES); offsets
    shift as keys are created and deleted, so no continuation is kept and Refresh will not reach the rest.
    inconsistent_paging: a repeated or empty page before a proven end."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Fence:
    """One management key's Retry-After for its shared list reads (/workspaces, /keys, /byok). The first 429 sets it,
    a later one only moves it later; while it holds, no further GET of those lists starts, in parallel reads of this
    refresh included. Board carries it into the next refresh through both endpoints' retry_at. A new key is a new
    binding with its own fence."""

    def __init__(self, until=None):
        self.lock = threading.Lock()
        self.until = until

    def hold(self, headers):
        at = adapters.seconds(adapters.retry_at((headers or {}).get("retry-after"), time.time()))
        with self.lock:
            if at is not None and (self.until is None or at > self.until):
                self.until = at

    def refusal(self):
        """The 429 a fenced GET stands for, without sending it: Retry-After is what is left of the fence."""
        with self.lock:
            left = None if self.until is None else self.until - time.time()
        return None if left is None or left <= 0 else (429, {}, {"retry-after": str(max(1, math.ceil(left)))})


def _get(url, key, end, cap, prepare=None, fence=None):
    held = fence.refusal() if fence is not None else None
    if held is not None:
        raise Refused(*held)
    if end - time.monotonic() <= 0:
        raise TimeoutError
    trust = prepare() if prepare is not None else None
    # Another list can receive a 429 while this one prepares TLS.
    held = fence.refusal() if fence is not None else None
    if held is not None:
        raise Refused(*held)
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    if isinstance(trust, adapters.BundleError):
        raise trust
    status, body, headers = adapters.http(url, {"Authorization": "Bearer " + key}, remaining, cap=cap, context=trust)
    if status == 429 and fence is not None:
        fence.hold(headers)
    return status, body, headers


def _page(body):
    if not isinstance(body, dict) or "error" in body:
        raise ValueError("invalid response")
    return body


class Refused(Exception):
    """A non-200 answer: (status, hints, headers) stay inside this module and read()."""

    def __init__(self, status, hints, headers):
        super().__init__(status)
        self.answer = status, hints, headers


def _total(body):
    total = body.get("total_count")
    return total if isinstance(total, int) and not isinstance(total, bool) and total >= 0 else None


TRANSPORT = (TimeoutError, OSError, adapters.HTTPException)
UNREADABLE = (ValueError, KeyError, TypeError, RecursionError)


def problem_code(problem):
    """A safe code for why one list read stopped: no status text, body, workspace id or key."""
    if isinstance(problem, Refused):
        return {401: "key_rejected", 403: "forbidden", 404: "not_found", 429: "rate_limited"}.get(
            problem.answer[0], "provider_error")
    if isinstance(problem, Stop):
        return problem.code
    if isinstance(problem, adapters.BundleError):
        return problem.reason
    if isinstance(problem, TimeoutError) or (isinstance(problem, URLError) and isinstance(problem.reason, TimeoutError)):
        return "timeout"
    if isinstance(problem, adapters.Oversized):
        return "response_cap"
    tls = adapters.tls_reason(problem)  # before UNREADABLE: ssl.SSLCertVerificationError is also a ValueError
    if tls:
        return tls
    if isinstance(problem, UNREADABLE):
        return "unreadable"
    return "transport"


def _mark(endpoint, row):
    """Identity for deduplication: the key hash or credential id; without one, the row's whole content."""
    ident = row.get("hash") if endpoint == "keys" else row.get("id")
    if isinstance(ident, str) and ident:
        return "id:" + ident
    return "row:" + json.dumps(row, sort_keys=True, default=str)


def _paged(endpoint, key, end, workspace=None, prepare=None, fence=None):
    """One list in one scope: (rows, complete, problem). Rows already read are kept when a later page fails,
    unreadable or oversized included; `problem` is the Refused answer or exception that stopped it. Unbound
    is neither: the guard's stop leaves the whole read. Complete only on a fact: /byok reaching its
    total_count (or, without one, a short page); /keys, which documents no total, an empty page. A repeated
    or empty page before that point ends the read as incomplete."""
    rows, seen, offset = [], set(), 0
    for _ in range(MAX_PAGES):
        if endpoint == "keys":
            query = {"include_disabled": "true", "include_expired": "true", "offset": offset}
        else:
            query = {"limit": PAGE, "offset": offset}
        if workspace:
            query["workspace_id"] = workspace
        try:
            status, body, headers = _get(URLS[endpoint] + "?" + urlencode(query), key, end, PAGE_CAP, prepare, fence)
        except Refused as held:
            return rows, False, held
        except TRANSPORT + UNREADABLE + (adapters.BundleError,) as error:
            return rows, False, error
        if status != 200:
            return rows, False, Refused(status, body, headers)
        try:
            body = _page(body)
            data = adapters.object_list(body["data"])
        except UNREADABLE as error:
            return rows, False, error
        fresh = []
        for row in data:
            mark = _mark(endpoint, row)
            if mark not in seen:
                seen.add(mark)
                fresh.append(row)
        rows.extend(fresh)
        offset += len(data)
        if endpoint == "keys":
            if not data:
                return rows, True, None
            if not fresh:
                return rows, False, Stop("inconsistent_paging")
            continue
        total = _total(body)
        if total is not None:
            if len(seen) >= total:
                return rows, True, None
            if not fresh:
                return rows, False, Stop("inconsistent_paging")
        elif len(data) < PAGE:
            return rows, True, None
        elif not fresh:
            return rows, False, Stop("inconsistent_paging")
    return rows, False, Stop("page_cap")


class Inventory:
    """One refresh of one management key: its bounded workspace listing, shared by the /keys and /byok reads, every
    access refusal (401 or 403) the account's reads met, and when each of them ended with a reading.

    The value names only how many workspaces exist and how the listing ended; their UUIDs stay here. The refusals
    tell Board which readings saved earlier may show what the key no longer sees (Board.withdraw)."""

    def __init__(self, fence=None):
        self.lock = threading.Lock()
        self.value = None
        self.fence = fence or Fence()
        self.noting = threading.Lock()
        self.refusals, self.ended = {}, {}  # refusal -> when it was first met; endpoint -> when its reading ended

    def get(self, key, end, prepare=None):
        if not self.lock.acquire(timeout=max(0.0, end - time.monotonic())):
            return {"ids": [], "total": None, "state": "timeout", "reason": "timeout"}
        try:
            if self.value is None:
                self.value = list_workspaces(key, end, prepare, self.fence)
                if self.value["reason"] in adapters.ACCESS_REFUSALS:
                    # A list cut off after other workspaces than before is a different refusal.
                    self.refuse("workspaces", self.value["state"], self.value["reason"], frozenset(self.value["ids"]))
            return self.value
        finally:
            self.lock.release()

    def refuse(self, *what):
        """Note a refusal the moment it is met: the read behind it may still fail another way, end late or never."""
        with self.noting:
            self.refusals = {what: time.monotonic(), **self.refusals}

    def refused_since(self, endpoint, source):
        """Whether this refresh met a refusal after `source`, the refresh behind a saved `endpoint` reading, had read
        it. What `source` was refused too, or a workspace that very reading already left out, is no news while the
        reason is the same: the usual refusals of a workspace key or a restricted account do not cost it its dated
        figures. A 401 where there was a 403 is news, and the other way round."""
        ended, known = (source.ended.get(endpoint, 0.0), source.refusals) if source is not None else (0.0, {})
        return any(at > ended and what not in known and (endpoint, *what[1:]) not in known
                   for what, at in self.refusals.items())


def list_workspaces(key, end, prepare=None, fence=None):
    """{ids, total, state, reason}: state is complete, partial (the listing stopped before a proven end), empty,
    workspace_key (403 naming a workspace-scoped key), forbidden, failed, or rate_limited (429, sent or held by the
    fence: `refusal` keeps its answer so the reads behind it honour the same Retry-After instead of sending more).
    `reason` is a problem_code for a partial or failed listing."""
    ids, seen, offset, total, complete, reason = [], set(), 0, None, False, None
    for _ in range(MAX_PAGES):
        try:
            status, body, headers = _get(URLS_ALL["workspaces"] + "?" + urlencode({"limit": PAGE, "offset": offset}),
                                         key, end, PAGE_CAP, prepare, fence)
        except Refused as held:
            return {"ids": [], "total": None, "state": "rate_limited", "refusal": held.answer, "reason": "rate_limited"}
        except TRANSPORT + UNREADABLE as error:  # the ids listed so far stay a partial list; Unbound still leaves
            reason = problem_code(error)
            break
        if status == 429:
            return {"ids": [], "total": None, "state": "rate_limited", "refusal": (status, body, headers),
                    "reason": "rate_limited"}
        if status != 200:
            reason = problem_code(Refused(status, body, headers))
            if ids:
                break
            hints = body if isinstance(body, dict) else {}
            state = ("workspace_key" if status == 403 and hints.get("workspace_scoped") is True
                     else "forbidden" if status == 403 else "failed")
            return {"ids": [], "total": None, "state": state, "reason": reason}
        try:
            body = _page(body)
            data = adapters.object_list(body["data"])
            if any(not (isinstance(w.get("id"), str) and UUID.fullmatch(w["id"])) for w in data):
                raise ValueError("invalid workspace id")
        except UNREADABLE as error:
            reason = problem_code(error)
            break
        total = _total(body)
        fresh = list(dict.fromkeys(w["id"] for w in data if w["id"] not in seen))
        seen.update(fresh)
        ids.extend(fresh)
        offset += len(data)
        if total is not None:
            if len(ids) >= total:
                complete = True
                break
            if not fresh:
                reason = "inconsistent_paging"
                break
        elif len(data) < PAGE:
            complete = True
            break
        elif not fresh:
            reason = "inconsistent_paging"
            break
    else:
        reason = "page_cap"
    if not ids:
        return {"ids": [], "total": total, "state": "empty" if complete else "failed", "reason": reason}
    return {"ids": ids, "total": total, "state": "complete" if complete else "partial", "reason": reason}


def collect(endpoint, key, end, inventory, prepare=None):
    """Rows of /keys or /byok across every listed workspace, deduplicated, with a scope that says how
    much of the account they cover, and the 429 answer whose Retry-After stopped the reads, if any.
    Without a usable workspace list, one read without workspace_id: OpenRouter then answers for the
    default workspace (organization key) or the key's own workspace. A 429 or the time limit stops the
    remaining reads; a failure in one workspace does not."""
    inv = inventory.get(key, end, prepare)
    if inv["state"] == "rate_limited":
        return None, inv["refusal"], None
    targets = inv["ids"] or [None]
    rows, seen, codes = [], set(), set()
    full = part = failed = 0
    first, access_refusal, stopped, fence = None, None, None, None
    for number, workspace in enumerate(targets):
        got, complete, problem = _paged(endpoint, key, end, workspace, prepare, inventory.fence)
        code = problem_code(problem) if problem is not None else None
        if code in adapters.ACCESS_REFUSALS:
            access_refusal = access_refusal or problem
            inventory.refuse(endpoint, code, workspace)
            # A later page refused this workspace. Do not present its earlier pages as the current reading.
            got = []
        for row in got:
            mark = _mark(endpoint, row)
            if mark not in seen:
                seen.add(mark)
                rows.append(row)
        if complete:
            full += 1
        elif got or problem is None:
            part += 1
        else:
            failed += 1
        if problem is not None:
            codes.add(code)
            first = first or problem
            if isinstance(problem, Refused) and problem.answer[0] == 429:
                stopped, fence = "rate_limited", problem.answer
            elif isinstance(problem, adapters.BundleError):
                stopped = problem.reason
            # A socket timeout (bare, or wrapped by urllib as URLError) is set to the time left, so it ends
            # at the deadline: no workspace after it has any time to be read.
            elif code == "timeout" or end - time.monotonic() <= 0:
                stopped = "timeout"
            if stopped:
                failed += len(targets) - number - 1
                break
    if not full and not part:
        if access_refusal:
            return None, access_refusal.answer, None
        if fence:
            return None, fence, None
        if isinstance(first, Refused):
            return None, first.answer, None
        if isinstance(first, Stop):
            raise ValueError(first.code)
        raise first if first is not None else TimeoutError
    listed = bool(inv["ids"])
    scope = {"list": inv["state"], "workspaces_total": inv["total"] if listed else None,
             "workspaces_listed": len(inv["ids"]), "workspaces_read": full, "workspaces_partial": part,
             "workspaces_failed": failed, "stopped": stopped,
             # Safe codes only: why the workspace list or a list in it ended short. page_cap and response_cap are
             # fixed limits Refresh will not get past; the others may pass.
             "list_reason": inv.get("reason") if inv["state"] != "complete" else None,
             "reasons": sorted(codes - {"rate_limited", "timeout"})}
    scope["complete"] = inv["state"] == "complete" and not failed and not part
    return rows, scope, fence


def fetch(endpoint, key, peers, end, inventory=None, prepare=None):
    """Return (status, fields_or_error_body, headers). A failed list prioritizes observed access refusals."""
    inventory = inventory or Inventory()
    if endpoint == "credits":
        status, body, headers = _get(URLS["credits"], key, end, PAGE_CAP, prepare)
        if status != 200:
            return status, body, headers
        fields, _ = adapters.decode("openrouter", "credits", body)
        return status, fields, headers
    if endpoint == "activity":
        # Without workspace_id an organization key gets the whole account; a workspace key its own workspace.
        status, body, headers = _get(URLS["activity"], key, end, ACTIVITY_CAP, prepare)
        if status != 200:
            return status, body, headers
        rows = adapters.object_list(_page(body)["data"])
        return status, {"activity": decode_activity(rows, key, peers)}, headers
    rows, scope, fence = collect(endpoint, key, end, inventory, prepare)
    if rows is None:
        return scope
    # Rows read before a 429 are kept; its Retry-After still fences the next attempt.
    headers = {"retry-after": (fence[2] or {}).get("retry-after")} if fence else {}
    if endpoint == "keys":
        decoded, listed, unreadable = decode_keys(rows, key, peers, tuple(key_hash(p) for p in peers))
        if unreadable:
            scope = {**scope, "complete": False, "unreadable": unreadable}
        # About this list only, one per regular key of the account: its documented hash is listed (True), every
        # row was compared and none is (False), or unconfirmed (None). Not finding one is not proof of another
        # account: the key may have been deleted or moved, or sit in a workspace that was not read.
        return 200, {"api_keys": decoded, "keys_scope": scope, "peer_listed": listed if peers else None}, headers
    return 200, {"byok": decode_byok(rows, key, peers), "byok_scope": scope}, headers


def _floor(retry, endpoint, inventory):
    """A list read's next attempt is no earlier than its key's fence: the later of the two."""
    until = inventory.fence.until if inventory is not None and endpoint in ("keys", "byok") else None
    at = adapters.seconds(retry)
    return adapters.timestamp(until) if until is not None and (at is None or until > at) else retry


def scope_refuses_access(fields, endpoint):
    """Whether this list is what was left after a refusal, of the workspace list itself or of a workspace in it."""
    scope = fields.get(endpoint + "_scope") or {}
    return bool(adapters.ACCESS_REFUSALS.intersection((scope.get("list_reason"), *scope.get("reasons", ()))))


def read(key, endpoint, now, timeout, peers=(), inventory=None, prepare=None):
    """(attempt, fields, None), or None when the guard stopped the read: nothing of it is published."""
    started = time.monotonic()
    end = started + timeout
    attempt = {"attempt_at": adapters.timestamp(now), "status": None, "reason": None, "retry_at": None}
    fields = {}
    if endpoint in ("keys", "byok") and inventory is None:
        inventory = Inventory()
    try:
        status, body, headers = fetch(endpoint, key, peers, end, inventory, prepare)
        attempt["status"] = status
        if status != 200:
            hints = body if isinstance(body, dict) else {}
            reason = {401: "key_rejected", 402: "payment_required", 403: "forbidden",
                      429: "rate_limited"}.get(status, "provider_error")
            if status == 401 and hints.get("key_expired") is True:
                reason = "key_expired"
            if status == 403 and hints.get("not_management_key") is True:
                reason = "not_management_key"
            attempt["reason"] = reason
            if inventory is not None and reason in adapters.ACCESS_REFUSALS and endpoint not in ("keys", "byok"):
                inventory.refuse(endpoint, reason)  # collect() notes those of the two lists by workspace
            if status == 429:
                attempt["retry_at"] = adapters.retry_at((headers or {}).get("retry-after"),
                                                       now + (time.monotonic() - started))
        else:
            fields = body
            if any((fields.get(k) or {}).get("stopped") == "rate_limited" for k in ("keys_scope", "byok_scope")):
                attempt["retry_at"] = adapters.retry_at((headers or {}).get("retry-after"),
                                                       now + (time.monotonic() - started))
    except Unbound:
        return None
    except adapters.BundleError as error:
        attempt["reason"] = error.reason
    except TimeoutError:
        attempt["reason"] = "request_timeout"
    except adapters.URLError as error:
        attempt["reason"] = adapters.tls_reason(error) or (
            "request_timeout" if isinstance(error.reason, TimeoutError) else "unreachable")
    except OSError as error:
        attempt["reason"] = adapters.tls_reason(error) or "unreachable"
    except adapters.HTTPException:
        attempt["reason"] = "provider_error"
    except adapters.Oversized:
        attempt["reason"] = "response_cap"
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError, Stop):
        attempt["reason"] = "invalid_response"
    # Access and rate limiting are separate facts: a later 429 fences both list reads even
    # when an earlier workspace refusal determines which saved figures must be withdrawn.
    attempt["retry_at"] = _floor(attempt["retry_at"], endpoint, inventory)
    elapsed = time.monotonic() - started
    attempt["latency_ms"] = round(elapsed * 1000)
    if attempt["reason"]:
        return attempt, {}, None
    # Keep the pages read before a later timeout, and keep a list that proves access was refused, to the
    # workspace list or in one workspace. Its sanitized rows omit what was refused and replace the old list.
    partial_timeout = any((fields.get(k) or {}).get("stopped") == "timeout" for k in ("keys_scope", "byok_scope"))
    if elapsed > timeout and not (partial_timeout or scope_refuses_access(fields, endpoint)):
        attempt["reason"] = "request_timeout"
        return attempt, {}, None
    attempt["ok_at"] = adapters.timestamp(now + elapsed)
    attempt["read_started_at"] = attempt["attempt_at"]
    if inventory is not None:
        inventory.ended[endpoint] = time.monotonic()
    return attempt, fields, None
