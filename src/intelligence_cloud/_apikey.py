"""Intelligence Cloud API keys: the shape and checksum check made before any request, the operations
no key may use, and the rule that hides keys in every string the SDK produces.

A key is ``icl_<env>_<12 lookup id>_<43 secret>_<6 checksum>``: env is ``live``, ``stg`` or ``dev`` and
every part is base62 (``0-9A-Za-z``). The checksum is the CRC-32 (IEEE) of the text before the last
underscore, in base62 (ASCII order), left-padded with ``0`` to six characters. The same rule and the same
test vectors (``tests/unit/fixtures/api_key_vectors.json``) are used in every SDK."""
from __future__ import annotations

import re
import zlib
from typing import Any, Mapping, Optional

ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
ENVIRONMENTS = ("live", "stg", "dev")
_SHAPE = re.compile(r"icl_(live|stg|dev)_([0-9A-Za-z]{12})_([0-9A-Za-z]{43})_([0-9A-Za-z]{6})")
_ANY_KEY = re.compile(r"icl_[A-Za-z0-9]+_[A-Za-z0-9_]*")
_WELL_FORMED = re.compile(r"icl_(live|stg|dev)_([0-9A-Za-z]{12})_[0-9A-Za-z_]*")

PASSWORD_DEPRECATION = ("Signing in with an email and password is deprecated and will be retired on 31 March 2027. "
                        "Use an API key: see https://docs.intelligence.cloud/sdk/moving-from-0-3")
MFA_OFF_DEPRECATION = "mfa_off is deprecated and will be removed with password sign-in."
MFA_OFF_WITH_KEY = "Switching sign-in codes off is not available with an API key."
INVALID_KEY = "api_key: this is not an Intelligence Cloud API key. Check that it was copied whole."

# Operations of the published API that no key will ever use: the platform answers 403 API_KEY_NOT_ALLOWED.
# The client refuses them before sending anything. Other refusals (a route the platform has not opened to
# keys yet) come from the platform's answer, so the client never blocks a route once it is opened.
# /me/webhooks manages the signed-in person's own webhooks: a key is not a person.
REFUSED_OPERATIONS = frozenset({"login", "logout", "refresh", "getCompaniesMfaSummary",
                                "listMyWebhooks", "createMyWebhook"})
# Body fields no key may set, per operation.
REFUSED_FIELDS: Mapping[str, frozenset] = {"updateCompany": frozenset({"mfa_enforced"})}


def _base62(n: int, width: int) -> str:
    out = ""
    while n:
        n, r = divmod(n, 62)
        out = ALPHABET[r] + out
    return out.rjust(width, "0")


def checksum(body: str) -> str:
    """The six-character checksum of the text before a key's last underscore."""
    return _base62(zlib.crc32(body.encode("ascii")) & 0xFFFFFFFF, 6)


def is_api_key(value: Any) -> bool:
    """True when ``value`` has the shape of an API key and its checksum matches. Nothing is trimmed."""
    if not isinstance(value, str):
        return False
    m = _SHAPE.fullmatch(value)
    if m is None:
        return False
    return checksum(value[: value.rindex("_")]) == m.group(4)


def _mask(m: "re.Match[str]") -> str:
    w = _WELL_FORMED.match(m.group(0))
    return f"icl_{w.group(1)}_{w.group(2)}_[REDACTED]" if w else "icl_[REDACTED]"


def redact_keys(text: Optional[str]) -> Optional[str]:
    """``text`` with every key shown as ``icl_<env>_<lookup id>_[REDACTED]`` (``icl_[REDACTED]`` when
    what follows ``icl_`` is not a well-formed key)."""
    if not isinstance(text, str) or "icl_" not in text:
        return text
    return _ANY_KEY.sub(_mask, text)


def refused_with_key(op_id: str, body: Any) -> bool:
    """True when a key may not make this request."""
    if op_id in REFUSED_OPERATIONS:
        return True
    fields = REFUSED_FIELDS.get(op_id)
    return bool(fields) and isinstance(body, Mapping) and any(f in body for f in fields)
