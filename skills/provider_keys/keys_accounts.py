"""Project management-key readings into one dated account view: keys, providers and bonus estimates.

Windows are UTC. Key fields (usage_daily/weekly/monthly) are the current UTC day, Monday-Sunday week and
calendar month at the moment of their read, for the keys the read listed. Activity covers the last 30
completed UTC days; by-provider windows run from the window's first day through the newest day the report
contains. `usage` is OpenRouter credits and `byok_usage*` the upstream provider's cost; they are shown side by
side, never added or subtracted. Unknown stays None; nothing is added across currencies or accounts.
"""
import calendar
import re
from datetime import date, datetime, timedelta, timezone

from .keys_adapters import BUNDLE_ERRORS, seconds

ACTIVITY_DAYS = 30
ENDPOINTS = ("credits", "keys", "byok", "activity")
WAITING_PHASES = {"unfinished", "deferred", "retry_wait"}
PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "google-vertex": "Google Vertex",
                  "google-ai-studio": "Google AI Studio", "amazon-bedrock": "Amazon Bedrock", "azure": "Azure",
                  "xai": "xAI", "mistral": "Mistral", "deepseek": "DeepSeek", "groq": "Groq"}
TEXT = {
    "key_expired": "Management key expired",
    "key_rejected": "Management key rejected (401)",
    "not_management_key": "This is a regular API key, not a management key",
    "forbidden": "Management key lacks permission",
    "rate_limited": "Rate limited (429)",
    "payment_required": "Payment refused (402)",
    "provider_error": "OpenRouter could not return this reading", "unreachable": "OpenRouter unreachable",
    "invalid_response": "OpenRouter returned an unreadable response", "request_timeout": "Reading timed out",
    "tls_untrusted": "OpenRouter certificate not trusted; check the proxy or CA bundle",
    **BUNDLE_ERRORS,
    "response_cap": "Response larger than this widget reads",
    "withdrawn": "no current reading",
}
READ_NAMES = {"credits": "balance", "keys": "API keys", "byok": "BYOK keys", "activity": "spend by provider"}


def norm(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def family(slug):
    return slug.split("/", 1)[0]


def provider_label(slug):
    return PROVIDER_NAMES.get(slug) or slug.replace("-", " ").replace("_", " ").title()


def utc_date(iso):
    t = seconds(iso)
    return datetime.fromtimestamp(t, timezone.utc).date() if t is not None else None


def last_renewal(day, today):
    """Most recent date <= today whose day of month is `day` (a shorter month uses its last day)."""
    year, month = today.year, today.month
    for _ in range(2):
        candidate = date(year, month, min(day, calendar.monthrange(year, month)[1]))
        if candidate <= today:
            return candidate
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return candidate


def windows(today):
    return {"week": today - timedelta(days=today.weekday()), "month": today.replace(day=1)}


def report_windows(through, covered_from):
    """The week and month through `through`, from no earlier than the report's first day: a 31st's month
    starts a day before a 30-day report does, and its first day is then not in the sum."""
    return {k: max(v, covered_from) if covered_from else v for k, v in windows(through).items()}


def window_sum(rows, key, start, end_exclusive):
    """Sum activity `key` for provider rows with start <= date < end. None when no day is covered."""
    if start >= end_exclusive:
        return None
    total, missing = 0.0, 0
    for row in rows:
        d = date.fromisoformat(row["date"])
        if start <= d < end_exclusive:
            total += row[key + "_usd"]
            missing += row[key + "_missing"]
    return None if missing else round(total, 6)


def provider_activity(rows, through, covered_from=None):
    """{norm: {label, week, month}} with {usage_usd, byok_usd} per window from its start (or the report's first
    day) through `through`, the latest completed UTC day the report contains. The two fields are different money:
    OpenRouter credits and the upstream provider's (BYOK) cost; neither includes or excludes the other here."""
    out = {}
    if through is None:
        return out
    starts = report_windows(through, covered_from)
    for row in rows:
        out.setdefault(norm(row["provider"]), {"label": row["provider"], "rows": []})["rows"].append(row)
    end = through + timedelta(days=1)
    for entry in out.values():
        mine = entry.pop("rows")
        for name, start in starts.items():
            entry[name] = {"usage_usd": window_sum(mine, "usage", start, end),
                           "byok_usd": window_sum(mine, "byok", start, end)}
    return out


def estimate(creds, rows, today, through, covered_from, doubts):
    """Σ amounts of active credentials that name both an amount and a renewal day − the provider's BYOK
    spend in the report since the earliest of those renewals, through the report's last day. `doubts` are
    reasons the figure cannot be trusted (scope, staleness, a lagging report, name or slot match); with any
    of them, or a gap in BYOK spend, no spend or remainder figure is given, only the named amount. Active is
    what OpenRouter reports as not disabled; a credential it says nothing about is not counted, and may be
    spending all the same, so it is a doubt."""
    active = [c for c in creds if c.get("disabled") is False]
    counted = [c for c in active if c["amount_usd"] is not None and c["renew_day"] is not None]
    if not counted:
        return None
    start = min(last_renewal(c["renew_day"], today) for c in counted)
    end = through + timedelta(days=1) if through is not None else start
    spent = window_sum(rows, "byok", start, end) if start < end else 0.0
    amount = round(sum(c["amount_usd"] for c in counted), 2)
    doubts = list(doubts)
    if start >= end:
        doubts.append("since_renewal")  # No reported day since the renewal: not a whole bonus with nothing spent.
    if covered_from is not None and start < covered_from:
        doubts.append("before_report")
    if spent is None:
        doubts.append("gap")
    if any(c.get("disabled") is None for c in creds):
        doubts.append("state_unknown")
    confident = not doubts
    lean_low = len(active) - len(counted)
    return {"amount_usd": amount, "counted": len(counted), "since": start.isoformat(),
            "spent_usd": spent if confident else None,
            "through": (end - timedelta(days=1)).isoformat() if start < end else None,
            # Negative when the report shows more spend than the names promise: never an empty remainder.
            "remaining_usd": round(amount - spent, 2) if confident else None,
            # Days from the day after the report's last day through today are not in the subtraction.
            "unreported_from": (max(start, end)).isoformat(), "uncounted_keys": lean_low,
            "doubts": doubts, "confident": confident}


def key_rows(api_keys):
    def month_weight(k):
        # Ordering only: the larger of the two pockets, never their sum.
        return max((v for v in (k["month"]["usage_usd"], k["month"]["byok_usd"]) if v is not None), default=0)
    return sorted(api_keys, key=lambda k: (k["disabled"] is True, -month_weight(k), (k["name"] or "~").lower()))


def today_totals(api_keys, scope):
    """Today's figures of the keys this read listed: keys deleted since, and unread workspaces, are absent."""
    complete = bool(scope and scope.get("complete"))
    if not api_keys and not complete:
        return {"usage_usd": None, "byok_usd": None, "keys": 0, "complete": False}
    usage = [k["day"]["usage_usd"] for k in api_keys]
    byok = [k["day"]["byok_usd"] for k in api_keys]
    return {"usage_usd": None if any(v is None for v in usage) else round(sum(usage), 6),
            "byok_usd": None if any(v is None for v in byok) else round(sum(byok), 6), "keys": len(api_keys),
            "complete": complete}


SCOPE_TEXT = {
    "workspace_key": "this key sees only its own workspace",
    "forbidden": "workspace list refused (403); one workspace shown",
    "failed": "workspace list not read; one workspace shown",
    "timeout": "workspace list not read in time; one workspace shown",
    "empty": "workspace list empty; one workspace shown",
}


# Why a list ended short, from management.problem_code. Caps are fixed: Refresh does not get past them.
REASON_WORDS = {
    "forbidden": "a workspace refused access (403)", "key_rejected": "a workspace read was rejected (401)",
    "not_found": "a workspace was not found (404)", "provider_error": "OpenRouter could not return a page",
    "transport": "a connection failed", "tls_untrusted": "the certificate was not trusted",
    "unreadable": "a page could not be read", "inconsistent_paging": "OpenRouter repeated a page",
    "response_cap": "a page was larger than this widget reads, and Refresh will not read it",
    "page_cap": "a list is longer than this widget reads (10 pages), and Refresh will not read further",
    **{code: text[0].lower() + text[1:] for code, text in BUNDLE_ERRORS.items()},
}
# The same answers to the workspace list itself: no workspace refused anything, the rest of them is not known.
LIST_WORDS = {**REASON_WORDS, "forbidden": "the rest of the workspace list was refused (403)",
              "key_rejected": "the workspace list was rejected (401)",
              "not_found": "the workspace list was not found (404)"}


def scope_words(scope):
    """None for a complete read, otherwise what the list covers. Never 'all' unless complete."""
    if not scope or scope.get("complete"):
        return None
    listed, total = scope.get("workspaces_listed") or 0, scope.get("workspaces_total")
    full, part = scope.get("workspaces_read") or 0, scope.get("workspaces_partial") or 0
    if not listed:
        words = SCOPE_TEXT.get(scope.get("list"), "one workspace shown")
        if part:
            words += ", and its list did not reach a confirmed end"
    else:
        of = total if isinstance(total, int) and total >= listed else None
        more = "" if of is not None or scope.get("list") == "complete" else "+"
        words = f"{full} of {of if of is not None else listed}{more} workspaces read in full"
        if part:
            words += f", {part} in part"
    # SCOPE_TEXT already says a list refused as a whole.
    listing = scope.get("list_reason") if scope.get("list") not in ("workspace_key", "forbidden") else None
    why = [LIST_WORDS[listing]] if listing in LIST_WORDS else []
    why += [REASON_WORDS[c] for c in scope.get("reasons") or [] if c in REASON_WORDS]
    if why:
        words += "; " + "; ".join(dict.fromkeys(why))
    if scope.get("unreadable"):
        words += f"; {scope['unreadable']} key {'row' if scope['unreadable'] == 1 else 'rows'} could not be read"
    if (scope.get("list_reason") == "timeout" and scope.get("list") != "timeout"
            and scope.get("stopped") != "timeout"):
        # The workspace list itself ran out of time; the reads after it did not say so.
        words += "; the workspace list did not fit in the time limit"
    if scope.get("stopped") == "rate_limited":
        words += "; OpenRouter rate-limited the rest"
    elif scope.get("stopped") == "timeout":
        words += "; the rest did not fit in the time limit"
    return words


def account_status(acc):
    unread = [e for e in ENDPOINTS if acc["endpoints"][e].get("reason")]
    for code in ("key_expired", "key_rejected", "not_management_key"):
        if any(acc["endpoints"][e]["reason"] == code for e in unread):
            return {"level": "bad", "code": code, "text": TEXT[code]}
    forbidden = [e for e in unread if acc["endpoints"][e]["reason"] == "forbidden"]
    if forbidden:
        what = ", ".join(READ_NAMES[e] for e in forbidden)
        return {"level": "warn", "code": "forbidden", "text": f"{TEXT['forbidden']} · {what} not read"}
    withdrawn = [READ_NAMES[e] for e in ENDPOINTS if acc["endpoints"][e].get("withdrawn")]
    if withdrawn:
        # The refusal came with another read of this account; these may have failed otherwise or not ended.
        return {"level": "warn", "code": "withdrawn",
                "text": f"OpenRouter now refuses part of this account · earlier readings removed: {', '.join(withdrawn)}"}
    if unread:
        code = acc["endpoints"][unread[0]]["reason"]
        what = ", ".join(READ_NAMES[e] for e in unread)
        level = "warn" if any(acc["endpoints"][e].get("ok_at") for e in unread) or code == "rate_limited" else "unknown"
        return {"level": level, "code": code, "text": f"{TEXT.get(code, 'Not read')} · {what}"}
    if not all(acc["endpoints"][e].get("ok_at") for e in ENDPOINTS):
        pending = [e for e in ENDPOINTS if not acc["endpoints"][e].get("ok_at")]
        return {"level": "unknown", "code": "not_read", "text": "Not read yet · " + ", ".join(READ_NAMES[e] for e in pending)}
    waiting = [READ_NAMES[e] for e in ENDPOINTS if acc["endpoints"][e].get("phase") in WAITING_PHASES]
    if waiting:
        return {"level": "warn", "code": "refresh_incomplete", "text": "Refresh incomplete · " + ", ".join(waiting)}
    if any(acc["endpoints"][e].get("stale") for e in ENDPOINTS):
        return {"level": "warn", "code": "stale", "text": "Out of date"}
    partial = [(READ_NAMES[e], w) for e, w in (("keys", scope_words(acc.get("keys_scope"))),
                                                ("byok", scope_words(acc.get("byok_scope")))) if w]
    if partial:
        what = partial[0][1] if len(partial) == 2 and partial[0][1] == partial[1][1] else None
        text = ("Part of the account · " + (f"API keys and BYOK keys: {what}" if what else
                                            "; ".join(f"{n}: {w}" for n, w in partial)))
        return {"level": "warn", "code": "partial_scope", "text": text}
    # Within the refresh TTL, but read on a UTC day that has ended (or, for keys, across midnight): its "today"
    # and windows are not the current ones.
    old = []
    if acc.get("api_keys") is not None and not acc.get("keys_current"):
        p = acc.get("period_start_utc")
        old.append(f"API keys read {p['day']} UTC" if p else "API keys read across midnight UTC")
    act = acc.get("activity")
    if act is not None and not act.get("current"):
        old.append(f"spend by provider read {act.get('as_of')} UTC")
    if old:
        return {"level": "warn", "code": "stale", "text": "Out of date · " + "; ".join(old)}
    return {"level": "ok", "code": "ok", "text": "Account read"}


def activity_scope(*scopes):
    """/activity without workspace_id covers the whole account for an organization key and only its own
    workspace for a workspace key. A readable workspace list is what shows an organization key: the /keys and
    /byok reads share it, so either one confirms it when the other was refused."""
    states = [(s or {}).get("list") for s in scopes]
    if any(state in ("complete", "partial", "empty") for state in states):
        return "account"
    if "workspace_key" in states:
        return "workspace"
    return "unconfirmed"


def project(cred, rid, readings, now):
    """`readings`: {endpoint: (meta, fields)} already dated by keys_snapshot.reading."""
    acc = {"id": rid, "account": cred.account, "setting": cred.uses[0]["setting"], "endpoints": {},
           "credits": None, "api_keys": None, "byok": None, "providers": [], "activity": None,
           "today": None, "keys_as_of": None, "period_start_utc": None, "peer_listed": None, "unavailable": [],
           "keys_scope": None, "byok_scope": None, "keys_current": False}
    now_day = datetime.fromtimestamp(now, timezone.utc).date()
    fields = {}
    for endpoint in ENDPOINTS:
        meta, got = readings[endpoint]
        acc["endpoints"][endpoint] = meta
        fields.update(got)
        # A withdrawn reading (Board.withdraw) may have no failure of its own: skipped, deferred or not ended.
        if reason := meta.get("reason") or ("withdrawn" if meta.get("withdrawn") else None):
            acc["unavailable"].append({"endpoint": endpoint, "reason": reason, "status": meta.get("status"),
                                       "text": TEXT.get(reason), "ok_at": meta.get("ok_at"),
                                       "withdrawn": bool(meta.get("withdrawn")),
                                       "attempt_at": meta.get("attempt_at"), "retry_at": meta.get("retry_at")})
    if fields.get("credits"):
        acc["credits"] = {k: v for k, v in fields["credits"].items()
                          if k in ("total_usd", "used_usd", "remaining_usd", "uncounted_grants")}
    keys_day = utc_date(acc["endpoints"]["keys"].get("ok_at"))
    started = utc_date(acc["endpoints"]["keys"].get("read_started_at"))
    if fields.get("api_keys") is not None:
        acc["api_keys"] = key_rows(fields["api_keys"])
        acc["keys_scope"] = fields.get("keys_scope")
        acc["peer_listed"] = fields.get("peer_listed")
        acc["keys_as_of"] = acc["endpoints"]["keys"].get("ok_at")
        if keys_day is not None and started == keys_day:
            # A read that crossed midnight UTC cannot name its windows.
            acc["period_start_utc"] = {"day": keys_day.isoformat(),
                                       **{k: v.isoformat() for k, v in windows(keys_day).items()}}
            acc["today"] = {**today_totals(fields["api_keys"], acc["keys_scope"]), "date": keys_day.isoformat()}
            acc["keys_current"] = keys_day == now_day
    if fields.get("byok") is not None:
        acc["byok"] = fields["byok"]
        acc["byok_scope"] = fields.get("byok_scope")
    for name in ("keys_scope", "byok_scope"):
        if acc[name] is not None:
            acc[name] = {**acc[name], "words": scope_words(acc[name])}
    act_day = utc_date(acc["endpoints"]["activity"].get("ok_at"))
    rows = fields.get("activity")
    by_provider, through, covered_from = {}, None, None
    if rows is not None and act_day is not None:
        # The report holds the last 30 completed UTC days: act_day − 30 … act_day − 1. Rows outside that range
        # (today's unfinished day included) are left out. Its newest day is the newest one OpenRouter has
        # published; when that is not yesterday, the report lags or yesterday had no spend: not current either way.
        covered_from, last = act_day - timedelta(days=ACTIVITY_DAYS), act_day - timedelta(days=1)
        rows_in = [r for r in rows if covered_from <= date.fromisoformat(r["date"]) <= last]
        through = max((date.fromisoformat(r["date"]) for r in rows_in), default=None)
        by_provider = provider_activity(rows_in, through, covered_from)
        whole = windows(through) if through else {}
        starts = report_windows(through, covered_from) if through else {}
        today = now_day
        # "This week/month" is judged by the clock now, not the read's day: a saved report keeps its dates.
        now_starts = windows(today)
        acc["activity"] = {"as_of": act_day.isoformat(), "through": through and through.isoformat(),
                           "covered_from": covered_from.isoformat(), "last_complete": last.isoformat(),
                           "lagging": through != last, "rows": len(rows_in), "outside": len(rows) - len(rows_in),
                           "week_start": starts.get("week") and starts["week"].isoformat(),
                           "month_start": starts.get("month") and starts["month"].isoformat(),
                           # A window that ended before today's week or month is named by its dates, not "this";
                           # so is one whose first days are older than the report.
                           "week_current": bool(whole) and whole["week"] == now_starts["week"],
                           "month_current": bool(whole) and whole["month"] == now_starts["month"],
                           "week_cut": bool(whole) and starts["week"] != whole["week"],
                           "month_cut": bool(whole) and starts["month"] != whole["month"],
                           "scope": activity_scope(acc["keys_scope"], acc["byok_scope"]),
                           "current": act_day == today}
        rows = rows_in
    creds = {}
    for c in acc["byok"] or []:
        # Group by provider family: `anthropic` and `anthropic/2` are two slots the report names alike.
        fam = norm(family(c["provider"])) if c["provider"] else "?"
        creds.setdefault(fam, {"slug": c["provider"] and family(c["provider"]), "slugs": set(), "items": []})
        creds[fam]["items"].append(c)
        creds[fam]["slugs"].add(c["provider"])
    doubts = []
    if acc["activity"] is not None:
        if not (acc["byok_scope"] or {}).get("complete"):
            doubts.append("byok_partial")
        if acc["activity"]["scope"] != "account":
            doubts.append("activity_scope")
        if (acc["endpoints"]["activity"].get("stale") or acc["endpoints"]["byok"].get("stale")
                or not acc["activity"]["current"]):
            doubts.append("stale")
        if any(acc["endpoints"][e].get("phase") in WAITING_PHASES for e in ("activity", "byok")):
            doubts.append("refresh_incomplete")
        if acc["activity"]["lagging"]:
            doubts.append("lagging")
    for k in sorted(set(creds) | set(by_provider)):
        group = creds.get(k, {"slug": None, "slugs": set(), "items": []})
        act = by_provider.get(k) if k != "?" else None
        items = sorted(group["items"], key=lambda c: (c.get("disabled") is True, c["amount_usd"] is None,
                                                      (c["name"] or "~").lower()))
        active = [c for c in items if c.get("disabled") is False]
        slots = sorted(s for s in group["slugs"] if s)
        entry = {"label": (provider_label(group["slug"]) if group["slug"] else
                           act["label"] if act else "Provider not readable"),
                 "activity": act and {w: act[w] for w in ("week", "month")},
                 "credentials": items, "slots": slots,
                 "global_keys": sum(c.get("scope") == "global" for c in items),
                 "with_amount": sum(c["amount_usd"] is not None and c["renew_day"] is not None for c in active),
                 "without_day": sum(c["amount_usd"] is not None and c["renew_day"] is None for c in active),
                 "without_amount": sum(c["amount_usd"] is None for c in active),
                 "disabled": sum(c.get("disabled") is True for c in items),
                 "state_unknown": sum(c.get("disabled") is None for c in items),
                 "estimate": None}
        if acc["activity"] is not None and items and k != "?":
            provider_rows = [r for r in rows if norm(r["provider"]) == k]
            # BYOK credentials name a provider slug and activity a provider name. Without any activity under a
            # matching name, "no spend" and "a name this widget does not match" look the same. A second slot
            # (`anthropic/2`) is a separate upstream account the report does not split out.
            mine = doubts + ([] if provider_rows else ["name_unmatched"]) + (
                ["slot"] if len(slots) > 1 or any("/" in s for s in slots) else [])
            entry["estimate"] = estimate(items, provider_rows, act_day, through, covered_from, mine)
        acc["providers"].append(entry)

    def weight(p):
        month = (p["activity"] or {}).get("month") or {}
        return -max((v for v in (month.get("byok_usd"), month.get("usage_usd")) if v is not None), default=0)
    acc["providers"].sort(key=lambda p: (not p["credentials"], weight(p), p["label"].lower()))
    acc["status"] = account_status(acc)
    return acc
