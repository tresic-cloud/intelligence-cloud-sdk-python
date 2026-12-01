"""A session-wide guard: the suite must never change the real connector folder of this account.

It only reads: the listing and the modification times of ``~/Library/Application Support/ic-connector`` and
``~/.config/ic-connector`` (derived from the account database, as the connector does), before and after the
whole run. It never creates, removes or opens anything there. A real folder can be in use by a connector the
owner is running; if it changes during the run, the suite fails so the change is noticed (a change made by
that connector itself shows up here too: the message says so)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest


def _account_home() -> Optional[Path]:
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        return None


def real_folders() -> List[Path]:
    home = _account_home()
    if home is None:
        return []
    return [home / "Library" / "Application Support" / "ic-connector", home / ".config" / "ic-connector"]


def snapshot(folders: Optional[List[Path]] = None) -> Dict[str, Tuple[str, Optional[Tuple[Tuple[str, int, int], ...]]]]:
    """Names, mtimes and sizes in each folder (read only: os.scandir and stat)."""
    out: Dict[str, Tuple[str, Optional[Tuple[Tuple[str, int, int], ...]]]] = {}
    for folder in (real_folders() if folders is None else folders):
        try:
            entries = tuple(sorted((e.name, e.stat(follow_symlinks=False).st_mtime_ns,
                                    e.stat(follow_symlinks=False).st_size) for e in os.scandir(folder)))
            out[str(folder)] = ("present", entries)
        except FileNotFoundError:
            out[str(folder)] = ("absent", None)
        except OSError:
            out[str(folder)] = ("unreadable", None)
    return out


@pytest.fixture(scope="session", autouse=True)
def _real_connector_folder_unchanged():
    before = snapshot()
    yield
    after = snapshot()
    assert after == before, ("The real connector folder changed during the test run. Tests must use a temp "
                             "folder; if the owner's own connector was running, its activity also shows here. "
                             f"Before: {before!r} After: {after!r}")
