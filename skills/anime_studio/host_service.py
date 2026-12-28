"""The companion's one client for the loopback Host Service.

`scripts/anime_worker.py` relays live progress through it and `host_bridge.py`
sends the attention notice. A request goes straight to a loopback address: proxy
settings are ignored and a redirect is a refusal. The token is read from the
environment for each request, revealed only in its header, never logged or stored.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

_DEFAULT_URL = "http://127.0.0.1:8767"
_LOOPBACK_ORIGIN = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?")


class SkillToken:
    """The host's `ouroboros.skill_token.SkillToken` contract; a companion cannot import that class.

    Only `use_in_request()` reveals the value. Text forms are redacted, pickling and copying are refused.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        token = str(value or "").strip()
        if not token:
            raise ValueError("empty HOST_SERVICE_TOKEN")
        if not (token.isascii() and token.isprintable()):
            # http.client quotes a header value it rejects, and both callers log the errors they get.
            raise ValueError("HOST_SERVICE_TOKEN cannot be sent as a header")
        self._value = token

    def use_in_request(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<SkillToken redacted>"

    __str__ = __repr__

    def __reduce_ex__(self, _protocol: int) -> object:
        raise TypeError("SkillToken cannot be pickled or copied")


def loopback_origin(url: str) -> str:
    """Return `url` as a plain-HTTP loopback origin, or raise ValueError."""
    match = _LOOPBACK_ORIGIN.fullmatch(url.rstrip("/"))
    if match is None:
        raise ValueError("HOST_SERVICE_URL is not a loopback HTTP origin")
    host, port = match.groups(default="")
    # The Host Service listens on 127.0.0.1; dialling it by address leaves nothing for a resolver to decide.
    return f"http://{'127.0.0.1' if host == 'localhost' else host}{port}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None  # urllib then raises HTTPError for the 3xx, like for any other refusal


# Without an explicit ProxyHandler, urllib takes proxies from the environment and the macOS system settings.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class HostService:
    """The address and token this process was started with. ValueError when either cannot be used."""

    def __init__(self) -> None:
        self._origin = loopback_origin(os.environ.get("HOST_SERVICE_URL") or _DEFAULT_URL)
        self._token = SkillToken(os.environ.get("HOST_SERVICE_TOKEN", ""))

    def post(self, path: str, payload: dict, *, timeout: float) -> int:
        """POST JSON and return the 2xx status; any other answer raises HTTPError."""
        request = urllib.request.Request(
            self._origin + path,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-Skill-Token": self._token.use_in_request()},
        )
        with _OPENER.open(request, timeout=timeout) as response:  # noqa: S310 - checked loopback origin
            return int(response.status)
