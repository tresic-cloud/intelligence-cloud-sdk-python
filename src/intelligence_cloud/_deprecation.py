"""Deprecation warnings for SDK methods, with a way for the SDK's own helpers to stay quiet.

A deprecated method warns at the caller's line (``DeprecationWarning``, shown by default in ``__main__``,
in test runners and with ``python -W default``). A helper that still needs a deprecated route on purpose
(for example ``accounts.offboard_customer``, which must work on platforms where the new routes are not on
yet) calls it inside :func:`quiet`, so the warning is only ever about the caller's own code."""
from __future__ import annotations

import contextlib
import contextvars
import warnings
from typing import Iterator

# The After Call automation routes: deprecated from 4 January 2027 (the docs announcement), removed in a
# major SDK version no sooner than their Sunset date (the platform's Sunset header: Mon, 05 Apr 2027).
AFTER_CALL_SUNSET = "5 April 2027"

_quiet: contextvars.ContextVar[bool] = contextvars.ContextVar("ic_quiet_deprecations", default=False)


@contextlib.contextmanager
def quiet() -> Iterator[None]:
    """Deprecated calls made inside this block, by the SDK's own helpers, do not warn."""
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


def deprecated_after_call(method: str, replacement: str) -> None:
    """Warn that ``method`` (an After Call automation method) is deprecated in favour of ``replacement``.
    Called first thing in the deprecated method, so the warning points at the line that called it."""
    if _quiet.get():
        return
    warnings.warn(
        f"{method} is deprecated: the After Call automation routes it uses will be removed, in a new major "
        f"SDK version, no sooner than {AFTER_CALL_SUNSET}. Use {replacement} instead "
        "(see https://docs.intelligence.cloud/sdk/events).",
        DeprecationWarning, stacklevel=3)
