"""One-shot requests to the companions' loopback Host Service."""

import httpx


def _options(url):
    # Keep HTTPX's SSL_CERT_FILE and SSL_CERT_DIR handling for HTTPS, independently of proxy discovery.
    verify = httpx.create_ssl_context() if url.lower().startswith("https://") else True
    return {"trust_env": False, "follow_redirects": False, "verify": verify}


def get(url, *, headers, timeout):
    return httpx.get(url, headers=headers, timeout=timeout, **_options(url))


def post(url, *, headers, json, timeout):
    return httpx.post(url, headers=headers, json=json, timeout=timeout, **_options(url))
