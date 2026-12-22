"""Project the granted Settings into enabled, issuer-bound metadata reads."""
import hmac
import importlib
import inspect
import json
import os
import re
from secrets import token_bytes
from dataclasses import dataclass, field
from urllib.parse import urlsplit

BUILTINS = {
    "openrouter": ("OpenRouter", "OPENROUTER_API_KEY"),
    "openai": ("OpenAI", "OPENAI_API_KEY"),
    "anthropic": ("Anthropic", "ANTHROPIC_API_KEY"),
    "deepseek": ("DeepSeek", "DEEPSEEK_API_KEY"),
    "zai": ("Z.ai", "ZAI_API_KEY"),
    "minimax": ("MiniMax", "MINIMAX_API_KEY"),
    "aimlapi": ("AI/ML API", "AIMLAPI_API_KEY"),
    "cloudru": ("Cloud.ru", "CLOUDRU_FOUNDATION_MODELS_API_KEY"),
    "gigachat": ("GigaChat", "GIGACHAT_CREDENTIALS"),
    "openai-compatible": ("OpenAI-compatible endpoint", "OPENAI_COMPATIBLE_API_KEY"),
}
OTHER = {"xai": ("xAI", "XAI_API_KEY"), "gemini": ("Google Gemini", "GEMINI_API_KEY")}
LABELS = {k: v[0] for k, v in {**BUILTINS, **OTHER}.items()}
LABELS["openrouter_mgmt"] = "OpenRouter account"
# One management key per OpenRouter account: (setting, the regular keys that account may hold, its display name).
# NAMED is every named OpenRouter connection here. Which of them the account holds is known only once its key list
# carries their hashes (keys_management.key_hash); the account then takes their names. None is a standalone
# account: no regular key here is assumed to belong to it, so it has no peer to match and is listed only once its
# key is saved or its grant is missing.
NAMED = "named"
MANAGEMENT = (("OPENROUTER_ANTHROPIC_MANAGEMENT_KEY", NAMED, "Named OpenRouter connections"),
              ("OPENROUTER_MANAGEMENT_KEY", "default", "Built-in OpenRouter key"),
              ("OPENROUTER_PERSONAL_MANAGE_KEY", None, "Personal BYOK account"))
CONNECTIONS = "OUROBOROS_CONNECTIONS"
LEGACY_BASE, COMPAT_BASE = "OPENAI_BASE_URL", "OPENAI_COMPATIBLE_BASE_URL"
BUNDLE = "OUROBOROS_EXTRA_CA_BUNDLE"
UNPROBED = ("zai", "minimax", "aimlapi", "cloudru", "gigachat")
KEYS = tuple(v[1] for k, v in {**BUILTINS, **OTHER}.items() if k not in UNPROBED) + (
    LEGACY_BASE, COMPAT_BASE, "GOOGLE_API_KEY", CONNECTIONS, BUNDLE) + tuple(m[0] for m in MANAGEMENT)
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
IDENTITY_KEY = token_bytes(32)
# A key prefix counts at the start of a token, not inside a word ("task-runner"); long runs and every
# configured secret (contains_secret) stay masked wherever they appear.
OPAQUE = re.compile(r"(?<![A-Za-z0-9])(?:sk|xai)-|sk-(?:or|ant|proj|svcacct|admin)-|AIza|Bearer\s|[A-Za-z0-9_+/=]{20,}", re.I)
# The only OpenRouter address whose key this widget reads at the fixed public URLs.
OPENROUTER_API = ("https://openrouter.ai/api/v1", "https://openrouter.ai/api/v1/")
# OpenRouter's regional hosts (eu.openrouter.ai, us.openrouter.ai) take the same keys; this widget reads only the
# global API, so a key Ouroboros sends to a regional host is named and not read there.
OPENROUTER_REGIONAL = re.compile(r"https://(?:eu|us)\.openrouter\.ai/api/v1/?")
# Ouroboros's Messages and model-list address for every Anthropic connection (llm_routing.resolve_target).
ANTHROPIC_API = "https://api.anthropic.com/v1"
# A profile binds a named compatible key to its own service: the host module and function that name the only
# address Ouroboros sends such a key to.
PROFILES = {"qwencloud": ("qwencloud", "qwencloud_address"), "kimi-code": ("kimi_code", "kimi_code_address")}


def safe_text(value, secrets, fallback):
    if (not isinstance(value, str) or not value or len(value) > 80 or not value.isprintable()
            or OPAQUE.search(value) or any(contains_secret(value, secret) for secret in secrets)):
        return fallback
    return value


def contains_secret(value, secret):
    secret = text(secret)
    return bool(secret) and any(secret[i:i+6] in value for i in range(max(1, len(secret)-5)))


def issuer_of(base):
    """Only recognize canonical public HTTPS bases. The base itself is never fetched."""
    try:
        if not base.isascii() or any(c.isspace() or ord(c) < 32 for c in base) or any(c in base for c in "?#\\"):
            return None
        u = urlsplit(base)
        if u.scheme == "https" and "@" not in u.netloc and u.port in (443, None):
            if u.hostname == "api.openai.com" and u.path in ("", "/", "/v1", "/v1/"):
                return "openai"
            if u.hostname == "openrouter.ai" and u.path in ("", "/", "/api/v1", "/api/v1/"):
                return "openrouter"
    except ValueError:
        pass
    return None


def host_answer(module, function, *args):
    """What the host's own routing code answers, or None when it cannot be asked. No setting names these
    addresses: the built-in OpenRouter one is a host constant, a QwenCloud key's its pay-as-you-go address."""
    try:
        answer = getattr(importlib.import_module("ouroboros." + module), function)(*args)
    except Exception:  # an absent, renamed or failing owner is unknown, never the default
        return None
    return answer if isinstance(answer, str) else None


def routed_base(kind, name):
    """The address Ouroboros's resolver gives this connection, or None when it cannot be asked.

    ``llm_routing.resolve_target`` is the public entry in every release this skill runs on; the helper behind it
    changed its arguments between 7.12 and 7.14. It is asked with settings of its own: at most one stand-in row with
    this connection's kind and name, never its key. So it reads no saved setting, builds no client and sends nothing."""
    rows = [{"kind": kind, "name": name, "api_key": "stand-in"}] if name else []
    try:
        base = importlib.import_module("ouroboros.llm_routing").resolve_target(
            f"{kind}@{name}::probe" if name else f"{kind}::probe", {CONNECTIONS: rows})["base_url"]
    except Exception:  # an absent, renamed or failing owner is unknown, never the default
        return None
    return base if isinstance(base, str) else None


def openrouter_bases(name):
    """Every address Ouroboros's code holds for this OpenRouter connection; None stands for one it does not tell."""
    base = host_answer("openrouter_attribution", "openrouter_connection_base_url", name)
    if base is not None:
        return (base,)
    try:
        resolve = importlib.import_module("ouroboros.llm_routing").resolve_target
        if "openrouter_base_url" not in inspect.signature(resolve).parameters:
            return (None,)  # This release has the function above: its silence is an unknown, not an older release.
        # Before 7.13.1 no function names the address. Every send there is an LLMClient() built without arguments,
        # which hands the resolver its own base_url default; the resolver holds another for explicit settings.
        sender = inspect.signature(importlib.import_module("ouroboros.llm").LLMClient).parameters["base_url"].default
    except Exception:  # an absent, renamed or failing owner is unknown, never the default
        return (None,)
    return (sender, routed_base("openrouter", name))


def openrouter_refusal(name):
    """'' while Ouroboros sends this OpenRouter connection's key to the public API, else why it is not read."""
    for base in openrouter_bases(name):
        if not isinstance(base, str):
            return "endpoint_unknown"
        if base not in OPENROUTER_API:
            return "regional_endpoint" if OPENROUTER_REGIONAL.fullmatch(base) else "custom_endpoint"
    return ""


def search_takes_target():
    """Whether Ouroboros's Anthropic web search is given the resolved target, and not only the key."""
    try:
        tool = importlib.import_module("ouroboros.llm_anthropic").anthropic_web_search_server_tool
        return "target" in inspect.signature(tool).parameters
    except Exception:  # unknown: the stricter rule below applies
        return False


def anthropic_refusal(name):
    """'' while every Ouroboros reader of this Anthropic key sends it to the public API, else why it is not read.

    Asked at each read, never assumed from the setting name. The chat route is the resolver's own answer. A second
    reader, the web-search leg (``tools/search.py`` and ``llm_anthropic``), sends the built-in key to
    ANTHROPIC_BASE_URL + /v1 when that process variable is set. A named key goes to its resolved endpoint there too,
    except in builds before the 7.12.0 release, whose search knew only the key and so used the variable for all."""
    by_variable = not (name and search_takes_target())
    if by_variable and os.environ.get("OUROBOROS_EXTENSION_PROCESS_CHILD") == "1":
        # An isolated extension child runs with a scrubbed environment: an absent ANTHROPIC_BASE_URL here says
        # nothing about the host's web-search target, so the key's destination is unknown.
        return "endpoint_unknown"
    base = routed_base("anthropic", name)
    if base is None:
        return "endpoint_unknown"
    if base.rstrip("/") != ANTHROPIC_API:
        return "custom_endpoint"
    legacy = os.environ.get("ANTHROPIC_BASE_URL") if by_variable else None
    if legacy and legacy.rstrip("/") != ANTHROPIC_API[:-len("/v1")]:
        return "custom_endpoint"
    return ""


def profile_refusal(row):
    """Why a named compatible key with a profile is not read. A profile binds the key to its own service, never
    to the issuer its Base URL resembles: a QwenCloud key goes only to a pay-as-you-go address, a Kimi Code key only
    to its membership address, and this widget has a reader for neither."""
    owner = PROFILES.get(str(row.get("profile") or "").strip().lower())
    if owner is None:
        return "unknown_profile"
    bound = host_answer(*owner, row.get("base_url"))
    return ("endpoint_unknown" if bound is None else "refused_by_ouroboros" if not bound or not text(row.get("api_key"))
            else "no_metadata_endpoint")


def text(value):
    return value.strip() if isinstance(value, str) else ""


def enabled(row):
    return str(row.get("enabled", True)).strip().lower() not in {"false", "0", "no", "off"}


@dataclass(repr=False)
class Credential:
    kind: str
    identity: tuple
    reason: str
    uses: list = field(default_factory=list)
    peers: tuple = ()           # management key: identities of the regular credentials its accounts may hold
    named: tuple = ()           # management key: (identity, label) of the peers only a matched hash places here
    account: str = ""           # management key: the account's display name until such a match names it


def inventory(api):
    """Read grants, keys and the extra CA path together; only public settings reach the snapshot."""
    result = api.get_settings_state(KEYS)
    state = result["status"]
    if state == "access_closed":
        return [], [], {"state": state, "not_granted": [], "disabled": []}, {}, ""
    if state != "ok":
        raise ValueError("settings_unreadable")
    values = result["values"]
    missing = set(result["missing"])
    denied = [k for k in KEYS if k not in values and k not in missing]
    named = values.get(CONNECTIONS, [])
    if isinstance(named, str):
        named = json.loads(named)
    if not isinstance(named, (list, tuple)) or any(not isinstance(n, dict) for n in named):
        raise ValueError("settings_unreadable")
    rows = {}
    for n in named:
        kind, name = text(n.get("kind")), text(n.get("name"))
        if kind in BUILTINS and NAME.fullmatch(name):
            rows.setdefault((kind, name), n)  # The host uses the first matching row.
    for base_setting in (LEGACY_BASE, COMPAT_BASE):
        if base_setting in values and not isinstance(values[base_setting], str):
            denied.append(base_setting)
    credentials, keys, present, disabled, bound = {}, {}, set(), [], {}

    def secrets():
        yield from (v for k, v in values.items() if k.endswith("_KEY"))
        for n in named:
            yield from (n.get(k) for k in ("api_key", "credentials", "password", "user"))

    def add(kind, key, setting, label, *, source="builtin", name="", base="", reason=""):
        issuer = (issuer_of(base) or kind) if kind == "openai-compatible" else kind
        present.update((kind, issuer))
        if not reason and kind == "openai-compatible":
            reason = "keyless" if not key else "no_metadata_endpoint" if issuer == kind else ""
        # Disabled/unknown uses never attach to an enabled row, even if the key matches.
        if reason:
            key = ""
        token = hmac.digest(IDENTITY_KEY, key.encode(), "sha256") if key else (kind, setting, name)
        identity = (issuer, token, reason)
        if key:
            keys[identity] = key
        cred = credentials.setdefault(identity, Credential(issuer, identity, reason))
        cred.uses.append(dict(source=source, setting=setting, label=label))
        if key and not reason:
            bound.setdefault((kind, name or "default"), (identity, label))

    def builtin(kind, key, setting, label, deps, base="", reason=""):
        if not enabled(rows.get((kind, "default"), {})):
            present.add(kind)
            disabled.append({"kind": kind, "label": LABELS[kind]})
        elif key or base or any(d in denied for d in deps):
            add(kind, key, setting, label, base=base,
                reason="not_granted" if any(d in denied for d in deps) else reason)

    for kind, (label, setting) in BUILTINS.items():
        if kind in UNPROBED:
            continue
        key, base = text(values.get(setting)), ""
        deps = [CONNECTIONS, setting]
        if kind == "openai":
            # A non-canonical legacy base binds this flat key to that other issuer.
            # A dedicated pair supersedes the legacy compatible use, not its issuer evidence.
            legacy = text(values.get(LEGACY_BASE))
            deps.append(LEGACY_BASE)
            if legacy and issuer_of(legacy) != "openai":
                if key:
                    present.add(kind)
                    legacy_unused = text(values.get(COMPAT_BASE)) or not enabled(rows.get(("openai-compatible", "default"), {}))
                    if legacy_unused and enabled(rows.get((kind, "default"), {})):
                        reason = "not_granted" if any(d in denied for d in deps) else "unverified_issuer"
                        add(kind, "", setting, "Built-in key", reason=reason)
                key = ""
        if kind == "openai-compatible":
            # Dedicated base takes its own key (possibly empty); never cross the pairs.
            dedicated = text(values.get(COMPAT_BASE))
            deps = [CONNECTIONS, COMPAT_BASE]
            if dedicated:
                base = dedicated
                deps.append(setting)
            else:
                setting = BUILTINS["openai"][1]
                base, key = text(values.get(LEGACY_BASE)), text(values.get(setting))
                deps.append(LEGACY_BASE)
                if base:
                    deps.append(setting)
                if not key and setting not in denied:
                    base = ""
                if not base:
                    key = ""
        refusal = {"openrouter": openrouter_refusal, "anthropic": anthropic_refusal}.get(kind) if key else None
        builtin(kind, key, setting, label if kind == "openai-compatible" else "Built-in key", deps, base,
                refusal("") if refusal else "")

    for (kind, name), n in rows.items():
        if name == "default":
            continue
        label = safe_text(text(n.get("label")), secrets(), "") or safe_text(name, secrets(), "Named connection")
        if not enabled(n):
            present.add(kind)
            disabled.append({"kind": kind, "label": f"{LABELS[kind]} · {label}"})
            continue
        if kind in UNPROBED:
            ready = (bool(text(n.get("credentials")) or text(n.get("user")) and text(n.get("password")))
                     if kind == "gigachat" else bool(text(n.get("api_key"))))
            if ready:
                add(kind, "", CONNECTIONS, label, source="connection", name=name, reason="unsupported")
            continue
        key = text(n.get("api_key"))
        base = text(n.get("base_url")) if kind == "openai-compatible" else ""
        if (kind == "openai-compatible" and not base) or not (key or base):
            continue
        reason = (openrouter_refusal(name) if kind == "openrouter" else
                  anthropic_refusal(name) if kind == "anthropic" else "")
        if kind == "openai-compatible":
            profile = n.get("profile", "")
            if not isinstance(profile, str):
                reason, base = "unknown_profile", ""
            elif profile.strip():
                reason, base = profile_refusal(n), ""  # its issuer stays the compatible kind
        add(kind, key, CONNECTIONS, label, source="connection", name=name, base=base, reason=reason)

    for kind, (_, setting) in OTHER.items():
        label = "Voice key"
        if kind == "gemini" and setting in missing:
            setting, label = "GOOGLE_API_KEY", "Google API key"
        if text(values.get(setting)) or setting in denied:
            add(kind, text(values.get(setting)), setting, label, reason="not_granted" if setting in denied else "")
    management = []
    named_keys = tuple(v for (kind, name), v in bound.items() if kind == "openrouter" and name != "default")
    for setting, holds, account in MANAGEMENT:
        if holds == NAMED:
            peers, known = named_keys, any(k == "openrouter" and name != "default" for k, name in rows)
            if len(peers) == 1:
                account = peers[0][1]  # The only connection this key can be for.
        else:
            peers = tuple(v for k, v in bound.items() if k == ("openrouter", holds))
            known = ("openrouter", holds) in rows
        value = text(values.get(setting))
        state = "not_granted" if setting in denied else "configured" if value else "missing"
        # A slot is worth a line when its account has a key or a connection here, a disabled one too, or its own
        # key was saved.
        if state != "missing" or peers or known:
            management.append({"setting": setting, "account": account, "state": state,
                               **({} if holds else {"standalone": True})})
        if value:
            token = hmac.digest(IDENTITY_KEY, value.encode(), "sha256")
            identity = ("openrouter_mgmt", token, "")
            keys[identity] = value
            # The same key saved in both slots is one account read once; each slot still adds its regular keys.
            cred = credentials.setdefault(identity, Credential("openrouter_mgmt", identity, ""))
            cred.uses.append(dict(source="management", setting=setting, label=account, named=holds == NAMED))
            mine = tuple(peer for peer, _ in peers)
            cred.peers = tuple(dict.fromkeys(cred.peers + mine))
            # A connection holding the built-in key as well is expected in that key's account.
            cred.named = peers if holds == NAMED else tuple(n for n in cred.named if n[0] not in mine)
            cred.account = " · ".join(dict.fromkeys(u["label"] for u in cred.uses))
    denied = [k for k in denied if k not in {m[0] for m in MANAGEMENT}]
    absent = [{"kind": k, "label": v} for k, v in LABELS.items()
              if k not in UNPROBED and k not in present and k != "openrouter_mgmt"]
    return list(credentials.values()), absent, {
        "state": "not_granted" if denied else "ok", "not_granted": denied, "disabled": disabled,
        "management": management,
    }, keys, str(values.get(BUNDLE) or "").strip()
