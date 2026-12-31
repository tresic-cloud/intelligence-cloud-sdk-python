"""Whether a newer connector is out, and whether this one is still allowed to read.

One small JSON file, published by the provider, is read in the background at start and every 12 hours::

    {"latest": "0.6.0", "minimum": "0.5.0", "download": "https://.../tresic.mcpb",
     "releases": [{"version": "0.6.0", "changes": ["Ask who holds an alert."]}]}

The request carries the connector's version and nothing about the person. It never delays a tool. Nothing is
downloaded or installed: the person opens the link. A file that cannot be read changes nothing. The file can only
add words and a link on its own host; it cannot change what the connector does, except to stop a version older
than ``minimum`` from reading, for when the service has changed in a way this version would get wrong.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from .._version import __version__

EVERY = 12 * 3600
FIRST_WAIT = 3.0  # seconds the first request gives the first read, so that its answer can carry the notice
MAX_BYTES = 64 * 1024
MAX_CHANGES = 6
_VERSION = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")


def number(value: Any) -> Optional[Tuple[int, ...]]:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        return None
    return tuple(int(x) for x in value.split("."))


@dataclass(frozen=True)
class Update:
    latest: str
    required: bool
    download: str
    changes: List[str] = field(default_factory=list)


def read(data: Any, url: str, current: str = __version__) -> Optional[Update]:
    """The update a release file announces for ``current``, or None. Anything malformed is None."""
    if not isinstance(data, dict):
        return None
    have, latest = number(current), number(data.get("latest"))
    link = data.get("download")
    if have is None or latest is None or latest <= have or not isinstance(link, str):
        return None
    here, there = urlsplit(url), urlsplit(link)
    if there.scheme != "https" or there.hostname != here.hostname or there.username:
        return None
    changes: List[str] = []
    rows = data.get("releases")
    for r in rows if isinstance(rows, list) else []:
        v = number(r.get("version")) if isinstance(r, dict) else None
        if v is not None and have < v <= latest and isinstance(r.get("changes"), list):
            changes += [" ".join(c.split())[:160] for c in r["changes"] if isinstance(c, str) and c.strip()]
    minimum = number(data.get("minimum"))
    return Update(data["latest"], minimum is not None and have < minimum, link, changes[:MAX_CHANGES])


class Updates:
    def __init__(self, url: Optional[str], transport: Optional[httpx.BaseTransport] = None,
                 clock: Callable[[], float] = time.time):
        self.url = url
        self._transport = transport
        self._clock = clock
        self._at: Optional[float] = None
        self._found: Optional[Update] = None
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._waited = False

    def check(self) -> None:
        """Start a background read when one is due."""
        if not self.url:
            return
        with self._lock:
            now = self._clock()
            if self._at is not None and 0 <= now - self._at < EVERY:
                return
            self._at = now
            self._thread = threading.Thread(target=self.fetch, name="updates", daemon=True)
            self._thread.start()

    def wait(self, seconds: float) -> None:
        if self._thread is not None:
            self._thread.join(seconds)

    def first(self) -> None:
        """Give the first read a moment to finish: once, so that a slow or missing network costs one short wait."""
        if not self._waited:
            self._waited = True
            self.wait(FIRST_WAIT)

    def fetch(self) -> None:
        try:
            with httpx.Client(transport=self._transport, timeout=5, follow_redirects=False) as http:
                r = http.get(self.url or "", headers={"User-Agent": f"ic-connector/{__version__}",
                                                      "Accept": "application/json"})
            if r.status_code == 200 and len(r.content) <= MAX_BYTES:
                self._found = read(r.json(), self.url or "")
        except Exception:  # noqa: BLE001 - no update check is ever a reason to fail
            pass

    @property
    def found(self) -> Optional[Update]:
        return self._found
