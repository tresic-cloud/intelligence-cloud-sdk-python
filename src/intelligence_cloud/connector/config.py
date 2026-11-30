"""The connector's local folder: one setting (strict mode), the daily counter and lock files. Nothing else.

No call content, no token and no email address is ever written here. The folder is
``~/Library/Application Support/ic-connector`` (macOS), ``%APPDATA%\\ic-connector`` (Windows) or
``$XDG_CONFIG_HOME/ic-connector`` (others); ``IC_CONNECTOR_HOME`` overrides it.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from ..auth import _lock_fd, _unlock_fd

SETTINGS_FILE = "settings.json"
SETTINGS_KEYS = {"strict"}  # the only setting; anything else in the file is ignored


def home(env: Optional[Dict[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    if env.get("IC_CONNECTOR_HOME"):
        path = Path(env["IC_CONNECTOR_HOME"])
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / "ic-connector"
    elif os.name == "nt":
        path = Path(env.get("APPDATA") or Path.home()) / "ic-connector"
    else:
        path = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "ic-connector"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def write_json(path: Path, data: Dict[str, Any]) -> None:
    """Atomic, private (0600)."""
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp)
        raise


def read_json(path: Path) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


_thread_locks: Dict[str, threading.RLock] = {}
_guard = threading.Lock()


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """An exclusive lock across threads and processes on this machine (``<path>``, created if missing)."""
    with _guard:
        tl = _thread_locks.setdefault(str(path), threading.RLock())
    with tl:
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock_fd(fd)
            try:
                yield
            finally:
                _unlock_fd(fd)
        finally:
            os.close(fd)


class Settings:
    """``strict`` (default True). Stored as ``{"strict": true}`` and nothing else."""

    def __init__(self, folder: Path):
        self.path = folder / SETTINGS_FILE

    @property
    def strict(self) -> bool:
        value = read_json(self.path).get("strict", True)
        return value is not False  # anything but an explicit false keeps strict mode on

    def set_strict(self, strict: bool) -> None:
        write_json(self.path, {"strict": bool(strict)})
