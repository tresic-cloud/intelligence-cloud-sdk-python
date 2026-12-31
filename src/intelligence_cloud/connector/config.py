"""The connector's local folder: the daily counter, the lock files, and that the notice about
keeping a key was accepted (its version and the day). Nothing else.

No call content, no key and no email address is ever written here. The folder is fixed per user and does
not follow any environment variable: it is derived from the user account itself (POSIX: the home directory
in the password database, ``pwd.getpwuid(os.getuid()).pw_dir``; Windows: the Local AppData known folder from
the shell's known-folder API). macOS: ``<home>/Library/Application Support/ic-connector``; Windows:
``<Local AppData>\\ic-connector``; others: ``<home>/.config/ic-connector``. Every connector process of a
user therefore shares one lock around the keychain session, whatever environment it was started with.
(Tests pass a folder to the constructors.) Strict mode is not a file setting: it is stored in the keychain
with the session (see session.py).
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

from .errors import ConnectorError

LOCK_TIMEOUT = 30.0  # seconds to wait for another connector process before answering "busy"


def passwd_home() -> Path:
    """The account's home directory from the password database (POSIX). Environment variables do not change it."""
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def windows_local_appdata() -> Path:
    """The Local AppData known folder from the shell API (not %APPDATA% / %LOCALAPPDATA%)."""
    import ctypes
    import uuid
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                    ("Data4", wintypes.BYTE * 8)]
    u = uuid.UUID("{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}")  # FOLDERID_LocalAppData
    guid = GUID(u.fields[0], u.fields[1], u.fields[2], (wintypes.BYTE * 8).from_buffer_copy(u.bytes[8:]))
    out = ctypes.c_wchar_p()
    shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
    if shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) != 0:
        raise OSError("the Local AppData folder could not be read")
    try:
        return Path(out.value or "")
    finally:
        ctypes.windll.ole32.CoTaskMemFree(out)  # type: ignore[attr-defined]


def home(platform: Optional[str] = None, account_home: Optional[Callable[[], Path]] = None,
         appdata: Optional[Callable[[], Path]] = None) -> Path:
    platform = sys.platform if platform is None else platform
    if platform in ("win32", "cygwin"):
        path = (appdata or windows_local_appdata)() / "ic-connector"
    else:
        base = (account_home or passwd_home)()
        path = base / "Library" / "Application Support" / "ic-connector" if platform == "darwin" \
            else base / ".config" / "ic-connector"
    if not path.is_absolute():
        raise OSError("the connector's folder could not be determined")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


class FolderUnavailable(ConnectorError):
    def __init__(self) -> None:
        super().__init__("folder_unavailable", "The connector's folder could not be used. Check that your user can "
                                               "write to it (see `ic-connector status`), then try again.", 503)


def ensure_folder(folder: Path) -> None:
    """Recreate the folder if it vanished while the connector runs (private, 0700). Raises FolderUnavailable."""
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        raise FolderUnavailable() from None


def write_json(path: Path, data: Dict[str, Any]) -> None:
    """Atomic, private (0600). The folder is recreated if it vanished."""
    ensure_folder(path.parent)
    try:
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    except OSError:
        raise FolderUnavailable() from None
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


class Busy(ConnectorError):
    def __init__(self) -> None:
        super().__init__("busy", "Another connector process is busy with the session. Try again in a moment.", 503)


_thread_locks: Dict[str, threading.RLock] = {}
_held = threading.local()
_guard = threading.Lock()


def _try_lock(fd: int) -> bool:
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        import msvcrt
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def file_lock(path: Path, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    """An exclusive lock across threads and processes on this machine (``<path>``, created if missing). Waits
    at most ``timeout`` seconds, then raises :class:`Busy`; it never proceeds without the lock. Re-entrant in
    one thread."""
    key = str(path)
    depth = getattr(_held, "depth", None)
    if depth is None:
        depth = _held.depth = {}
    if depth.get(key):
        depth[key] += 1
        try:
            yield
        finally:
            depth[key] -= 1
        return
    with _guard:
        tl = _thread_locks.setdefault(key, threading.RLock())
    deadline = time.monotonic() + timeout
    if not tl.acquire(timeout=max(0.0, timeout)):
        raise Busy()
    try:
        ensure_folder(Path(key).parent)  # a folder removed while a server runs is recreated, lock file and all
        try:
            fd = os.open(key, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            raise FolderUnavailable() from None
        try:
            while not _try_lock(fd):
                if time.monotonic() >= deadline:
                    raise Busy()
                time.sleep(0.01)
            depth[key] = 1
            try:
                yield
            finally:
                depth[key] = 0
                _unlock(fd)
        finally:
            os.close(fd)
    finally:
        tl.release()
