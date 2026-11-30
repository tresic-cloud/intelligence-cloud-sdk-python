"""Workers for the multi-process tests: real OS processes renewing one session through a file-backed keyring
(a test double, never the OS keychain) and a ledger transport that records every refresh token sent."""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import httpx

BASE = "https://app.intelligence.cloud/api/v1"
SERVICE = "intelligence-cloud-connector|refresh-token"


class FileKeyring:
    """A keyring stored in one JSON file, written atomically. Callers hold the connector's lock."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        tmp = self.path.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.path)

    def get_password(self, service, account):
        return self._load().get(service + "|" + account)

    def set_password(self, service, account, value):
        data = self._load()
        data[service + "|" + account] = value
        self._save(data)

    def delete_password(self, service, account):
        data = self._load()
        data.pop(service + "|" + account)
        self._save(data)


class Ledger(httpx.BaseTransport):
    """Answers every refresh with a new pair and appends the token it received to a ledger file. With
    ``crash_after`` set, the process exits hard right after the service has used that many tokens."""

    def __init__(self, path: Path, crash_after: int = 0):
        self.path = Path(path)
        self.crash_after = crash_after
        self.used = 0

    def handle_request(self, request):
        if request.url.path.endswith("/auth/refresh"):
            token = json.loads(request.content)["refresh_token"]
            fd = os.open(str(self.path), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            os.write(fd, (token + "\n").encode())
            os.close(fd)
            time.sleep(0.005)  # widen the window between sending and storing
            self.used += 1
            if self.crash_after and self.used >= self.crash_after:
                os._exit(3)  # killed: nothing after this runs
            new = uuid.uuid4().hex
            return httpx.Response(200, json={"access_token": "a" + new, "refresh_token": new, "expires_in": 900})
        return httpx.Response(404)


def seed(folder: Path) -> None:
    (folder / "kr.json").write_text(json.dumps({SERVICE: json.dumps({"refresh": "seed", "strict": True})}))


def renew_worker(folder: str, home_env: str, rounds: int, crash_after: int = 0) -> int:
    """One process: its own environment (HOME and friends) and the account folder resolved by the connector.
    The account home is injected in code, as a test double for the password database, so the real one is
    never touched; the environment variables differ per process and must not matter."""
    os.environ["HOME"] = home_env
    os.environ["XDG_CONFIG_HOME"] = home_env + "/xdg"
    os.environ["APPDATA"] = home_env + "/appdata"
    from intelligence_cloud.connector import config
    from intelligence_cloud.connector.guard import ReadOnlyTransport
    from intelligence_cloud.connector.session import KeychainSession
    shared = Path(folder)
    config.passwd_home = lambda: shared / "account-home"
    lockdir = config.home(platform="linux")
    ks = KeychainSession(FileKeyring(shared / "kr.json"), lockdir / "session.lock",
                         ReadOnlyTransport(BASE, Ledger(shared / "ledger.txt", crash_after)), BASE)
    errors = 0
    for _ in range(rounds):
        ks.drop_access()
        try:
            ks.access_token()
        except Exception:  # noqa: BLE001 - counted
            errors += 1
    return errors


def hold_lock(path: str, seconds: float, ready: str) -> None:
    from intelligence_cloud.connector.config import file_lock
    with file_lock(Path(path)):
        Path(ready).write_text("held")
        time.sleep(seconds)
