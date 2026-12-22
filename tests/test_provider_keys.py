"""Provider keys: refresh must send each granted key only to its own issuer's endpoints.

The settings are purely fictional and the adapter's HTTP boundary is intercepted, so the
regression runs offline; what it verifies is where each synthetic sentinel would be sent.
The extra certificate bundle cases at the end use real TLS against a loopback stand-in
behind fictitious authorities made with OpenSSL at test time; nothing leaves 127.0.0.1.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skills.provider_keys import (  # noqa: E402
    keys_accounts, keys_adapters, keys_management, keys_settings, keys_snapshot, plugin)

OPENAI_KEY = "sk-openai-sentinel"
COMPAT_KEY = "sk-compat-sentinel"
CUSTOM_KEY = "sk-custom-sentinel"
ROUTER_ROW_KEY = "sk-router-sentinel"
OPENAI_ROW_KEY = "sk-openai-row-sentinel"
OPENAI_BASE = "https://api.openai.com/v1"
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
ANTHROPIC_BASE = "https://api.anthropic.com/v1"
PROXY_BASE = "https://proxy.example.invalid/v1"
CUSTOM_BASE = "https://custom.example.invalid/v1"
CONNECTIONS = "OUROBOROS_CONNECTIONS"
# Expected canonical metadata destinations, held independently of the adapter's URL table.
OPENAI_URLS = {"https://api.openai.com/v1/models",
              "https://api.openai.com/v1/organization/costs"}
OPENROUTER_URLS = {"https://openrouter.ai/api/v1/key", "https://openrouter.ai/api/v1/credits"}
ANTHROPIC_URLS = {"https://api.anthropic.com/v1/models",
                  "https://api.anthropic.com/v1/organizations/usage_report/messages"}

# Minimal bodies the adapters' decoders accept, keyed by query-scrubbed destination.
BODIES = {
    "https://api.openai.com/v1/models": {"data": [{"id": "synthetic-model"}]},
    "https://api.openai.com/v1/organization/costs": {"data": [{"start_time": 1.0, "end_time": 2.0, "results": []}]},
    "https://openrouter.ai/api/v1/key": {"data": {"usage_daily": 1.0}},
    "https://openrouter.ai/api/v1/credits": {"data": {"total_credits": 2.0, "total_usage": 0.5}},
    "https://api.anthropic.com/v1/models": {"data": [{"id": "synthetic-model"}], "has_more": False},
    "https://api.anthropic.com/v1/organizations/usage_report/messages": {"data": []},
}


class Settings:
    """A fictional host: a value is served only for a requested key, and every
    absent requested key is simply missing. An inventory asking for too little
    thus loses exactly what the real host would withhold. Only a ``withheld``
    key is denied, as a host denies a protected key it was not granted."""

    def __init__(self, values, withheld=()):
        self.values, self.withheld = values, set(withheld)

    def get_settings_state(self, keys):
        keys = [key for key in keys if key not in self.withheld]
        return {"status": "ok",
                "values": {key: value for key, value in self.values.items() if key in keys},
                "missing": [key for key in keys if key not in self.values]}


def connections(*rows):
    """Named-connection rows as one settings value; keys_settings parses a JSON string."""
    return json.dumps(list(rows))


@pytest.fixture
def host_openrouter(monkeypatch):
    """A host that can attest its OpenRouter issuer, without importing a live core or settings."""
    monkeypatch.setattr(keys_settings, "host_answer", lambda module, name, *args: OPENROUTER_BASE)
    monkeypatch.setattr(keys_adapters, "_host", lambda *_: None)


@pytest.fixture
def sent(monkeypatch):
    """Intercept the adapter's HTTP boundary; record each destination and its bearer (Anthropic's: its x-api-key)."""
    sent = []

    def refuse(*_args, **_kwargs):
        raise RuntimeError("real sockets are disabled in the provider keys tests")

    def fake_http(url, headers, timeout, cap=1024 * 1024, *, context=None):
        # No bundle is set here: urllib keeps its own default HTTPS handler.
        assert context is None
        # The OpenAI costs read appends a varying time-window query, so compare scrubbed URLs.
        destination = url.split("?", 1)[0]
        sent.append((destination, headers.get("Authorization") or headers["x-api-key"]))
        return 200, BODIES[destination], {}

    # Even if future code bypassed keys_adapters.http with a direct urllib or socket
    # call, no sentinel could reach a real provider from this suite.
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(keys_adapters, "http", fake_http)
    return sent


def refresh(values, withheld=()):
    board = plugin.Board(Settings(values, withheld))
    try:
        return board.refresh()
    finally:
        board.close()


def test_direct_openai_key_is_sent_only_to_openai(sent):
    response = refresh({"OPENAI_API_KEY": OPENAI_KEY})
    assert response["outcome"]["reason"] == "finished"
    assert {url for url, _ in sent} == OPENAI_URLS
    assert {auth for _, auth in sent} == {"Bearer " + OPENAI_KEY}
    assert len(sent) == 2


def test_dedicated_openrouter_base_without_its_own_key_stays_keyless(sent):
    response = refresh({"OPENAI_API_KEY": OPENAI_KEY,
                        "OPENAI_COMPATIBLE_BASE_URL": OPENROUTER_BASE})
    assert response["outcome"]["reason"] == "finished"
    # The dedicated pair never borrows the OpenAI sentinel: OpenRouter is not read at all.
    assert {url for url, _ in sent} == OPENAI_URLS
    assert {auth for _, auth in sent} == {"Bearer " + OPENAI_KEY}
    assert len(sent) == 2
    # Positive evidence that the dedicated row was seen and deliberately not
    # read, rather than dropped: it surfaces in the snapshot as a keyless
    # OpenRouter row attributed to OPENAI_COMPATIBLE_API_KEY alone.
    keyless = [row for row in response["snapshot"]["rows"]
               if row["status"]["code"] == "keyless"]
    assert len(keyless) == 1
    assert keyless[0]["kind"] == "openrouter"
    assert [use["setting"] for use in keyless[0]["uses"]] == ["OPENAI_COMPATIBLE_API_KEY"]


def test_dedicated_openrouter_base_with_its_own_key_pairs_each_sentinel(sent):
    response = refresh({"OPENAI_API_KEY": OPENAI_KEY,
                        "OPENAI_COMPATIBLE_BASE_URL": OPENROUTER_BASE,
                        "OPENAI_COMPATIBLE_API_KEY": COMPAT_KEY})
    assert response["outcome"]["reason"] == "finished"
    router = [pair for pair in sent if pair[0].startswith("https://openrouter.ai/")]
    openai = [pair for pair in sent if pair[0].startswith("https://api.openai.com/")]
    assert {url for url, _ in router} == OPENROUTER_URLS
    assert {auth for _, auth in router} == {"Bearer " + COMPAT_KEY}
    assert {url for url, _ in openai} == OPENAI_URLS
    assert {auth for _, auth in openai} == {"Bearer " + OPENAI_KEY}
    assert len(sent) == 4


def test_foreign_legacy_base_never_sends_the_openai_key(sent):
    response = refresh({"OPENAI_API_KEY": OPENAI_KEY, "OPENAI_BASE_URL": PROXY_BASE})
    assert response["outcome"]["reason"] == "no_readable_keys"
    # "no_readable_keys" + sent == [] on their own would also hold for empty settings,
    # so they prove that nothing was fetched, not why. The snapshot pins the cause:
    # the flat key surfaces as exactly one row, an OpenAI-compatible credential whose
    # non-canonical legacy base names no recognized issuer, reported
    # no_metadata_endpoint and attributed to OPENAI_API_KEY. Its key is never bound to
    # a read, so the sentinel goes nowhere and api.openai.com is not contacted either.
    assert sent == []
    rows = response["snapshot"]["rows"]
    assert len(rows) == 1
    assert rows[0]["status"]["code"] == "no_metadata_endpoint"
    assert [use["setting"] for use in rows[0]["uses"]] == ["OPENAI_API_KEY"]


def test_foreign_legacy_base_with_dedicated_router_pair_reads_only_the_router(sent):
    response = refresh({"OPENAI_API_KEY": OPENAI_KEY,
                        "OPENAI_BASE_URL": PROXY_BASE,
                        "OPENAI_COMPATIBLE_BASE_URL": OPENROUTER_BASE,
                        "OPENAI_COMPATIBLE_API_KEY": COMPAT_KEY})
    assert response["outcome"]["reason"] == "finished"
    # The dedicated pair supersedes the legacy compatible use, not its issuer
    # evidence: the only reads are the two OpenRouter endpoints carrying the
    # pair's own sentinel. The foreign legacy base is contacted by nothing and
    # the OpenAI sentinel goes nowhere.
    assert {url for url, _ in sent} == OPENROUTER_URLS
    assert {auth for _, auth in sent} == {"Bearer " + COMPAT_KEY}
    assert len(sent) == 2
    # The flat key behind the foreign legacy base still surfaces, and the
    # foreign base itself spawns no row: exactly one unverified_issuer OpenAI
    # row attributed to OPENAI_API_KEY, whose key is never bound to a read.
    assert len(response["snapshot"]["rows"]) == 2
    legacy = [row for row in response["snapshot"]["rows"]
              if row["status"]["code"] == "unverified_issuer"]
    assert len(legacy) == 1
    assert legacy[0]["kind"] == "openai"
    assert [use["setting"] for use in legacy[0]["uses"]] == ["OPENAI_API_KEY"]


def test_legacy_openrouter_base_routes_the_key_to_openrouter_only(sent):
    response = refresh({"OPENAI_API_KEY": OPENAI_KEY, "OPENAI_BASE_URL": OPENROUTER_BASE})
    assert response["outcome"]["reason"] == "finished"
    # Positive twin proving the legacy branch is reached: a canonical OpenRouter base
    # re-issues the flat key as an OpenRouter credential, read only at OpenRouter.
    assert {url for url, _ in sent} == OPENROUTER_URLS
    assert {auth for _, auth in sent} == {"Bearer " + OPENAI_KEY}
    assert len(sent) == 2


def test_named_custom_connection_key_reaches_no_destination(sent):
    response = refresh({CONNECTIONS: connections(
        {"kind": "openai-compatible", "name": "custom",
         "api_key": CUSTOM_KEY, "base_url": CUSTOM_BASE})})
    assert response["outcome"]["reason"] == "no_readable_keys"
    # "no_readable_keys" + sent == [] on their own would also hold for empty settings
    # or for a row dropped by the name filter, so they prove that nothing was fetched,
    # not why. The snapshot pins the cause: this row parsed and surfaced as an
    # OpenAI-compatible credential attributed to OUROBOROS_CONNECTIONS, reported
    # no_metadata_endpoint because its non-canonical base names no recognized issuer,
    # so its key is never bound to a read.
    assert sent == []
    unverified = [row for row in response["snapshot"]["rows"]
                  if row["status"]["code"] == "no_metadata_endpoint"]
    assert len(unverified) == 1
    assert [use["setting"] for use in unverified[0]["uses"]] == [CONNECTIONS]


def test_named_openrouter_connection_key_reaches_only_openrouter(sent):
    response = refresh({CONNECTIONS: connections(
        {"kind": "openai-compatible", "name": "router",
         "api_key": ROUTER_ROW_KEY, "base_url": OPENROUTER_BASE})})
    assert response["outcome"]["reason"] == "finished"
    # Positive twin: the named-row path really runs, and a canonical OpenRouter base
    # yields exactly two OpenRouter reads carrying only this row's own sentinel.
    assert {url for url, _ in sent} == OPENROUTER_URLS
    assert {auth for _, auth in sent} == {"Bearer " + ROUTER_ROW_KEY}
    assert len(sent) == 2


def test_two_named_connections_each_send_only_their_own_key(sent):
    response = refresh({CONNECTIONS: connections(
        {"kind": "openai-compatible", "name": "oai",
         "api_key": OPENAI_ROW_KEY, "base_url": OPENAI_BASE},
        {"kind": "openai-compatible", "name": "router",
         "api_key": ROUTER_ROW_KEY, "base_url": OPENROUTER_BASE})})
    assert response["outcome"]["reason"] == "finished"
    # Both bases are canonical, so each row binds its own key to its own issuer and
    # both are read. The exact (URL, Authorization) pairs are asserted per host: a
    # single named row cannot distinguish this from an inventory that reuses one
    # row's api_key for every named row, which would carry the first row's sentinel
    # to the other host as well.
    openai_pairs = {pair for pair in sent if pair[0].startswith("https://api.openai.com/")}
    router_pairs = {pair for pair in sent if pair[0].startswith("https://openrouter.ai/")}
    assert openai_pairs == {(url, "Bearer " + OPENAI_ROW_KEY) for url in OPENAI_URLS}
    assert router_pairs == {(url, "Bearer " + ROUTER_ROW_KEY) for url in OPENROUTER_URLS}
    assert len(sent) == 4


def test_keyless_named_openrouter_row_never_borrows_the_openai_key(sent):
    response = refresh({"OPENAI_API_KEY": OPENAI_KEY,
                        CONNECTIONS: connections(
                            {"kind": "openai-compatible", "name": "router",
                             "base_url": OPENROUTER_BASE})})
    assert response["outcome"]["reason"] == "finished"
    # The named row carries no api_key, so it surfaces keyless and is never read,
    # while the flat OpenAI key keeps serving only the built-in OpenAI pair. A named
    # row that fell back to the flat OPENAI_API_KEY would additionally read both
    # OpenRouter endpoints with the OpenAI sentinel.
    assert {url for url, _ in sent} == OPENAI_URLS
    assert {auth for _, auth in sent} == {"Bearer " + OPENAI_KEY}
    assert len(sent) == 2
    # Positive evidence that the row was seen and deliberately not read, rather than
    # dropped: it appears in the snapshot as keyless, attributed to the connection.
    keyless = [row for row in response["snapshot"]["rows"]
               if row["status"]["code"] == "keyless"]
    assert len(keyless) == 1
    assert [use["setting"] for use in keyless[0]["uses"]] == [CONNECTIONS]


# --- Where the host sends a key, asked in both of its generations ---------------------------------------------------
#
# Up to Ouroboros 7.13.0 no function names an OpenRouter address: the sending client's default and the resolver hold
# it. Since 7.13.1 openrouter_attribution names it and the resolver no longer takes it. These stand-ins carry only
# what the skill asks, with the releases' signatures. They refuse a question without settings of its own: the real
# resolver would then read the saved ones, keys included.

UNTIL_7_13_0, SINCE_7_13_1 = "until 7.13.0", "since 7.13.1"
GATEWAY = "https://gateway.example.invalid/v1"
BUILTIN_KEYS = {"openrouter": "router-builtin-sentinel", "anthropic": "anthropic-builtin-sentinel"}
NAMED_KEYS = {"openrouter": "router-named-sentinel", "anthropic": "anthropic-named-sentinel"}


def remove_host(monkeypatch):
    for name in [n for n in sys.modules if n.split(".")[0] == "ouroboros"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "ouroboros", None)  # An import of it now fails, installed or not.


def install_host(monkeypatch, generation, *, sender=OPENROUTER_BASE, resolver=OPENROUTER_BASE, owner=OPENROUTER_BASE,
                 anthropic=ANTHROPIC_BASE, search_takes_target=True, **modules):
    """A synthetic host. An address of None makes its holder fail, `...` leaves the holder out. Returns the
    questions its resolver was asked."""
    asked = []

    def resolved(model, settings, openrouter):
        assert settings is not None and set(settings) == {CONNECTIONS}
        kind, _, name = model.partition("::")[0].partition("@")
        assert [(row["kind"], row["name"]) for row in settings[CONNECTIONS]] == ([(kind, name)] if name else [])
        asked.append((model, settings))
        base = {"openrouter": openrouter, "anthropic": anthropic}[kind]
        if base is None:
            raise RuntimeError("a synthetic host failure")
        return {"base_url": base}

    if generation == UNTIL_7_13_0:
        def resolve_target(model, settings=None, *, api_key_override=None, openrouter_base_url=resolver):
            return resolved(model, settings, openrouter_base_url)
    else:
        def resolve_target(model, settings=None, *, api_key_override=None, require_configured=False):
            return resolved(model, settings, OPENROUTER_BASE)

    class LLMClient:
        def __init__(self, api_key=None, base_url=sender):
            raise AssertionError("the skill builds no client")

    def openrouter_connection_base_url(connection):
        if not connection and owner is None:
            raise RuntimeError("a synthetic host failure")
        return OPENROUTER_BASE if connection else owner

    if search_takes_target:
        def anthropic_web_search_server_tool(*, api_key, model, query, target=None):
            raise AssertionError("the skill runs no search")
    else:
        def anthropic_web_search_server_tool(*, api_key, model, query):
            raise AssertionError("the skill runs no search")

    parts = {"llm_routing": {"resolve_target": resolve_target},
             "llm_anthropic": {"anthropic_web_search_server_tool": anthropic_web_search_server_tool},
             "openrouter_attribution": {}, **modules}
    if sender is not ...:
        parts["llm"] = {"LLMClient": LLMClient}
    if generation == SINCE_7_13_1 and owner is not ...:
        parts["openrouter_attribution"] = {"openrouter_connection_base_url": openrouter_connection_base_url}
    remove_host(monkeypatch)
    package = ModuleType("ouroboros")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "ouroboros", package)
    for name, attributes in parts.items():
        module = ModuleType("ouroboros." + name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    for variable in ("ANTHROPIC_BASE_URL", "OUROBOROS_EXTENSION_PROCESS_CHILD"):
        monkeypatch.delenv(variable, raising=False)
    return asked


def routed_settings(*kinds):
    """One built-in and one named key of each kind."""
    return {**{kind.upper() + "_API_KEY": BUILTIN_KEYS[kind] for kind in kinds},
            CONNECTIONS: connections(*({"kind": kind, "name": "work", "api_key": NAMED_KEYS[kind]} for kind in kinds))}


def refused_as(response, sent, kind):
    """{source: why its key was not read}, after checking that exactly the other keys left, to their issuer only."""
    codes = {row["uses"][0]["source"]: row["status"]["code"] for row in response["snapshot"]["rows"]}
    refused = {source: code for source, code in codes.items() if code in (
        "endpoint_unknown", "custom_endpoint", "regional_endpoint")}
    keys = [key for source, key in (("builtin", BUILTIN_KEYS[kind]), ("connection", NAMED_KEYS[kind]))
            if source not in refused]
    urls, prefix = (OPENROUTER_URLS, "Bearer ") if kind == "openrouter" else (ANTHROPIC_URLS, "")
    assert sorted(sent) == sorted((url, prefix + key) for url in urls for key in keys)
    return refused


@pytest.mark.parametrize("generation", [UNTIL_7_13_0, SINCE_7_13_1])
@pytest.mark.parametrize("kind", ["openrouter", "anthropic"])
def test_each_host_generation_confirms_the_public_address_before_a_key_is_read(sent, monkeypatch, generation, kind):
    asked = install_host(monkeypatch, generation)
    assert refused_as(refresh(routed_settings(kind)), sent, kind) == {}
    # The host is asked about a stand-in row, never about a key.
    assert not any(key in repr(asked) for key in (BUILTIN_KEYS[kind], NAMED_KEYS[kind]))
    assert asked or (generation, kind) == (SINCE_7_13_1, "openrouter")


@pytest.mark.parametrize("generation, changed, refused", [
    # No function names the address: the sending client and the resolver must both hold the public one.
    (UNTIL_7_13_0, {"sender": GATEWAY}, dict.fromkeys(("builtin", "connection"), "custom_endpoint")),
    (UNTIL_7_13_0, {"sender": "https://us.openrouter.ai/api/v1"},
     dict.fromkeys(("builtin", "connection"), "regional_endpoint")),
    (UNTIL_7_13_0, {"sender": ...}, dict.fromkeys(("builtin", "connection"), "endpoint_unknown")),
    (UNTIL_7_13_0, {"resolver": GATEWAY}, dict.fromkeys(("builtin", "connection"), "custom_endpoint")),
    (UNTIL_7_13_0, {"resolver": None}, dict.fromkeys(("builtin", "connection"), "endpoint_unknown")),
    # The function names it, for the built-in connection from the installation's own choice. When it fails or is
    # gone, the older release's evidence, still public here, does not stand in for it.
    (SINCE_7_13_1, {"owner": GATEWAY}, {"builtin": "custom_endpoint"}),
    (SINCE_7_13_1, {"owner": "https://eu.openrouter.ai/api/v1"}, {"builtin": "regional_endpoint"}),
    (SINCE_7_13_1, {"owner": None}, {"builtin": "endpoint_unknown"}),
    (SINCE_7_13_1, {"owner": ...}, dict.fromkeys(("builtin", "connection"), "endpoint_unknown")),
])
def test_an_openrouter_key_the_host_sends_elsewhere_or_says_nothing_of_is_not_read(
        sent, monkeypatch, generation, changed, refused):
    install_host(monkeypatch, generation, **changed)
    assert refused_as(refresh(routed_settings("openrouter")), sent, "openrouter") == refused


def test_without_a_host_to_ask_no_routed_key_is_read(sent, monkeypatch):
    remove_host(monkeypatch)
    response = refresh(routed_settings("openrouter", "anthropic"))
    assert sent == []
    assert [row["status"]["code"] for row in response["snapshot"]["rows"]] == ["endpoint_unknown"] * 4


@pytest.mark.parametrize("generation", [UNTIL_7_13_0, SINCE_7_13_1])
@pytest.mark.parametrize("host, environment, builtin, named", [
    ({"anthropic": GATEWAY}, {}, "custom_endpoint", "custom_endpoint"),
    ({"anthropic": None}, {}, "endpoint_unknown", "endpoint_unknown"),
    # The web search sends the built-in key to this variable's address, which an isolated child cannot see. A named
    # key follows it only where the search is not given the connection's own target.
    ({}, {"ANTHROPIC_BASE_URL": GATEWAY}, "custom_endpoint", None),
    ({}, {"OUROBOROS_EXTENSION_PROCESS_CHILD": "1"}, "endpoint_unknown", None),
    ({"search_takes_target": False}, {"ANTHROPIC_BASE_URL": GATEWAY}, "custom_endpoint", "custom_endpoint"),
    ({"search_takes_target": False}, {"OUROBOROS_EXTENSION_PROCESS_CHILD": "1"}, "endpoint_unknown", "endpoint_unknown"),
    ({"search_takes_target": False}, {"ANTHROPIC_BASE_URL": "https://api.anthropic.com/"}, None, None),
])
def test_an_anthropic_key_is_read_only_while_every_host_reader_sends_it_to_the_public_api(
        sent, monkeypatch, generation, host, environment, builtin, named):
    install_host(monkeypatch, generation, **host)
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)
    expected = {source: code for source, code in (("builtin", builtin), ("connection", named)) if code}
    assert refused_as(refresh(routed_settings("anthropic")), sent, "anthropic") == expected


MEMBERSHIP = "https://membership.example.invalid/v1"


@pytest.mark.parametrize("profile, owner, base, code", [
    ("kimi-code", "kimi_code", MEMBERSHIP, "no_metadata_endpoint"),
    ("Kimi-Code ", "kimi_code", MEMBERSHIP, "no_metadata_endpoint"),
    ("kimi-code", "kimi_code", OPENROUTER_BASE, "refused_by_ouroboros"),
    ("kimi-code", None, MEMBERSHIP, "endpoint_unknown"),
    ("qwencloud", "qwencloud", MEMBERSHIP, "no_metadata_endpoint"),
    ("qwencloud", "qwencloud", OPENAI_BASE, "refused_by_ouroboros"),
    ("another-plan", "kimi_code", MEMBERSHIP, "unknown_profile"),
])
def test_a_profile_names_its_own_service_and_its_key_is_not_sent(sent, monkeypatch, profile, owner, base, code):
    # The owner accepts one address, whatever issuer the saved Base URL resembles.
    modules = {owner: {owner + "_address": lambda value: value if value == MEMBERSHIP else ""}} if owner else {}
    install_host(monkeypatch, SINCE_7_13_1, **modules)
    response = refresh({CONNECTIONS: connections({"kind": "openai-compatible", "name": "plan", "profile": profile,
                                                  "base_url": base, "api_key": CUSTOM_KEY})})
    assert [row["status"]["code"] for row in response["snapshot"]["rows"]] == [code]
    assert sent == []


def test_a_provider_without_a_reader_is_named_and_its_secret_is_not_requested(sent):
    requested = set()

    class Recorded(Settings):
        def get_settings_state(self, keys):
            requested.update(keys)
            return super().get_settings_state(keys)

    board = plugin.Board(Recorded({"AIMLAPI_API_KEY": "aimlapi-builtin-sentinel", CONNECTIONS: connections(
        {"kind": "aimlapi", "name": "mixed", "api_key": "aimlapi-named-sentinel"})}))
    try:
        snapshot = board.refresh()["snapshot"]
    finally:
        board.close()
    assert sent == []
    assert [(row["provider_label"], row["status"]["code"]) for row in snapshot["rows"]] == [("AI/ML API", "unsupported")]
    assert "AI/ML API" in [kind["label"] for kind in snapshot["unsupported_builtin"]]
    # What it asks for is what its manifest is granted, the three management slots included, and nothing else.
    manifest = (ROOT / "skills/provider_keys/SKILL.md").read_text(encoding="utf-8").split("---")[1]
    granted = re.search(r"^env_from_settings:\n((?:  - \w+\n)+)", manifest, re.M)[1].replace("  - ", "").split()
    assert requested == set(granted) and "AIMLAPI_API_KEY" not in granted
    assert [slot[0] for slot in keys_settings.MANAGEMENT] == [
        "OPENROUTER_ANTHROPIC_MANAGEMENT_KEY", "OPENROUTER_MANAGEMENT_KEY", "OPENROUTER_PERSONAL_MANAGE_KEY"]


# --- The extra certificate bundle ---------------------------------------------------------------------------------
#
# A loopback stand-in serves OpenRouter's two metadata routes over real TLS behind fictitious throwaway
# authorities, made once per module with OpenSSL at test time: nothing key-shaped is committed, and the
# generated material lives only in this test run's temporary directory. CA_A and CA_B are self-signed;
# LEAF_IP names only 127.0.0.1 and LEAF_ELSEWHERE only provider.invalid, both signed by CA_A, each over
# its own private key. No system trust holds them, so the default trust refuses LEAF_IP until a bundle
# adds CA_A.

BUNDLE = "OUROBOROS_EXTRA_CA_BUNDLE"
ROUTER_KEY = "sk-router-tls-sentinel"
TLS_ROUTES = ("key", "credits")

CA_REQUEST = """[req]
prompt = no
distinguished_name = dn
x509_extensions = v3_ca
[dn]
CN = provider keys test {name}
[v3_ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
"""
LEAF_REQUEST = """[req]
prompt = no
distinguished_name = dn
[dn]
CN = {host}
"""


def leaf_extensions(san):
    return ("basicConstraints = critical, CA:FALSE\n"
            "keyUsage = critical, digitalSignature, keyEncipherment\n"
            "extendedKeyUsage = serverAuth\n"
            "subjectKeyIdentifier = hash\n"
            "authorityKeyIdentifier = keyid, issuer\n"
            f"subjectAltName = {san}\n")


@pytest.fixture(scope="module")
def authorities(tmp_path_factory):
    """The throwaway TLS material: two authorities and both leaf pairs, made once per module.

    The same OpenSSL command line serves CI's Ubuntu and a Mac's LibreSSL, and the generated
    keys never leave this run's temporary directory.
    """
    home = tmp_path_factory.mktemp("provider-keys-tls")

    def run(*args):
        done = subprocess.run(("openssl", *args), cwd=home, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr

    def authority(name):
        (home / f"{name}.cnf").write_text(CA_REQUEST.format(name=name.replace("-", " ")))
        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key",
            "-out", f"{name}.pem", "-days", "365", "-config", f"{name}.cnf")

    def leaf(host, san):
        stem = host.replace(".", "-")
        (home / f"{stem}-req.cnf").write_text(LEAF_REQUEST.format(host=host))
        (home / f"{stem}.ext").write_text(leaf_extensions(san))
        run("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{stem}.key",
            "-out", f"{stem}.csr", "-config", f"{stem}-req.cnf")
        run("x509", "-req", "-in", f"{stem}.csr", "-CA", "ca-a.pem", "-CAkey", "ca-a.key",
            "-CAcreateserial", "-out", f"{stem}.pem", "-days", "365", "-extfile", f"{stem}.ext")

    authority("ca-a")
    authority("ca-b")
    leaf("127.0.0.1", "IP:127.0.0.1")
    leaf("provider.invalid", "DNS:provider.invalid")
    return SimpleNamespace(
        ca_a=home / "ca-a.pem", ca_b=home / "ca-b.pem", leaf_key=home / "127-0-0-1.key",
        leaf_ip=(home / "127-0-0-1.pem", home / "127-0-0-1.key"),
        elsewhere=(home / "provider-invalid.pem", home / "provider-invalid.key"))


def write_bundle(tmp_path, certificate, name="corporate-ca.pem"):
    """The usual bundle: a copy of one generated authority's certificate, under the test's own tmp_path."""
    bundle = tmp_path / name
    bundle.write_bytes(Path(certificate).read_bytes())
    return bundle


class Loopback(ThreadingHTTPServer):
    """Counts every TCP connection before its handshake and records each request that got past it."""

    def __init__(self, pair, redirect, forbid_key=False):
        self.tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        self.tls.load_cert_chain(*pair)
        self.redirect, self.connections, self.requests = redirect, 0, []
        self.forbid_key = forbid_key
        super().__init__(("127.0.0.1", 0), Route)
        self.url = f"https://127.0.0.1:{self.server_address[1]}"
        self.thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def get_request(self):
        sock, address = self.socket.accept()
        self.connections += 1
        return self.tls.wrap_socket(sock, server_side=True), address

    def handle_error(self, request, address):
        pass  # A client that ends the exchange early is an expected outcome here.

    def close(self):
        self.shutdown()
        self.server_close()
        self.thread.join(5)


class Route(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        custom = getattr(self.server, "body", None)
        body = custom(urlsplit(self.path)) if custom else BODIES.get("https://openrouter.ai" + self.path)
        payload = b""
        if self.server.redirect and self.path == "/api/v1/credits":
            self.send_response(302)
            self.send_header("Location", self.server.url + "/api/v1/elsewhere")
        elif self.server.forbid_key and self.path == "/api/v1/key":
            self.send_response(403)
        elif body is None:
            self.send_response(404)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            payload = json.dumps(body).encode()
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def provider(monkeypatch, authorities, host_openrouter):
    """Start the loopback stand-in and point OpenRouter's two reads at it."""
    servers = []

    def start(pair=None, redirect=False, *, forbid_key=False):
        server = Loopback(pair or authorities.leaf_ip, redirect, forbid_key=forbid_key)
        servers.append(server)
        for endpoint in TLS_ROUTES:
            monkeypatch.setitem(keys_adapters.URLS["openrouter"], endpoint, f"{server.url}/api/v1/{endpoint}")
        return server

    yield start
    for server in servers:
        server.close()


def openrouter(response):
    rows = [row for row in response["snapshot"]["rows"] if row["kind"] == "openrouter"]
    assert len(rows) == 1
    return rows[0]


def reasons(row):
    return {u["endpoint"]: u["reason"] for u in row["unavailable"] if u["endpoint"] in TLS_ROUTES}


def assert_unnamed(response, bundle):
    """The published refresh never names the bundle's path or file."""
    published = json.dumps(response)
    assert json.dumps(str(bundle))[1:-1] not in published
    assert bundle.name not in published


def test_the_bundle_context_is_the_default_one_plus_the_file(authorities, tmp_path, monkeypatch):
    assert keys_adapters.https_context("") is None
    (tmp_path / "ca.pem").write_bytes(authorities.ca_a.read_bytes())
    monkeypatch.setenv("HOME", str(tmp_path))  # A leading ~ expands as the core expands it.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    context, default = keys_adapters.https_context("~/ca.pem"), ssl.create_default_context()
    assert (context.verify_mode, context.check_hostname) == (ssl.CERT_REQUIRED, True)
    assert (context.verify_flags, context.minimum_version) == (default.verify_flags, default.minimum_version)
    assert context.cert_store_stats()["x509"] == default.cert_store_stats()["x509"] + 1


def test_an_unresolved_home_is_unreadable_without_probing_a_relative_path(sent, monkeypatch, host_openrouter):
    bundle = Path("~unknown-test-account") / "corporate-ca.pem"
    expanduser = Path.expanduser
    expanded, probed = [], []

    # Simulate pathlib's failure for this path without depending on the host's account lookup.
    def unresolved_home(path):
        if path == bundle:
            expanded.append(path)
            raise RuntimeError("test home directory is unavailable")
        return expanduser(path)

    def record_probe(path, *_args, **_kwargs):
        probed.append(path)
        raise FileNotFoundError(path)

    monkeypatch.setattr(Path, "expanduser", unresolved_home)
    monkeypatch.setattr(keys_adapters, "_bundle_identity", record_probe)
    monkeypatch.setattr(keys_adapters, "open", record_probe, raising=False)
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(bundle)})
    row = openrouter(response)
    assert reasons(row) == dict.fromkeys(TLS_ROUTES, "ca_bundle_unreadable")
    assert row["status"]["code"] == "ca_bundle_unreadable"
    assert_unnamed(response, bundle)
    assert (probed, sent) == ([], [])
    assert expanded  # At least one request exercised the injected failure.


def test_the_bundle_adds_its_authority_to_the_default_trust(provider, authorities, tmp_path, monkeypatch):
    server = provider()
    bundle = write_bundle(tmp_path, authorities.ca_a)
    # A default ProxyHandler would use the proxy: the lowercase exclusion wins
    # over the uppercase one. Keep the proxy destination on our own test socket.
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, server.url.replace("https:", "http:", 1))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "provider.invalid")
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(bundle)})
    assert (response["outcome"]["reason"], response["outcome"]["succeeded"]) == ("finished", 2)
    assert sorted(server.requests) == [("/api/v1/credits", "Bearer " + ROUTER_KEY),
                                       ("/api/v1/key", "Bearer " + ROUTER_KEY)]
    assert openrouter(response)["status"]["level"] == "ok"
    settings = response["snapshot"]["settings"]
    assert (settings["state"], settings["not_granted"], settings["disabled"]) == ("ok", [], [])
    assert_unnamed(response, bundle)


@pytest.mark.parametrize("values", [{}, {BUNDLE: "   "}], ids=["unset", "blank"])
def test_without_a_bundle_the_default_trust_refuses_a_private_authority(provider, values):
    server = provider()
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY, **values})
    row = openrouter(response)
    assert reasons(row) == {"key": "tls_untrusted", "credits": "tls_untrusted"}
    assert (row["status"]["code"], row["status"]["text"]) == (
        "tls_untrusted", keys_snapshot.MESSAGES["tls_untrusted"])
    assert response["snapshot"]["settings"]["not_granted"] == []
    # Refused at the handshake: the sentinel never travelled.
    assert (server.connections, server.requests) == (2, [])


def test_the_bundle_keeps_the_host_name_check(provider, authorities, tmp_path):
    server = provider(authorities.elsewhere)
    bundle = write_bundle(tmp_path, authorities.ca_a)
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(bundle)})
    # The trusted authority signed this certificate for another name.
    assert reasons(openrouter(response)) == {"key": "tls_untrusted", "credits": "tls_untrusted"}
    assert (server.connections, server.requests) == (2, [])


def test_the_bundle_keeps_redirects_unfollowed(provider, authorities, tmp_path):
    server = provider(redirect=True)
    bundle = write_bundle(tmp_path, authorities.ca_a)
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(bundle)})
    credits = next(u for u in openrouter(response)["unavailable"] if u["endpoint"] == "credits")
    assert (credits["reason"], credits["status"]) == ("provider_error", 302)
    assert sorted(path for path, _ in server.requests) == ["/api/v1/credits", "/api/v1/key"]


def test_trusted_tls_preserves_the_provider_http_refusal(provider, authorities, tmp_path):
    server = provider(forbid_key=True)
    bundle = write_bundle(tmp_path, authorities.ca_a)
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(bundle)})
    row = openrouter(response)
    assert reasons(row) == {"key": "forbidden"}
    assert next(u["status"] for u in row["unavailable"] if u["endpoint"] == "key") == 403
    assert response["outcome"]["succeeded"] == 1
    assert sorted(path for path, _ in server.requests) == ["/api/v1/credits", "/api/v1/key"]


def test_a_withheld_bundle_is_named_and_the_default_trust_stays(provider, authorities, tmp_path):
    server = provider()
    bundle = write_bundle(tmp_path, authorities.ca_a)
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(bundle)}, withheld=(BUNDLE,))
    settings = response["snapshot"]["settings"]
    assert (settings["state"], settings["not_granted"], settings["disabled"]) == ("not_granted", [BUNDLE], [])
    assert reasons(openrouter(response)) == {"key": "tls_untrusted", "credits": "tls_untrusted"}
    assert (server.connections, server.requests) == (2, [])
    assert_unnamed(response, bundle)


UNUSABLE = {
    "missing": (lambda path, trust: None, "ca_bundle_unreadable"),
    "folder": (lambda path, trust: path.mkdir(), "ca_bundle_unreadable"),
    "empty": (lambda path, trust: path.write_bytes(b""), "ca_bundle_invalid"),
    "text": (lambda path, trust: path.write_text("not a certificate\n"), "ca_bundle_invalid"),
    "key only": (lambda path, trust: path.write_bytes(trust.leaf_key.read_bytes()), "ca_bundle_invalid"),
    "binary": (lambda path, trust: path.write_bytes(ssl.PEM_cert_to_DER_cert(trust.ca_a.read_text())),
               "ca_bundle_der"),
}


@pytest.mark.parametrize("shape", UNUSABLE)
def test_an_unusable_bundle_sends_nothing_and_says_why_without_the_path(provider, authorities, tmp_path, shape):
    server = provider()
    make, reason = UNUSABLE[shape]
    bundle = tmp_path / "corporate-ca.pem"
    make(bundle, authorities)
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(bundle)})
    row = openrouter(response)
    assert reasons(row) == {"key": reason, "credits": reason}
    assert (row["status"]["code"], row["status"]["text"]) == (reason, keys_snapshot.MESSAGES[reason])
    assert server.connections == 0  # Not even a handshake.
    assert_unnamed(response, bundle)


def test_a_changed_bundle_takes_effect_at_the_next_request(provider, authorities, tmp_path, monkeypatch):
    server = provider()
    first = write_bundle(tmp_path, authorities.ca_a, "first.pem")
    second = write_bundle(tmp_path, authorities.ca_b, "second.pem")
    api = Settings({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(first)})
    board = plugin.Board(api)
    try:
        assert openrouter(board.refresh())["status"]["level"] == "ok"
        # Another path is a settings change, so Refresh need not wait out the manual interval.
        api.values[BUNDLE] = str(second)
        row = openrouter(board.refresh())
        assert reasons(row) == {"key": "tls_untrusted", "credits": "tls_untrusted"}
        # The earlier figures stay, shown as an older reading.
        assert (row["status"]["level"], row["credits"]["remaining_usd"]) == ("warn", 1.5)
        # New contents under the same path are read at the next request, not cached.
        second.write_bytes(authorities.ca_a.read_bytes())
        monkeypatch.setattr(plugin, "MANUAL", 0)
        assert openrouter(board.refresh())["status"]["level"] == "ok"
    finally:
        board.close()
    assert len(server.requests) == 4


def test_a_bundle_swapped_while_it_is_read_is_refused_not_mixed(authorities, tmp_path, monkeypatch):
    bundle = write_bundle(tmp_path, authorities.ca_a)
    replacement = write_bundle(tmp_path, authorities.ca_b, "replacement.pem")
    real = ssl.create_default_context

    def swap_midway():
        replacement.replace(bundle)  # A concurrent writer replaces the file between reads.
        return real()

    monkeypatch.setattr(keys_adapters.ssl, "create_default_context", swap_midway)
    with pytest.raises(keys_adapters.BundleError) as refused:
        keys_adapters.https_context(str(bundle))
    assert refused.value.reason == "ca_bundle_changed"


# --- The request is confirmed after its trust is prepared ---------------------------------------------------------
#
# The trust is built off the board's lock, so the world can change while it is being prepared.
# Each case below changes it exactly there, at the preparation's single seam, and asserts the
# request that was already leaving never leaves: the loopback stand-in sees neither a
# handshake nor a request, so nothing but the abort can explain the counts.


def openrouter_job(board):
    """The board's readable OpenRouter credential and the identity bound to it, after one sync."""
    with board.lock:
        board.sync()
    cred = next(c for c in board.creds if c.kind == "openrouter")
    return cred, (board.ids[cred.identity], "key")


def _switch_bundle(board, api, trust, tmp):
    api.values[BUNDLE] = str(write_bundle(tmp, trust.ca_b, "second.pem"))


def _rotate_key(board, api, trust, tmp):
    api.values["OPENROUTER_API_KEY"] = "sk-rotated-sentinel"


MIDWAY = (
    ("the host closed settings access", lambda board, api, trust, tmp: board.close(), 10),
    ("the operator switched the bundle path", _switch_bundle, 10),
    ("the key was rotated", _rotate_key, 10),
    # Longer than the request's whole remaining budget.
    ("the request's deadline expired", lambda board, api, trust, tmp: time.sleep(0.05), 0.02),
)


@pytest.mark.parametrize("case", MIDWAY, ids=[case[0] for case in MIDWAY])
def test_the_world_changed_while_the_trust_was_built_sends_nothing(
        provider, authorities, tmp_path, monkeypatch, case):
    _, disturb, budget = case
    server = provider()
    api = Settings({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(write_bundle(tmp_path, authorities.ca_a))})
    board = plugin.Board(api)
    real = keys_adapters.https_context

    def midway(path):
        disturb(board, api, authorities, tmp_path)
        return real(path)

    monkeypatch.setattr(keys_adapters, "https_context", midway)
    try:
        cred, ident = openrouter_job(board)
        # The request prepared for the withdrawn world is not sent; the next refresh reads
        # the new settings instead.
        assert board.fetch(cred, ident, time.monotonic() + budget) is None
    finally:
        board.close()
    # Neither the withdrawn sentinel nor the rotated one travelled.
    assert (server.connections, server.requests) == (0, [])


def test_a_withdrawn_job_stays_retired_when_the_same_key_is_restored(sent, monkeypatch, host_openrouter):
    setting = "OPENROUTER_API_KEY"
    api = Settings({setting: ROUTER_KEY})
    board = plugin.Board(api)
    try:
        cred, ident = openrouter_job(board)

        def midway(_bundle):
            api.withheld.add(setting)
            assert board.snapshot()["settings"]["not_granted"] == [setting]
            assert cred.identity not in board.ids
            api.withheld.remove(setting)  # The final sync sees precisely the original bytes.

        with monkeypatch.context() as during_preparation:
            during_preparation.setattr(keys_adapters, "https_context", midway)
            assert board.fetch(cred, ident, time.monotonic() + 10) is None
        assert not sent
        restored, new_ident = openrouter_job(board)
        assert restored.identity == cred.identity and new_ident[0] != ident[0]
        assert board.fetch(restored, new_ident, time.monotonic() + 10)[0]["status"] == 200
        assert sent == [("https://openrouter.ai/api/v1/key", "Bearer " + ROUTER_KEY)]
    finally:
        board.close()


def test_the_trust_preparation_never_blocks_a_snapshot(provider, authorities, tmp_path, monkeypatch):
    server = provider()
    bundle = write_bundle(tmp_path, authorities.ca_a)
    board = plugin.Board(Settings({"OPENROUTER_API_KEY": ROUTER_KEY, BUNDLE: str(bundle)}))
    real = keys_adapters.https_context
    building, built = threading.Event(), threading.Event()

    def parked_midway(path):
        building.set()
        assert built.wait(10)
        return real(path)

    monkeypatch.setattr(keys_adapters, "https_context", parked_midway)
    reader, outcome = None, []
    try:
        cred, ident = openrouter_job(board)
        reader = threading.Thread(target=lambda: outcome.append(
            board.fetch(cred, ident, time.monotonic() + 30)))
        reader.start()
        assert building.wait(10)
        views, seen = [], threading.Event()

        def watch():
            views.append(board.snapshot())
            seen.set()

        watcher = threading.Thread(target=watch)
        watcher.start()
        # The snapshot must answer while the preparation is still parked: the file read
        # runs off the lock, so no snapshot or refresh waits on it.
        assert seen.wait(5), "a snapshot blocked while the trust was being prepared"
        watcher.join(10)
        assert views[0]["settings"]["state"] == "ok"
        assert [row["kind"] for row in views[0]["rows"]] == ["openrouter"]
    finally:
        built.set()
        if reader:
            reader.join(10)
        board.close()
    # The parked request itself still ran to its normal end once released.
    assert outcome[0][0]["status"] == 200
    assert server.requests == [("/api/v1/key", "Bearer " + ROUTER_KEY)]


@pytest.mark.parametrize("base, reason", [
    (None, "endpoint_unknown"), ("https://eu.openrouter.ai/api/v1", "regional_endpoint"),
    ("https://elsewhere.invalid/api/v1", "custom_endpoint"),
])
def test_an_unconfirmed_host_issuer_does_not_receive_a_built_in_key(sent, monkeypatch, base, reason):
    remove_host(monkeypatch)
    monkeypatch.setattr(keys_settings, "host_answer", lambda *_: base)
    response = refresh({"OPENROUTER_API_KEY": ROUTER_KEY})
    assert openrouter(response)["status"]["code"] == reason
    assert not sent


MANAGEMENT_SETTING = "OPENROUTER_PERSONAL_MANAGE_KEY"
MANAGEMENT_KEY = "synthetic-management-sentinel"
WORKSPACE = "aabbccdd-0123-4567-89ab-aabbccddeeff"


@pytest.fixture
def management_provider(provider, monkeypatch):
    server = provider()
    for endpoint in keys_management.URLS:
        monkeypatch.setitem(keys_management.URLS, endpoint, f"{server.url}/api/v1/{endpoint}")
    monkeypatch.setitem(keys_management.URLS_ALL, "workspaces", f"{server.url}/api/v1/workspaces")

    def body(parsed):
        name = parsed.path.rsplit("/", 1)[-1]
        query = parse_qs(parsed.query)
        if name == "workspaces":
            return {"data": [{"id": WORKSPACE}], "total_count": 1}
        if name in ("keys", "byok") and query.get("workspace_id") != [WORKSPACE]:
            return None
        if name == "keys":
            return {"data": [{"name": "Example reader", "limit": 9, "limit_remaining": 6}]
                    if query.get("offset") == ["0"] else []}
        if name == "byok":
            return {"data": [{"id": "fixture-credential", "workspace_id": WORKSPACE,
                              "provider": "anthropic", "name": "Example BYOK · $10 · 12"}], "total_count": 1}
        if name == "activity":
            yesterday = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86_400))
            return {"data": [{"date": yesterday, "provider_name": "Anthropic", "usage": 0.25,
                              "byok_usage_inference": 1.0}]}
        return BODIES.get("https://openrouter.ai" + parsed.path)

    server.body = body
    return server


def test_management_uses_the_granted_bundle_through_pagination(management_provider, authorities, tmp_path):
    bundle = write_bundle(tmp_path, authorities.ca_a)
    result = refresh({MANAGEMENT_SETTING: MANAGEMENT_KEY, BUNDLE: str(bundle)})
    assert result["outcome"]["succeeded"] == 4
    [account] = result["snapshot"]["accounts"]
    assert account["credits"]["remaining_usd"] == 1.5
    assert account["keys_scope"]["complete"] and account["byok_scope"]["complete"]
    assert account["api_keys"][0]["remaining_usd"] == 6
    seen = [urlsplit(path).path.rsplit("/", 1)[-1] for path, _ in management_provider.requests]
    assert sorted(seen) == ["activity", "byok", "credits", "keys", "keys", "workspaces"]
    assert {auth for _, auth in management_provider.requests} == {"Bearer " + MANAGEMENT_KEY}
    assert WORKSPACE not in json.dumps(result) and MANAGEMENT_KEY not in json.dumps(result)
    assert_unnamed(result, bundle)


def test_management_rechecks_grants_after_building_page_trust(management_provider, authorities, tmp_path, monkeypatch):
    bundle = write_bundle(tmp_path, authorities.ca_a)
    api = Settings({MANAGEMENT_SETTING: MANAGEMENT_KEY, BUNDLE: str(bundle)})
    board = plugin.Board(api)
    real = keys_adapters.https_context

    def prepare(path):
        # The first keys page has returned; withdraw the key while preparing its next page.
        if any(urlsplit(req).path.endswith("/keys") for req, _ in management_provider.requests):
            api.withheld.add(MANAGEMENT_SETTING)
        return real(path)

    monkeypatch.setattr(keys_adapters, "https_context", prepare)
    try:
        with board.lock:
            board.sync()
        [cred] = board.creds
        ident = board.ids[cred.identity], "keys"
        assert board.fetch(cred, ident, time.monotonic() + 10) is None
    finally:
        board.close()
    assert [urlsplit(req).path for req, _ in management_provider.requests] == ["/api/v1/workspaces", "/api/v1/keys"]


def test_invalid_bundle_stops_every_management_endpoint(management_provider, tmp_path):
    bundle = tmp_path / "unreadable-ca.pem"
    result = refresh({MANAGEMENT_SETTING: MANAGEMENT_KEY, BUNDLE: str(bundle)})
    [account] = result["snapshot"]["accounts"]
    assert {e: meta["reason"] for e, meta in account["endpoints"].items()} == dict.fromkeys(
        ("credits", "activity", "keys", "byok"), "ca_bundle_unreadable")
    assert account["status"]["text"].startswith("Extra certificate bundle could not be read")
    assert (management_provider.connections, management_provider.requests) == (0, [])
    assert_unnamed(result, bundle)


@pytest.mark.parametrize("profile", [None, False, 0, [], {}, True, 1, "invalid"])
def test_invalid_named_profile_never_sends_the_key(sent, profile):
    result = refresh({CONNECTIONS: connections(dict(kind="openai-compatible", name="named",
                     base_url=OPENAI_BASE, api_key=COMPAT_KEY, profile=profile))})
    [row] = result["snapshot"]["rows"]
    assert row["kind"] == "openai-compatible"
    assert row["status"]["code"] == "unknown_profile"
    assert not sent


def test_empty_or_omitted_profile_keeps_the_generic_connection(sent):
    for fields in ({}, {"profile": "  "}):
        refresh({CONNECTIONS: connections(dict(kind="openai-compatible", name="named",
                 base_url=OPENAI_BASE, api_key=COMPAT_KEY, **fields))})
    assert len(sent) == 2 * len(OPENAI_URLS)
    assert {url for url, _ in sent} == OPENAI_URLS


def metadata(at, **fields):
    stamp = keys_adapters.timestamp(at)
    return {"reason": None, "status": 200, "attempt_at": stamp,
            "ok_at": stamp, "read_started_at": stamp, **fields}


@pytest.mark.parametrize("changed_key", [False, True])
def test_late_access_refusal_withdraws_saved_balance(monkeypatch, changed_key):
    board = plugin.Board(Settings({MANAGEMENT_SETTING: MANAGEMENT_KEY}))
    monkeypatch.setattr(plugin, "DEADLINE", 0.15)
    release = threading.Event()

    def fetch(cred, ident, deadline, workspaces):
        if ident[1] == "credits":
            assert release.wait(timeout=3)
            return {"reason": "forbidden", "status": 403}, {}, None
        return metadata(time.time()), {}, None

    monkeypatch.setattr(board, "fetch", fetch)
    try:
        board.sync()
        [rid] = board.ids.values()
        board.records[(rid, "credits")] = (metadata(time.time()), {"credits": {"remaining_usd": 9}}, None)
        [account] = board.refresh()["snapshot"]["accounts"]
        assert account["credits"]["remaining_usd"] == 9
        assert account["endpoints"]["credits"]["phase"] == "unfinished"
        if changed_key:
            board.api.values[MANAGEMENT_SETTING] = "rotated-synthetic"
        [pending] = board.pending
        release.set()
        pending.result(timeout=3)
        [account] = board.snapshot()["accounts"]
        assert account["credits"] is None
        assert account["endpoints"]["credits"].get("status") == (None if changed_key else 403)
        assert not account["endpoints"]["credits"].get("ok_at")
    finally:
        release.set()
        board.close()


def test_late_partial_list_with_access_refusal_replaces_its_cached_workspaces(monkeypatch):
    board = plugin.Board(Settings({MANAGEMENT_SETTING: MANAGEMENT_KEY}))
    monkeypatch.setattr(plugin, "DEADLINE", 0.15)
    release = threading.Event()
    readable, refused = [f"00000000-0000-0000-0000-{i:012}" for i in range(2)]

    def http(url, *_args, **_kwargs):
        path = urlsplit(url).path
        if path.endswith("/workspaces"):
            return 200, {"data": [{"id": w} for w in (readable, refused)]}, {}
        query = parse_qs(urlsplit(url).query)
        if query["workspace_id"][0] == refused:
            assert release.wait(timeout=3)
            return 403, {}, {}
        return 200, {"data": [{"name": "Fresh"}] if query["offset"] == ["0"] else []}, {}

    def fetch(cred, ident, deadline, workspaces):
        if ident[1] == "keys":
            return keys_management.read(MANAGEMENT_KEY, "keys", time.time(), 0.15, inventory=workspaces)
        return metadata(time.time()), {}, None

    monkeypatch.setattr(keys_adapters, "http", http)
    monkeypatch.setattr(board, "fetch", fetch)
    try:
        board.sync()
        [rid] = board.ids.values()
        cached = [keys_management.decode_key({"name": "Previously allowed"}, MANAGEMENT_KEY, ())]
        board.records[(rid, "keys")] = metadata(time.time()), {"api_keys": cached}, ()
        [account] = board.refresh()["snapshot"]["accounts"]
        assert [k["name"] for k in account["api_keys"]] == ["Previously allowed"]
        [pending] = board.pending
        release.set()
        pending.result(timeout=3)
        [account] = board.snapshot()["accounts"]
        assert [k["name"] for k in account["api_keys"]] == ["Fresh"]
        assert account["keys_scope"]["reasons"] == ["forbidden"]
        assert account["keys_scope"]["complete"] is False
    finally:
        release.set()
        board.close()


@pytest.mark.parametrize("rate_limited_last", [False, True])
def test_all_failed_workspaces_keep_access_refusal_and_retry(monkeypatch, rate_limited_last):
    statuses = [500, 403] + ([429] if rate_limited_last else [])
    workspaces = {f"00000000-0000-0000-0000-{i:012}": status for i, status in enumerate(statuses)}

    def http(url, *_args, **_kwargs):
        parsed = urlsplit(url)
        if parsed.path.endswith("/workspaces"):
            return 200, {"data": [{"id": w} for w in workspaces]}, {}
        status = workspaces[parse_qs(parsed.query)["workspace_id"][0]]
        return status, {}, {"retry-after": "3600"} if status == 429 else {}

    monkeypatch.setattr(keys_adapters, "http", http)
    board = plugin.Board(Settings({MANAGEMENT_SETTING: MANAGEMENT_KEY}))
    try:
        board.sync()
        [rid] = board.ids.values()
        ident = rid, "keys"
        at = time.time()
        board.records[ident] = metadata(at), {"api_keys": [keys_management.decode_key({"name": "previous"},
                                                                                     MANAGEMENT_KEY, ())]}, ()
        attempt, fields, mark = keys_management.read(MANAGEMENT_KEY, "keys", at, 2,
                                                     inventory=keys_management.Inventory())
        board.remember(ident, (attempt, fields, mark))
        [account] = board.snapshot()["accounts"]
        assert account["api_keys"] is None
        assert account["endpoints"]["keys"]["reason"] == "forbidden"
        retry = keys_adapters.seconds(account["endpoints"]["keys"].get("retry_at"))
        assert (retry is not None and retry - at >= 3599) if rate_limited_last else retry is None
    finally:
        board.close()


@pytest.mark.parametrize("changed_key", [False, True])
def test_workspace_retry_survives_unreadable_settings_without_saved_figures(monkeypatch, changed_key):
    workspace_keys = []

    def http(url, headers, *_args, **_kwargs):
        endpoint = urlsplit(url).path.rsplit("/", 1)[1]
        if endpoint == "workspaces":
            workspace_keys.append(headers["Authorization"])
            return 429, {}, {"retry-after": "3600"}
        if endpoint == "credits":
            return 200, {"data": {"total_credits": 12, "total_usage": 3}}, {}
        assert endpoint == "activity"
        return 200, {"data": []}, {}

    monkeypatch.setattr(keys_adapters, "http", http)
    board = plugin.Board(Settings({MANAGEMENT_SETTING: MANAGEMENT_KEY}))
    try:
        [first] = board.refresh()["snapshot"]["accounts"]
        assert first["credits"]["remaining_usd"] == 9
        assert len(workspace_keys) == 1
        board.api.values[CONNECTIONS] = "unreadable"
        assert board.snapshot()["accounts"] == []
        del board.api.values[CONNECTIONS]
        if changed_key:
            board.api.values[MANAGEMENT_SETTING] = "rotated-synthetic"
        [restored] = board.snapshot()["accounts"]
        assert restored["credits"] is None
        assert first["id"] != restored["id"]
        [refreshed] = board.refresh()["snapshot"]["accounts"]
        assert len(workspace_keys) == (2 if changed_key else 1)
        if not changed_key:
            for endpoint in ("keys", "byok"):
                assert refreshed["endpoints"][endpoint]["retry_at"] == first["endpoints"][endpoint]["retry_at"]
    finally:
        board.close()


# --- What a management key may no longer see ------------------------------------------------------------------------

MAIN, SIDE = (f"00000000-0000-0000-0000-{i:012}" for i in (1, 2))
WORKSPACE_SCOPED, FORBIDDEN, REJECTED = (403, {"workspace_scoped": True}, {}), (403, {}, {}), (401, {}, {})
LIMITED, FAILED = (429, {}, {"retry-after": "3600"}), (500, {}, {})


def timed_out(query):
    raise TimeoutError


class Account:
    """A synthetic account of two workspaces behind the adapter's HTTP boundary. `answers` holds what an endpoint, or
    (endpoint, workspace) with None for a read without workspace_id, answers from now on: a result or a function of
    the query. Without one the endpoint is readable."""

    def __init__(self, monkeypatch, **settings):
        self.answers, self.requests = {}, []
        monkeypatch.setattr(keys_adapters, "http", self.http)
        self.board = plugin.Board(Settings(settings or {MANAGEMENT_SETTING: MANAGEMENT_KEY}))

    def http(self, url, headers, timeout, cap=0, *, context=None):
        parts = urlsplit(url)
        endpoint, query = parts.path.rsplit("/", 1)[1], parse_qs(parts.query)
        workspace = query.get("workspace_id", [None])[0]
        self.requests.append(endpoint)
        answer = self.answers.get((endpoint, workspace), self.answers.get(endpoint))
        answer = answer(query) if callable(answer) else answer
        return answer or (200, self.body(endpoint, workspace, query), {})

    def body(self, endpoint, workspace, query):
        where = {MAIN: "main", SIDE: "side", None: "own"}[workspace]
        if endpoint == "workspaces":
            return {"data": [{"id": MAIN}, {"id": SIDE}], "total_count": 2}
        if endpoint == "keys":
            row = {"name": where + " key", "disabled": False, "limit": None, "hash": sha256(where.encode()).hexdigest()}
            return {"data": [row] if query["offset"] == ["0"] else []}
        if endpoint == "byok":
            return {"data": [{"id": where, "name": where + " credential", "provider": "anthropic", "disabled": False,
                              "workspace_id": workspace or MAIN}], "total_count": 1}
        if endpoint == "activity":
            return {"data": []}
        return {"data": {"total_credits": 12, "total_usage": 3} if endpoint == "credits" else {"limit": None}}

    def refresh(self):
        self.board.dirty = True  # As after a changed setting: the interval between refreshes is not the subject.
        self.requests.clear()
        return self.board.refresh()["snapshot"]["accounts"][0]

    def look(self):
        return self.board.snapshot()["accounts"][0]

    def finish_late_reads(self):
        for pending in tuple(self.board.pending):
            pending.result(timeout=3)


@pytest.fixture
def account(monkeypatch):
    account = Account(monkeypatch)
    yield account
    account.board.close()


def names(account, reading):
    rows = account[reading]
    return rows if rows is None else sorted(row["name"] for row in rows)


def assert_withdrawn(account, *endpoints):
    for endpoint in endpoints:
        meta = account["endpoints"][endpoint]
        assert account[{"keys": "api_keys"}.get(endpoint, endpoint)] is None
        assert meta["withdrawn"] is True and not meta["ok_at"] and not meta["read_started_at"]
        assert [entry["withdrawn"] for entry in account["unavailable"] if entry["endpoint"] == endpoint] == [True]


@pytest.mark.parametrize("refusal", [WORKSPACE_SCOPED, FORBIDDEN, REJECTED], ids=["workspace key", "403", "401"])
@pytest.mark.parametrize("fallback", [LIMITED, FAILED, timed_out], ids=["rate limited", "failed", "timed out"])
def test_a_refused_workspace_list_withdraws_both_older_lists_their_fallback_cannot_replace(account, refusal, fallback):
    before = account.refresh()
    assert (names(before, "api_keys"), names(before, "byok")) == (
        ["main key", "side key"], ["main credential", "side credential"])
    account.answers.update(workspaces=refusal, keys=fallback, byok=fallback)
    at = time.time()
    after = account.refresh()
    assert_withdrawn(after, "keys", "byok")
    assert after["credits"]["remaining_usd"] == 9  # Read again in this very refresh.
    assert after["status"] == {"level": "warn", "code": "withdrawn", "text": (
        "OpenRouter now refuses part of this account · earlier readings removed: API keys, BYOK keys")}
    retries = [keys_adapters.seconds(after["endpoints"][endpoint]["retry_at"]) for endpoint in ("keys", "byok")]
    assert all(retry - at >= 3599 for retry in retries) if fallback is LIMITED else retries == [None, None]


def test_what_the_key_may_still_read_replaces_the_older_lists_and_stays_under_the_same_refusal(account):
    account.refresh()
    account.answers.update(workspaces=WORKSPACE_SCOPED, byok=FAILED)
    scoped = account.refresh()
    assert names(scoped, "api_keys") == ["own key"]
    assert scoped["keys_scope"]["words"] == "this key sees only its own workspace"
    assert_withdrawn(scoped, "byok")
    # From then on that refusal is the key's usual one: a passing failure keeps the dated figures again.
    account.answers.update(byok=None, keys=FAILED, credits=FAILED, activity=timed_out)
    usual = account.refresh()
    assert (names(usual, "api_keys"), names(usual, "byok")) == (["own key"], ["own credential"])
    assert usual["credits"]["remaining_usd"] == 9 and usual["activity"] is not None
    for endpoint in ("keys", "credits", "activity"):
        assert usual["endpoints"][endpoint]["ok_at"] == scoped["endpoints"][endpoint]["ok_at"]
    # Another kind of refusal, or a key that is refused altogether, is news again.
    account.answers.update(workspaces=REJECTED, byok=FAILED)
    assert_withdrawn(account.refresh(), "keys", "byok", "credits", "activity")


def test_shrunk_access_withdraws_an_older_balance_and_spend_report_too(account):
    account.refresh()
    account.answers.update(workspaces=WORKSPACE_SCOPED, credits=LIMITED, activity=FAILED)
    after = account.refresh()
    assert_withdrawn(after, "credits", "activity")
    assert after["endpoints"]["credits"]["retry_at"]
    assert (names(after, "api_keys"), names(after, "byok")) == (["own key"], ["own credential"])


def test_a_refusal_counts_before_the_reads_behind_it_have_ended(account, monkeypatch):
    release = threading.Event()

    def stalled(query):
        assert release.wait(timeout=3)

    account.refresh()
    account.answers.update(workspaces=WORKSPACE_SCOPED, keys=stalled)
    monkeypatch.setattr(plugin, "PARALLEL", 1)
    monkeypatch.setattr(plugin, "DEADLINE", 0.5)
    try:
        after = account.refresh()
        # The keys read hangs in its fallback; the BYOK and spend reads behind it never started.
        assert after["endpoints"]["keys"]["phase"] == "unfinished"
        assert_withdrawn(after, "keys", "byok")
        assert "byok" not in account.requests
        release.set()
        account.finish_late_reads()
        assert names(account.look(), "api_keys") == ["own key"]
        assert_withdrawn(account.look(), "byok")
    finally:
        release.set()


@pytest.mark.parametrize("refusal", [WORKSPACE_SCOPED, FORBIDDEN, REJECTED], ids=["workspace key", "403", "401"])
def test_a_refusal_that_arrives_after_its_refresh_withdraws_both_lists_at_the_next_look(account, monkeypatch, refusal):
    release = threading.Event()

    def late(query):
        assert release.wait(timeout=3)
        return refusal

    account.refresh()
    account.answers["workspaces"] = late
    monkeypatch.setattr(plugin, "DEADLINE", 0.2)
    try:
        after = account.refresh()
        assert names(after, "api_keys") == ["main key", "side key"]  # Nothing is known to be refused yet.
        # One read hangs in the shared workspace list, the other may have given up waiting for it.
        assert "unfinished" in {after["endpoints"][e]["phase"] for e in ("keys", "byok")}
        release.set()
        account.finish_late_reads()
        account.requests.clear()
        assert_withdrawn(account.look(), "keys", "byok")
        assert account.requests == []  # A look asks no provider.
    finally:
        release.set()


def test_lists_waiting_for_their_retry_after_are_withdrawn_and_keep_it(account):
    account.refresh()
    account.answers["keys"] = LIMITED
    waiting = account.refresh()
    assert names(waiting, "api_keys") == ["main key", "side key"]  # A 429 alone is no refusal.
    account.answers["credits"] = FORBIDDEN
    after = account.refresh()
    assert not {"workspaces", "keys", "byok"} & set(account.requests)
    assert_withdrawn(after, "keys", "byok")
    for endpoint in ("keys", "byok"):
        meta = after["endpoints"][endpoint]
        assert meta["phase"] == "retry_wait"
        assert meta["retry_at"] == waiting["endpoints"][endpoint]["retry_at"]


def test_a_workspace_list_cut_off_by_a_refusal_keeps_only_what_is_read_after_it(account):
    account.refresh()
    account.answers.update(keys=FAILED, byok=FAILED, workspaces=lambda query: (
        200, {"data": [{"id": MAIN}], "total_count": 2}, {}) if query["offset"] == ["0"] else FORBIDDEN)
    assert_withdrawn(account.refresh(), "keys", "byok")
    account.answers.update(keys=None, byok=None)
    after = account.refresh()
    assert (names(after, "api_keys"), names(after, "byok")) == (["main key"], ["main credential"])
    assert after["keys_scope"]["words"] == (
        "1 of 2 workspaces read in full; the rest of the workspace list was refused (403)")


def test_one_refused_workspace_withdraws_the_other_older_list_once(account):
    account.refresh()
    account.answers.update({("keys", SIDE): FORBIDDEN, "byok": FAILED})
    after = account.refresh()
    assert names(after, "api_keys") == ["main key"]
    assert after["keys_scope"]["words"] == "1 of 2 workspaces read in full; a workspace refused access (403)"
    assert_withdrawn(after, "byok")
    # The BYOK read now meets the same workspace's refusal. The keys list already leaves that workspace out.
    account.answers.update({"byok": None, ("byok", SIDE): FORBIDDEN, "keys": FAILED, ("keys", SIDE): FAILED})
    later = account.refresh()
    assert (names(later, "api_keys"), names(later, "byok")) == (["main key"], ["main credential"])


@pytest.mark.parametrize("first, then", [
    (FORBIDDEN, REJECTED), (REJECTED, FORBIDDEN), (FORBIDDEN, FORBIDDEN), (REJECTED, REJECTED)],
    ids=["403 then 401", "401 then 403", "403 again", "401 again"])
@pytest.mark.parametrize("met_by, workspace, readable", [
    ("refused", SIDE, ("main", "side")), ("older", SIDE, ("main",)), ("refused", None, ("own",))],
    ids=["same list", "older list itself", "no workspace list"])
@pytest.mark.parametrize("refused, older", [("keys", "byok"), ("byok", "keys")])
def test_a_refusal_for_another_reason_withdraws_the_other_older_list(
        account, refused, older, met_by, workspace, readable, first, then):
    """The `refused` list, or the `older` one itself, first met `first`. Now the refused list meets `then` in the same
    place, and the read of the older list fails without a refusal of its own."""
    reading, noun = {"keys": ("api_keys", "key"), "byok": ("byok", "credential")}[older]
    listing = {} if workspace else {"workspaces": FAILED}
    account.answers = {**listing, ({"refused": refused, "older": older}[met_by], workspace): first}
    before = account.refresh()
    assert names(before, reading) == [f"{where} {noun}" for where in readable]
    account.answers = {**listing, (refused, workspace): then, older: FAILED}
    after = account.refresh()
    if then is first:  # Its usual refusal: what the key could read beside it stays, with its date.
        assert names(after, reading) == names(before, reading)
        assert after["endpoints"][older]["ok_at"] == before["endpoints"][older]["ok_at"]
    else:
        assert_withdrawn(after, older)


def test_only_a_refusal_met_after_a_reading_counts_against_it():
    reading, other = keys_management.Inventory(), keys_management.Inventory()
    reading.ended = {"byok": 2.0}
    listing = ("workspaces", "forbidden", "forbidden", frozenset())
    other.refusals = {listing: 1.0}
    assert not other.refused_since("byok", reading)  # Access had come back when this list was read.
    other.refusals = {listing: 3.0}
    assert other.refused_since("byok", reading)
    assert other.refused_since("byok", None)  # Nothing is known of how that reading was made.
    reading.refusals = {listing: 1.5}
    assert not other.refused_since("byok", reading)


def test_a_withdrawal_leaves_another_binding_alone(account):
    account.refresh()
    account.answers.update(workspaces=FORBIDDEN, keys=FAILED, byok=FAILED)
    [refused] = [c.identity for c in account.board.creds]
    account.board.api.values[MANAGEMENT_SETTING] = "rotated-synthetic"
    account.answers.clear()
    fresh = account.refresh()
    inventory = keys_management.Inventory()
    inventory.refuse("workspaces", "forbidden", "forbidden", frozenset())
    account.board.withdraw(refused, inventory)
    assert names(account.look(), "api_keys") == names(fresh, "api_keys") == ["main key", "side key"]


@pytest.mark.parametrize("scope, words", [
    (dict(list="forbidden", list_reason="forbidden"), "workspace list refused (403); one workspace shown"),
    (dict(list="workspace_key", list_reason="forbidden"), "this key sees only its own workspace"),
    (dict(list="failed", list_reason="key_rejected"),
     "workspace list not read; one workspace shown; the workspace list was rejected (401)"),
    (dict(list="failed", list_reason="not_found"),
     "workspace list not read; one workspace shown; the workspace list was not found (404)"),
    (dict(list="partial", list_reason="forbidden", workspaces_listed=2, workspaces_read=2, workspaces_total=5),
     "2 of 5 workspaces read in full; the rest of the workspace list was refused (403)"),
    (dict(list="partial", list_reason="transport", reasons=["forbidden", "transport"], workspaces_listed=2,
          workspaces_read=1), "1 of 2+ workspaces read in full; a connection failed; a workspace refused access (403)"),
    (dict(list="complete", reasons=["forbidden"], workspaces_listed=2, workspaces_read=1, workspaces_total=2),
     "1 of 2 workspaces read in full; a workspace refused access (403)"),
])
def test_a_refused_workspace_list_is_not_called_a_refused_workspace(scope, words):
    assert keys_accounts.scope_words(scope) == words


def dated_snapshot(at, *, direct_left=0, listed_left=9, direct_spent=None, direct_interval="lifetime", listed_interval="never",
                   direct_reset=None, keys_phase="read", activity_phase="read", byok_phase="read", key_age=0, states=(False,),
                   grants=(False, False)):
    """An actual backend projection for one configured key and its synthetic account. `grants`: whether the balance
    read with the key itself, and the account's, says that uncounted grant credit may be left."""
    today = datetime.fromtimestamp(at, timezone.utc).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    creds = [keys_settings.Credential("openrouter", "regular", "", [{"source": "builtin", "label": "Built-in key"}]),
             keys_settings.Credential("openrouter_mgmt", "manager", "", [{"setting": MANAGEMENT_SETTING}],
                                      peers=("regular",), account="Test account")]
    row = dict(name="Listed key", ouroboros=True, no_limit=False, disabled=False, limit_usd=10,
               remaining_usd=listed_left, reset=listed_interval, includes_byok=None,
               **{w: {"usage_usd": 0, "byok_usd": 0} for w in ("day", "week", "month")})
    own_credits, account_credits = (
        {"credits": {"total_usd": 20, "used_usd": 10, "remaining_usd": 10, **({"uncounted_grants": True} if left else {})}}
        for left in grants)
    scope = {"complete": True, "list": "complete"}
    credentials = [{"name": "Named bonus", "provider": "anthropic", "amount_usd": 100, "scope": "workspace",
                    "renew_day": 1 if today.day > 1 else 15, "disabled": disabled} for disabled in states]

    def scheduled_read(phase):
        attrs = {"retry_at": keys_adapters.timestamp(at + 60)} if phase == "retry_wait" else {}
        return metadata(at, phase=phase, **attrs)

    records = {("regular", "key"): (metadata(at), {"key_limit": {"limit_usd": 10,
               "remaining_usd": direct_left, "spent_usd": direct_spent, "interval": direct_interval,
               "resets_at": direct_reset}}, None),
               ("regular", "credits"): (metadata(at), own_credits, None),
               ("manager", "credits"): (metadata(at), account_credits, None),
               ("manager", "keys"): (metadata(at-key_age, phase=keys_phase),
                                       {"api_keys": [row], "keys_scope": scope, "peer_listed": [True]}, ("regular",)),
               ("manager", "byok"): (scheduled_read(byok_phase), {"byok": credentials, "byok_scope": scope}, None),
               ("manager", "activity"): (scheduled_read(activity_phase), {"activity": [{"date": yesterday,
                   "provider": "Anthropic", "usage_usd": 1, "byok_usd": 2, "usage_missing": 0, "byok_missing": 0}]}, None)}
    return keys_snapshot.assemble(creds, [], {"state": "ok"}, {c.identity: c.identity for c in creds},
                                  records, at, {"state": "idle"}, {})


CHECK_AT = datetime(2026, 12, 15, 0, 5, tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize("extra", [dict(listed_left=9), dict(listed_left=0, listed_interval="daily"),
    dict(listed_left=0, keys_phase="unfinished"), dict(listed_left=0, key_age=600),
    dict(listed_left=0, direct_reset="2026-12-15T12:00:00Z"), dict(listed_left=0, direct_spent=6)])
def test_configured_card_only_folds_into_a_matching_current_budget(extra):
    assert "shown_in_account" not in dated_snapshot(CHECK_AT, **extra)["rows"][0]
    assert dated_snapshot(CHECK_AT, listed_left=0)["rows"][0]["shown_in_account"] == "manager"


@pytest.mark.parametrize("grants", [(False, False), (True, True), (True, False), (False, True)])
def test_a_card_folds_only_while_both_balances_say_the_same_about_grant_credit(grants):
    row = dated_snapshot(CHECK_AT, listed_left=0, grants=grants)["rows"][0]
    assert ("shown_in_account" in row) == (grants[0] == grants[1])  # The amounts are the same every time.


@pytest.mark.parametrize("endpoint", ["activity", "byok"])
@pytest.mark.parametrize("phase", ["unfinished", "deferred", "retry_wait"])
def test_account_neither_green_nor_estimated_while_reading_missing(endpoint, phase):
    def account(**kw):
        return dated_snapshot(CHECK_AT, **kw)["accounts"][0]

    live = account()
    assert live["status"]["code"] == "ok"
    assert live["providers"][0]["estimate"]["remaining_usd"] == 98
    saved = account(**{endpoint + "_phase": phase})
    assert saved["status"]["level"] == "warn"
    assert saved["endpoints"][endpoint]["ok_at"] == live["endpoints"][endpoint]["ok_at"]
    assert saved["providers"][0]["estimate"]["confident"] is False
    assert saved["providers"][0]["estimate"]["remaining_usd"] is None


@pytest.mark.parametrize("states, counts, doubts", [
    ((False, True), dict(with_amount=1, disabled=1, state_unknown=0), []),
    ((False, None), dict(with_amount=1, disabled=0, state_unknown=1), ["state_unknown"]),
    ((None,), dict(with_amount=0, disabled=0, state_unknown=1), None),
    ((True,), dict(with_amount=0, disabled=1, state_unknown=0), None),
])
def test_only_a_byok_key_reported_as_enabled_counts_as_active(states, counts, doubts):
    [provider] = dated_snapshot(CHECK_AT, states=states)["accounts"][0]["providers"]
    assert {name: provider[name] for name in counts} == counts
    estimate = provider["estimate"]
    if doubts is None:
        assert estimate is None  # No key is known to be active, so none of the named amounts is counted.
    else:
        assert (estimate["amount_usd"], estimate["doubts"]) == (100, doubts)
        assert estimate["remaining_usd"] == (None if doubts else 98)


def widget_key_rows(keys):
    """Run the actual account-row renderer; use a tiny DOM stand-in for the offline Hub suite."""
    script = r"""
const fs = require('node:fs');
class Element {
    constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.style = {}; }
    appendChild(child) { this.children.push(child); return child; }
    setAttribute(key, value) { this.attrs[key] = value; }
}
global.document = { getElementById: () => new Element('root'), createElement: tag => new Element(tag), addEventListener() {} };
global.window = { addEventListener() {} };
const source = fs.readFileSync(process.argv[1], 'utf8');
const startup = '\n    start();';
const at = source.lastIndexOf(startup);
if (at < 0) throw Error('The widget startup seam moved');
eval(source.slice(0, at) + '\n    global.keyRow = keyRow;' + source.slice(at + startup.length));
const keys = JSON.parse(fs.readFileSync(0, 'utf8'));
const account = { endpoints: { keys: { ok_at: new Date().toISOString(), phase: 'read' } } };
const labels = { known: true, current: { day: true }, asOf: 'today' };
const flatten = el => [el, ...el.children.flatMap(flatten)];
console.log(JSON.stringify(keys.map(k => flatten(keyRow(account, k, true, labels))
    .filter(el => el.className === 'left num').map(el => [el.textContent, el.attrs['data-level'] ?? null])[0])));
"""
    return json.loads(subprocess.check_output(["node", "-e", script, str(ROOT / "skills/provider_keys/widget.js")],
                      input=json.dumps(keys), text=True, timeout=10))


def test_widget_remaining_allowance_preserves_cents():
    [rendered] = widget_key_rows([dict(limit_usd=1001, remaining_usd=1000.01, reset="never")])
    assert rendered == ["$1,000.01 left of $1,001", None]


def test_widget_unknown_reset_is_unconfirmed_not_a_current_alarm():
    inputs = [dict(limit_usd=10, remaining_usd=0, **extra)
              for extra in ({}, {"reset": "odd"}, {"reset": "never"}, {"reset": "daily"})]
    assert widget_key_rows(inputs) == [
        ["nothing left of $10 (window unclear)", None], ["nothing left of $10 (window unclear)", None],
        ["nothing left of $10", "bad"], ["nothing left of $10", "bad"],
    ]


@pytest.mark.parametrize("interval, reset, expected", [
    (None, None, "unconfirmed"), ("odd", None, "unconfirmed"), ("lifetime", None, None),
    (None, "2026-12-15T12:00:00Z", None), (None, "2026-12-14T12:00:00Z", "expired"),
])
def test_budget_alert_needs_explicit_lifetime_or_confirmed_window(interval, reset, expected):
    row = dated_snapshot(CHECK_AT, direct_interval=interval, direct_reset=reset)["rows"][0]
    assert row["key_limit"].get("window_state") == expected
    assert (row["status"]["code"] == "limit_reached") == (expected is None)


# --- Names, grant credit and the connections of an account ----------------------------------------------------------

NAMED_SLOT, BUILTIN_SLOT = "OPENROUTER_ANTHROPIC_MANAGEMENT_KEY", "OPENROUTER_MANAGEMENT_KEY"


@pytest.mark.parametrize("name, shown, hidden", [
    ("Team key", "Team key", False), (" Team key ", "Team key", False),
    (None, None, False), ("", None, False), ("   ", None, False), (7, None, False),
    ("long " * 17, None, True), ("AbCdEfGhIjKlMnOpQrStUvWx", None, True), ("bell\x07", None, True),
    ("the " + MANAGEMENT_KEY, None, True),
])
def test_a_name_the_filter_keeps_back_is_not_an_unnamed_key(name, shown, hidden):
    [credential] = keys_management.decode_byok([{"name": name, "provider": "anthropic"}], MANAGEMENT_KEY, ())
    for row in (keys_management.decode_key({"name": name}, MANAGEMENT_KEY, ()), credential):
        assert (row["name"], row["name_hidden"]) == (shown, hidden)


@pytest.mark.parametrize("grants, uncounted", [
    ({}, None), ({"grant_credits": None}, None), ({"grant_credits": 0}, None),
    ({"grant_credits": 5}, True), ({"grant_credits": 5, "grant_usage": 2}, True),
    ({"grant_credits": 5, "grant_usage": 5}, None), ({"grant_credits": 5, "grant_usage": 6}, None),
])
def test_grant_credit_is_flagged_while_some_may_be_left_and_never_added(grants, uncounted):
    fields, _ = keys_adapters.decode("openrouter", "credits", {
        "data": {"total_credits": 10, "total_usage": 10, **grants}})
    credits = fields["credits"]
    assert (credits["total_usd"], credits["used_usd"], credits["remaining_usd"]) == (10, 10, 0)
    assert credits.get("uncounted_grants") is uncounted


def listing(*secrets, **fields):
    """A /keys answer: these regular keys, each by its documented hash."""
    rows = [{"name": "listed key", "disabled": False, "limit": None, "hash": sha256(secret.encode()).hexdigest(), **fields}
            for secret in secrets]
    return lambda query: (200, {"data": rows if query["offset"] == ["0"] else []}, {})


ALPHA, BETA, FLAT = "alpha-regular-sentinel", "beta-regular-sentinel", "flat-regular-sentinel"
ROUTER_ROWS = [{"kind": "openrouter", "name": "first", "label": "Alpha", "api_key": ALPHA},
               {"kind": "openrouter", "name": "second", "label": "Beta", "api_key": BETA}]


@pytest.mark.parametrize("slots, rows, listed, name, confirmed, unmatched", [
    ((NAMED_SLOT,), ROUTER_ROWS, (ALPHA,), "Alpha", True, []),
    ((NAMED_SLOT,), ROUTER_ROWS, (BETA, ALPHA), "Alpha · Beta", True, []),
    # None of them is listed: no name is guessed, and both are named as not matched.
    ((NAMED_SLOT,), ROUTER_ROWS, ("another-sentinel",), "Named OpenRouter connections", False, ["Alpha", "Beta"]),
    # The only connection such a key can be for.
    ((NAMED_SLOT,), ROUTER_ROWS[:1], (ALPHA,), "Alpha", True, []),
    ((NAMED_SLOT,), ROUTER_ROWS[:1], ("another-sentinel",), "Alpha", False, ["Alpha"]),
    ((BUILTIN_SLOT,), ROUTER_ROWS, (FLAT,), "Built-in OpenRouter key", True, []),
    ((BUILTIN_SLOT,), ROUTER_ROWS, (ALPHA,), "Built-in OpenRouter key", False, ["Built-in key"]),
    # One management key saved in both slots is one account: the built-in key is expected in it, too.
    ((NAMED_SLOT, BUILTIN_SLOT), ROUTER_ROWS, (FLAT, BETA), "Beta · Built-in OpenRouter key", True, []),
    ((NAMED_SLOT, BUILTIN_SLOT), ROUTER_ROWS, (BETA,), "Beta · Built-in OpenRouter key", False, ["Built-in key"]),
    ((MANAGEMENT_SETTING,), ROUTER_ROWS, (ALPHA,), "Personal BYOK account", None, []),
])
def test_an_account_takes_the_connections_whose_hashes_its_key_list_holds(
        monkeypatch, host_openrouter, slots, rows, listed, name, confirmed, unmatched):
    account = Account(monkeypatch, **dict.fromkeys(slots, MANAGEMENT_KEY),
                      OPENROUTER_API_KEY=FLAT, **{CONNECTIONS: connections(*rows)})
    account.answers["keys"] = listing(*listed)
    try:
        read = account.refresh()
        labels = {row["id"]: row["uses"][0]["label"] for row in account.board.snapshot()["rows"]}
        folded = {labels[row["id"]] for row in account.board.snapshot()["rows"] if row.get("shown_in_account") == read["id"]}
    finally:
        account.board.close()
    assert (read["account"], read["peer_listed"]) == (name, confirmed)
    assert sorted(labels[rid] for rid in read["peer_unmatched"]) == unmatched
    # Exactly the keys a hash places in this account are drawn there and not on cards of their own.
    expected = {"Alpha": ALPHA, "Beta": BETA} if NAMED_SLOT in slots else {}
    expected.update({"Built-in key": FLAT} if BUILTIN_SLOT in slots else {})
    assert folded == {label for label, secret in expected.items() if secret in listed and label in labels.values()}
    assert not any("peer" in key or "hash" in key for key in read["api_keys"])


def test_two_connections_of_one_account_each_fold_into_their_own_listed_key(monkeypatch, host_openrouter):
    """The rows are told apart by hash: a limit OpenRouter lists for one key does not hide the other's card."""
    account = Account(monkeypatch, **{NAMED_SLOT: MANAGEMENT_KEY, CONNECTIONS: connections(*ROUTER_ROWS)})
    both = listing(ALPHA)({"offset": ["0"]})[1]["data"] + listing(BETA, limit=10, limit_remaining=0)({"offset": ["0"]})[1]["data"]
    account.answers["keys"] = lambda query: (200, {"data": both if query["offset"] == ["0"] else []}, {})
    try:
        account.refresh()
        rows = {row["uses"][0]["label"]: row for row in account.board.snapshot()["rows"]}
    finally:
        account.board.close()
    # Both keys read "no limit" themselves; the list agrees for Alpha only.
    assert "shown_in_account" in rows["Alpha"] and "shown_in_account" not in rows["Beta"]


@pytest.mark.parametrize("values, offered", [
    ({}, []),
    ({"OPENROUTER_API_KEY": FLAT}, [(BUILTIN_SLOT, "Built-in OpenRouter key")]),
    ({CONNECTIONS: connections(*ROUTER_ROWS[:1])}, [(NAMED_SLOT, "Alpha")]),
    ({CONNECTIONS: connections(*ROUTER_ROWS)}, [(NAMED_SLOT, "Named OpenRouter connections")]),
    ({CONNECTIONS: connections({**ROUTER_ROWS[0], "enabled": False})}, [(NAMED_SLOT, "Named OpenRouter connections")]),
    ({CONNECTIONS: connections({**ROUTER_ROWS[0], "name": "default", "enabled": False})},
     [(BUILTIN_SLOT, "Built-in OpenRouter key")]),
    ({CONNECTIONS: connections({**ROUTER_ROWS[0], "kind": "anthropic"})}, []),
])
def test_a_management_key_is_offered_for_each_openrouter_account_known_here(host_openrouter, values, offered):
    board = plugin.Board(Settings(values))
    try:
        slots = board.snapshot()["settings"]["management"]
    finally:
        board.close()
    assert slots == [{"setting": setting, "account": account, "state": "missing"} for setting, account in offered]


# --- The whole widget ------------------------------------------------------------------------------------------------

WIDGET_PAGE = r"""
const fs = require('node:fs');
const [replies, actions] = JSON.parse(fs.readFileSync(0, 'utf8'));
class Element {
    constructor(tag) { Object.assign(this, { tag, childNodes: [], attrs: {}, style: {}, dataset: {}, heard: {} }); }
    get firstChild() { return this.childNodes[0] ?? null; }
    get lastChild() { return this.childNodes.at(-1) ?? null; }
    get textContent() { return this.text ?? this.childNodes.map(node => node.textContent).join(''); }
    set textContent(text) { this.childNodes = [textNode(text)]; }
    get outerHTML() { return JSON.stringify(this, (key, value) => key === 'heard' ? undefined : value); }
    appendChild(node) { this.childNodes.push(...(node.tag === '#fragment' ? node.childNodes : [node])); return node; }
    replaceChildren(...nodes) { this.childNodes = nodes; }
    setAttribute(name, value) { this.attrs[name] = String(value); }
    getAttribute(name) { return this.attrs[name] ?? null; }
    addEventListener(type, run) { this.heard[type] = run; }
    querySelectorAll() { return []; }
}
const textNode = text => Object.assign(new Element('#text'), { text });
const flatten = node => [node, ...node.childNodes.flatMap(flatten)];
const root = new Element('div'), page = new Element('html'), requests = [], timers = new Set();
let held = [];
global.document = Object.assign(page, { head: new Element('head'), documentElement: page, visibilityState: 'visible',
    getElementById: id => id === 'root' ? root : null, createElement: tag => new Element(tag), createTextNode: textNode,
    createDocumentFragment: () => new Element('#fragment') });
global.window = Object.assign(new Element('window'), { OuroborosWidget: { fetch: async (path, options) => {
    requests.push(options.method + ' ' + path.split('/').pop());
    let reply = replies.shift();
    if (Array.isArray(reply)) { await new Promise(resolve => held.push(resolve)); [reply] = reply; }
    return typeof reply === 'number' ? { ok: false, status: reply } : { ok: true, json: async () => reply };
} } });
global.setTimeout = (run, delay) => { const timer = { run, delay }; timers.add(timer); return timer; };
global.clearTimeout = timer => timers.delete(timer);
const waiting = () => [...timers].filter(timer => timer.run.name !== 'render')  // the redraw clock aside
    .sort((a, b) => a.delay - b.delay);
const act = {
    start: () => eval(fs.readFileSync(process.argv[1], 'utf8')),
    wait: () => { const [timer] = waiting(); timers.delete(timer); timer.run(); },
    hide: () => { document.visibilityState = 'hidden'; document.heard.visibilitychange(); },
    refresh: () => flatten(root).find(node => node.tag === 'button').heard.click(),
    leave: () => window.heard.pagehide(),
};
const settle = async () => { for (let turn = 0; turn < 5; turn++) await new Promise(setImmediate); };
(async () => {
    const states = [];
    for (const action of ['start', ...actions]) {
        const late = held;
        held = [];
        act[action]();
        await settle();
        late.forEach(resolve => resolve());
        await settle();
        states.push({ requests: requests.splice(0), waiting: waiting().map(timer => timer.delay),
            nodes: flatten(root).map(node => [node.className ?? '', node.textContent, node.getAttribute('data-level')]) });
    }
    console.log(JSON.stringify(states));
})();
"""


def widget(replies, *actions):
    """The widget as the host starts it, on a small stand-in page: its state then and after each action. `replies` are
    the routes' answers in turn: a body, an HTTP status, or [body] for one that arrives only after the next action."""
    states = json.loads(subprocess.check_output(
        ["node", "-e", WIDGET_PAGE, str(ROOT / "skills/provider_keys/widget.js")],
        input=json.dumps([replies, actions]), text=True, timeout=10))
    return [SimpleNamespace(text=state["nodes"][0][1], **state) for state in states]


@pytest.fixture
def late_refusal(account, monkeypatch):
    """What the routes answer around a refusal that comes after its refresh: that refresh, the snapshot once the
    refusal is in, and the next refresh, which ends every read."""
    release = threading.Event()

    def late(query):
        assert release.wait(timeout=3)
        return FORBIDDEN

    account.refresh()
    account.answers["workspaces"] = late
    account.board.dirty = True
    try:
        with monkeypatch.context() as hurried:
            hurried.setattr(plugin, "DEADLINE", 0.2)
            ended = account.board.refresh()
        release.set()
        account.finish_late_reads()
        withdrawn = account.board.snapshot()
        account.board.dirty = True
        yield SimpleNamespace(ended=ended, withdrawn=withdrawn, next=account.board.refresh())
    finally:
        release.set()


LOOKS = [4000, 8000, 16000]


def test_an_open_widget_drops_what_a_late_refusal_withdrew_without_another_provider_read(late_refusal):
    started, looked = widget([late_refusal.ended, late_refusal.withdrawn], "wait")
    assert (started.requests, started.waiting) == (["POST refresh?mode=auto"], LOOKS[:1])
    assert "main credential" in started.text
    assert looked.requests == ["GET snapshot"]  # The backend's memory, not another refresh.
    assert "main credential" not in looked.text
    assert "OpenRouter now refuses part of this account · earlier readings removed: API keys, BYOK keys" in looked.text
    assert "earlier reading removed" in looked.text


def test_the_looks_for_a_late_answer_are_few_and_end(late_refusal):
    snapshot = late_refusal.ended["snapshot"]
    # A look that fails changes nothing shown and counts as one of the three.
    states = widget([late_refusal.ended, snapshot, 500, snapshot], "wait", "wait", "wait")
    assert [state.requests for state in states[1:]] == [["GET snapshot"]] * 3
    assert [state.waiting for state in states] == [LOOKS[:1], LOOKS[1:2], LOOKS[2:], []]
    assert all("main credential" in state.text and "could not read its backend" not in state.text for state in states)


def test_a_joined_refresh_is_followed_by_the_same_looks(late_refusal):
    ended = late_refusal.ended
    joined = {**ended, "outcome": {**ended["outcome"], "reason": "already_refreshing"}}
    _, polled, looked = widget([joined, ended["snapshot"], late_refusal.withdrawn], "wait", "wait")
    assert (polled.requests, polled.waiting) == (["GET snapshot"], LOOKS[:1])
    assert "main credential" in polled.text and "main credential" not in looked.text


@pytest.mark.parametrize("end, requests", [("hide", []), ("leave", []), ("refresh", ["POST refresh"])])
def test_a_hidden_closed_or_refreshed_widget_stops_looking(late_refusal, end, requests):
    # The look is waiting for its turn, or its answer is on the way and comes too late to be shown.
    for before, on_the_way in ([], []), (["wait"], [[late_refusal.withdrawn]]):
        last = widget([late_refusal.ended, *on_the_way, late_refusal.next], *before, end)[-1]
        assert (last.requests, last.waiting) == (requests, [])
        assert ("own credential" if end == "refresh" else "main credential") in last.text


def test_a_look_that_finds_access_closed_clears_the_card(late_refusal):
    _, looked = widget([late_refusal.ended, 403], "wait")
    assert "main credential" not in looked.text and "Provider keys access is unavailable" in looked.text
    assert looked.waiting == []


def test_a_finished_refresh_is_not_followed_by_a_look(account):
    account.board.dirty = True
    [started] = widget([account.board.refresh()])
    assert "main credential" in started.text and started.waiting == []


@pytest.mark.parametrize("grants, code, level", [
    ({}, "low_credit", "bad"), ({"grant_credits": 5, "grant_usage": 1}, "ok", None)])
def test_spent_bought_credit_is_no_alarm_while_grant_credit_may_be_left(
        monkeypatch, host_openrouter, grants, code, level):
    account = Account(monkeypatch, **{MANAGEMENT_SETTING: MANAGEMENT_KEY, "OPENROUTER_API_KEY": FLAT})
    account.answers["credits"] = 200, {"data": {"total_credits": 10, "total_usage": 10, **grants}}, {}
    try:
        response = account.board.refresh()
    finally:
        account.board.close()
    assert response["snapshot"]["rows"][0]["status"]["code"] == code
    [started] = widget([response])
    # The bought balance reads zero either way, on the account and on the key's own card; only the alarm goes.
    assert ["n num", "$0.00", level] in started.nodes and ["v num", "none left", level] in started.nodes
    assert started.text.count("active grant credit not counted") == (3 if grants else 0)  # both, and in Details


def test_the_widget_tells_hidden_from_unnamed_and_unknown_from_active(account):
    hidden = "AbCdEfGhIjKlMnOpQrStUvWx"
    keys = [{"name": name, "usage_monthly": 1, "hash": str(n) * 64} for n, name in enumerate((hidden, None))]
    byok = [{"id": str(n), "name": name, "provider": "anthropic", "workspace_id": MAIN, **state} for n, (name, state) in
            enumerate(((hidden, {"disabled": False}), (None, {"disabled": True}), ("Bonus · $100 · 1", {})))]
    account.answers["keys"] = lambda query: (200, {"data": keys if query["offset"] == ["0"] else []}, {})
    account.answers["byok"] = 200, {"data": byok, "total_count": 3}, {}
    account.board.dirty = True
    [started] = widget([account.board.refresh()])
    shown = [text for cls, text, _ in started.nodes if cls.split()[0:1] in (["pk-name"], ["nm"])]
    assert [text for text in shown if text.startswith(("Name hidden", "Unnamed key", "Bonus"))] == [
        "Bonus · $100 · 1 · state not reported", "Name hidden", "Unnamed key · disabled", "Name hidden", "Unnamed key"]
    assert hidden not in started.text
    assert "3 BYOK keys · 1 without an amount · 1 disabled · 1 with no state reported" in started.text
    assert "No bonus estimate: OpenRouter did not report whether every BYOK key is active" in started.text
