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


# The First Alert location address on the First Alert configuration (its webhook_url field and its
# test-webhook route): deprecated by IDB-3067. The platform sets its Sunset from the customer notice, so
# no date is named: removed no sooner than 90 days after the notice, in a new major version.


def deprecated_first_alert(method: str, replacement: str) -> None:
    """Warn that ``method`` (a First Alert configuration webhook method) is deprecated in favour of
    ``replacement``, a webhook carrying ``first_alert_triggered``. Called first thing in the deprecated
    method, so the warning points at the line that called it."""
    if _quiet.get():
        return
    warnings.warn(
        f"{method} is deprecated: the First Alert webhook address (webhook_url and test-webhook on the "
        "First Alert configuration) moves onto the webhook routes; its old fields and route will be "
        f"removed no sooner than 90 days after the notice, in a new major SDK version. Use {replacement} "
        "with a webhook carrying first_alert_triggered instead (see https://docs.intelligence.cloud/sdk/events). "
        "The monitored numbers stay on the First Alert configuration.",
        DeprecationWarning, stacklevel=3)
