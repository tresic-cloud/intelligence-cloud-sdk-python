"""Read-only by construction, at the transport, and quiet logs.

:class:`ReadOnlyTransport` wraps the HTTP transport every request of the connector goes through. It refuses
any request to another host, and any method but GET except a POST to the sign-in, renewal and emailed-code
endpoints. The refusal is raised before the request leaves this machine.

:func:`quiet_logging` stops the HTTP and protocol libraries from logging request lines: a query string can hold
a search term or a number the person typed, which is call content.
"""
from __future__ import annotations

import logging
from typing import Iterable, Optional
from urllib.parse import urlsplit

import httpx

from . import policy
from .errors import ReadOnlyViolation

# Libraries whose own log lines can carry a URL with its query (httpx: "HTTP Request: GET https://...?search=").
QUIET_LOGGERS = ("httpx", "httpcore", "hpack", "mcp", "mcp_types", "anyio", "keyring")


class ReadOnlyTransport(httpx.BaseTransport):
    """An httpx transport that sends GET requests, and POST only to the sign-in endpoints, to the host of
    ``base_url`` only. Redirects are not followed by the clients that use it."""

    def __init__(self, base_url: str, inner: Optional[httpx.BaseTransport] = None,
                 auth_posts: Iterable[str] = policy.AUTH_POSTS):
        base = urlsplit(base_url)
        self._host = (base.hostname or "").lower()
        self._scheme = base.scheme
        self._allowed = {base.path.rstrip("/") + p for p in auth_posts}
        self._own_inner = inner is None
        self._inner = inner if inner is not None else httpx.HTTPTransport()
        self._base_url = base_url
        self._auth_posts = tuple(auth_posts)
        self._closable = False

    def allows(self, request: httpx.Request) -> bool:
        if (request.url.host or "").lower() != self._host or request.url.scheme != self._scheme:
            return False  # every request, reads included, goes to the API's own host only
        if request.method == "GET":
            return True
        return request.method == "POST" and request.url.path in self._allowed

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not self.allows(request):
            raise ReadOnlyViolation()
        return self._inner.handle_request(request)

    def fresh(self) -> "ReadOnlyTransport":
        """The same guard over a new connection pool (for token renewal: no reused keep-alive connection).
        An injected inner transport (tests) is shared."""
        t = ReadOnlyTransport(self._base_url, httpx.HTTPTransport() if self._own_inner else self._inner,
                              self._auth_posts)
        t._closable = self._own_inner
        return t

    def close(self) -> None:
        """The shared transport stays open for the life of the process; a fresh one closes its pool."""
        if self._closable:
            self._inner.close()


class _DropAll(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003 - logging's name
        return False


def quiet_logging() -> None:
    """Silence the libraries that could log a request line. Safe to call more than once."""
    for name in QUIET_LOGGERS:
        lg = logging.getLogger(name)
        lg.setLevel(logging.CRITICAL + 1)
        lg.propagate = False
        if not any(isinstance(f, _DropAll) for f in lg.filters):
            lg.addFilter(_DropAll())
