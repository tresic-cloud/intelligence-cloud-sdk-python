"""A local, read-only connector that gives an AI assistant a person's own calls, alerts and tasks
over the Model Context Protocol (stdio). Install it with the ``connector`` extra::

    pip install "intelligence-cloud[connector]"
    ic-connector connect      # paste your own API key (or let the assistant open the window)
    ic-connector serve        # what an assistant starts

Nothing here is imported by ``import intelligence_cloud``; this module imports only the standard library
until a command runs, so the base install works without the extra. See ``docs/connector.md``.
"""
from __future__ import annotations

import importlib
import importlib.util
import sys
from typing import List, Optional

EXTRA_MISSING = ("The connector needs the optional extra. Install it with:\n"
                 "    pip install \"intelligence-cloud[connector]\"")


REQUIRED_MODULES = ("mcp", "mcp_types", "mcp.server.lowlevel", "mcp.server.stdio", "keyring")


def missing_extra() -> List[str]:
    """The extra's modules that cannot be imported. A missing package and a broken or partial install count
    the same: both give the plain "install the extra" message, never a traceback."""
    missing = []
    for name in REQUIRED_MODULES:
        try:
            if importlib.util.find_spec(name.split(".")[0]) is None:
                missing.append(name)
                continue
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 - ImportError, a broken dependency, a syntax error in a partial install
            missing.append(name)
    return missing


def main(argv: Optional[List[str]] = None) -> int:
    """The ``ic-connector`` console script."""
    if missing_extra():
        print(EXTRA_MISSING, file=sys.stderr)
        return 2
    from .cli import run
    return run(argv)


__all__ = ["main", "missing_extra", "EXTRA_MISSING", "REQUIRED_MODULES"]
