"""Printed forms that hide secrets: request bodies and headers carried through the client, and webhook
addresses. A traceback captured with its frames' locals then shows none of them.

The rule, the same in every SDK: a value whose field name contains key, secret, token, password, passwd,
pwd, credential or auth is shown as "***", at any depth; a field named ``url`` or ending in ``_url`` keeps
its scheme and host and shows its path as "/***" (a webhook address carries its secret in the path)."""
from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import urlsplit

SECRET_WORDS = ("key", "secret", "token", "password", "passwd", "pwd", "credential", "auth")


def is_secret(name: Any) -> bool:
    low = str(name).lower()
    return any(w in low for w in SECRET_WORDS)


def is_url_field(name: Any) -> bool:
    low = str(name).lower()
    return low == "url" or low.endswith("_url")


def mask_url(value: Any) -> Any:
    """``https://hooks.example.com/***``: scheme and host kept, path, query and fragment hidden."""
    if not isinstance(value, str):
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return "***"
    if not parts.scheme or not parts.netloc:
        return "***"
    rest = parts.path not in ("", "/") or parts.query or parts.fragment
    return f"{parts.scheme}://{parts.hostname or ''}{':' + str(parts.port) if parts.port else ''}" + ("/***" if rest else "")


def redact(value: Any) -> Any:
    """A copy safe to show: secret-named values as "***", URL fields with their path hidden."""
    if isinstance(value, Mapping):
        out = {}
        for k, v in value.items():
            if is_secret(k):
                out[k] = "***"
            elif is_url_field(k):
                out[k] = mask_url(v) if isinstance(v, str) else redact(v)
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


class RedactedDict(dict):
    """A dict sent as given, printed with its secrets hidden (see :func:`redact`)."""

    def __repr__(self) -> str:
        return repr(redact(dict(self)))

    __str__ = __repr__


def redacted_copy(value: Any) -> Any:
    """The same data with every mapping, at any depth, a :class:`RedactedDict`: a reply that carries a
    signing secret or a webhook address reads as usual but prints with them hidden."""
    if isinstance(value, Mapping):
        return RedactedDict({k: redacted_copy(v) for k, v in value.items()})
    if isinstance(value, list):
        return [redacted_copy(v) for v in value]
    return value


class SecretURL(str):
    """A webhook address: used as the plain string, printed with its path hidden."""

    def __repr__(self) -> str:
        return repr(mask_url(str.__str__(self)))
