"""Provider keys: refresh must send each granted key only to its own issuer's endpoints.

The settings are purely fictional and the adapter's HTTP boundary is intercepted, so the
regression runs offline; what it verifies is where each synthetic sentinel would be sent.
The extra certificate bundle cases at the end use real TLS against a loopback stand-in
behind fictitious authorities made with OpenSSL at test time; nothing leaves 127.0.0.1.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skills.provider_keys import keys_adapters, keys_snapshot, plugin  # noqa: E402

OPENAI_KEY = "sk-openai-sentinel"
COMPAT_KEY = "sk-compat-sentinel"
CUSTOM_KEY = "sk-custom-sentinel"
ROUTER_ROW_KEY = "sk-router-sentinel"
OPENAI_ROW_KEY = "sk-openai-row-sentinel"
OPENAI_BASE = "https://api.openai.com/v1"
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
PROXY_BASE = "https://proxy.example.invalid/v1"
CUSTOM_BASE = "https://custom.example.invalid/v1"
CONNECTIONS = "OUROBOROS_CONNECTIONS"
# Expected canonical metadata destinations, held independently of the adapter's URL table.
OPENAI_URLS = {"https://api.openai.com/v1/models",
              "https://api.openai.com/v1/organization/costs"}
OPENROUTER_URLS = {"https://openrouter.ai/api/v1/key", "https://openrouter.ai/api/v1/credits"}

# Minimal bodies the adapters' decoders accept, keyed by query-scrubbed destination.
BODIES = {
    "https://api.openai.com/v1/models": {"data": [{"id": "synthetic-model"}]},
    "https://api.openai.com/v1/organization/costs": {"data": [{"start_time": 1.0, "end_time": 2.0, "results": []}]},
    "https://openrouter.ai/api/v1/key": {"data": {"usage_daily": 1.0}},
    "https://openrouter.ai/api/v1/credits": {"data": {"total_credits": 2.0, "total_usage": 0.5}},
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
def sent(monkeypatch):
    """Intercept the adapter's HTTP boundary; record each destination and its bearer."""
    sent = []

    def refuse(*_args, **_kwargs):
        raise RuntimeError("real sockets are disabled in the provider keys tests")

    def fake_http(url, headers, timeout, context=None):
        # No bundle is set here: urllib keeps its own default HTTPS handler.
        assert context is None
        # The OpenAI costs read appends a varying time-window query, so compare scrubbed URLs.
        destination = url.split("?", 1)[0]
        sent.append((destination, headers["Authorization"]))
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
        body = BODIES.get("https://openrouter.ai" + self.path)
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
def provider(monkeypatch, authorities):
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


def test_an_unresolved_home_is_unreadable_without_probing_a_relative_path(sent, monkeypatch):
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
    assert response["snapshot"]["settings"] == {"state": "ok", "not_granted": [], "disabled": []}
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
    assert response["snapshot"]["settings"] == {"state": "not_granted", "not_granted": [BUNDLE], "disabled": []}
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


def test_a_withdrawn_job_stays_retired_when_the_same_key_is_restored(sent, monkeypatch):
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
