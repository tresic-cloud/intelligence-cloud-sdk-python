"""A local, read-only connector that gives an AI assistant the signed-in person's own calls, alerts and tasks
over the Model Context Protocol (stdio). Install it with the ``connector`` extra::

    pip install "intelligence-cloud[connector]"
    ic-connector login        # in a terminal window
    ic-connector serve        # what an assistant starts

Nothing here is imported by ``import intelligence_cloud``; this module imports only the standard library
until a command runs, so the base install works without the extra. See ``docs/connector.md``.
"""
from __future__ import annotations

import importlib.util
import sys
from typing import List, Optional

EXTRA_MISSING = ("The connector needs the optional extra. Install it with:\n"
                 "    pip install \"intelligence-cloud[connector]\"")
REQUIRED = ("mcp", "keyring")


def missing_extra() -> List[str]:
    return [name for name in REQUIRED if importlib.util.find_spec(name) is None]


def main(argv: Optional[List[str]] = None) -> int:
    """The ``ic-connector`` console script."""
    if missing_extra():
        print(EXTRA_MISSING, file=sys.stderr)
        return 2
    from .cli import run
    return run(argv)


__all__ = ["main", "missing_extra", "EXTRA_MISSING"]
