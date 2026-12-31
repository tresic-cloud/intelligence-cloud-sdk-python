"""Shared fixtures for the connector: a fake API with fictional data, an in-memory keyring (never the real
one), a fake terminal and a device check that never touches this machine."""
from __future__ import annotations

import io
import json
from typing import Any, Dict, List, Optional

import httpx
import pytest

pytest.importorskip("mcp")
pytest.importorskip("keyring")

from intelligence_cloud.connector import checks  # noqa: E402
from intelligence_cloud.connector.cli import Deps, run  # noqa: E402
from intelligence_cloud.connector.core import Connector  # noqa: E402
from intelligence_cloud.connector.window import Cancelled  # noqa: E402
from intelligence_cloud.testing import FakeAPI  # noqa: E402
from intelligence_cloud.testing._fake import VERTICAL  # noqa: E402
from intelligence_cloud.connector import config as _config  # noqa: E402

REAL_PASSWD_HOME = _config.passwd_home  # the shipped function, kept before any test replaces it (never called
                                        # with a folder: it only returns the account's home path)

BASE = "https://app.intelligence.cloud/api/v1"
DEVICE_ON = checks.CheckResult(True, "on", "FileVault is on.")
HEALTH_VERTICAL = "00000000-0000-4000-8000-0000000000cc"  # a fictional healthcare industry id
TABLE = {VERTICAL: False, HEALTH_VERTICAL: True}  # the fake's "Service providers" is known, not healthcare


from intelligence_cloud.connector import policy as _policy  # noqa: E402

KEY = (_policy.KEYRING_SERVICE, _policy.KEYRING_ACCOUNT)


class MemoryKeyring:
    """The three keyring calls the connector makes, in memory."""

    def __init__(self) -> None:
        self.items: Dict[tuple, str] = {}
        self.writes = 0
        self.fail_set = False

    def get_password(self, service: str, account: str) -> Optional[str]:
        return self.items.get((service, account))

    def set_password(self, service: str, account: str, value: str) -> None:
        if self.fail_set:
            raise RuntimeError("keychain locked")
        self.writes += 1
        self.items[(service, account)] = value

    def delete_password(self, service: str, account: str) -> None:
        if (service, account) not in self.items:
            raise KeyError("no such item")
        del self.items[(service, account)]


def answer(key: str, text: str, secret: bool) -> str:
    """What a person who agrees to everything types."""
    if secret:
        return key
    return "accept" if "Type accept" in text else "yes"


class World:
    """A seeded fake customer and the parts a connector needs, all in memory or in a temp folder."""

    def __init__(self, tmp_path, *, teams: int = 1, calls: int = 4):
        self.api = FakeAPI()
        self.seeded = self.api.seed_customer(teams=teams)
        self.team = self.seeded.customer.teams[0]
        self.call_ids = self.api.seed_calls(calls, location_id=self.team.location_id, recording=True, topics=True)
        self.folder = tmp_path / "ic-connector"
        self.folder.mkdir()
        self.keyring = MemoryKeyring()
        self.transport: httpx.BaseTransport = httpx.MockTransport(self.api)
        self.device = DEVICE_ON
        self.out = io.StringIO()
        self.manager = "dana.cho@example.com"
        self.user = next(iter(self.seeded.base_users))
        self.asked: List[str] = []
        self.opened: List[str] = []
        self.cleared: List[str] = []
        self.key: Optional[str] = None

    def deps(self, key: Optional[str] = None, terminal: bool = True, **kw: Any) -> Deps:
        def ask(title: str, text: str, secret: bool) -> str:
            self.asked.append(text)
            if key is None:
                raise Cancelled()
            return answer(key, text, secret)
        return Deps(keyring=self.keyring, transport=self.transport, base_url=BASE, folder=self.folder,
                    device_check=lambda: self.device, industry_table=TABLE, out=self.out,
                    terminal=lambda: terminal, ask_terminal=ask, ask_window=ask, open_page=self.opened.append,
                    clear_clipboard=self.cleared.append, **kw)

    def login(self, email: Optional[str] = None, strict: bool = True) -> int:
        """Connect with a new key of this person, as ``ic-connector connect`` in a terminal does."""
        self.key = self.api.user_key(email or self.manager)
        return run(["connect"] + ([] if strict else ["--no-strict"]), self.deps(self.key))

    def connector(self, strict: Optional[bool] = None, **kw: Any) -> Connector:
        def no_window(*a: Any) -> str:
            raise AssertionError("a window was opened")
        opts = dict(folder=self.folder, keyring=self.keyring, transport=self.transport, base_url=BASE,
                    strict=strict, device_check=lambda: self.device, industry_table=TABLE, ask=no_window,
                    open_page=self.opened.append, clear_clipboard=self.cleared.append)
        opts.update(kw)
        return Connector(**opts)

    def output(self) -> str:
        return self.out.getvalue()

    def set_industry(self, vertical_id: Optional[str], name: Optional[str] = None, only_first: bool = False) -> None:
        """Give the locations another industry id (None: no industry) and optionally a name."""
        for lid in list(self.api._locations)[:1 if only_first else None]:
            loc = self.api._locations[lid]
            if vertical_id is None:
                loc.pop("vertical_id", None)
            else:
                loc["vertical_id"] = vertical_id
            if name is not None:
                loc["vertical_name"] = name

    def stored(self) -> Optional[Dict[str, Any]]:
        value = self.keyring.items.get(KEY)
        return json.loads(value) if value else None


@pytest.fixture
def world(tmp_path) -> World:
    return World(tmp_path)


@pytest.fixture
def signed_in(world) -> World:
    assert world.login() == 0, world.output()
    return world


@pytest.fixture(autouse=True)
def _no_real_keyring(monkeypatch):
    """Any use of the real keyring module in these tests is a failure."""
    import keyring

    def refuse(*a: Any, **k: Any) -> None:
        raise AssertionError("the real keyring was used")
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, refuse)


@pytest.fixture(autouse=True)
def _no_real_device_check(monkeypatch):
    """The real status commands (fdesetup, powershell) never run in these tests."""
    import subprocess

    def refuse(*a: Any, **k: Any) -> None:
        raise AssertionError("a real device command was run")
    monkeypatch.setattr(subprocess, "run", refuse)


@pytest.fixture(autouse=True)
def _no_real_folder(monkeypatch, tmp_path):
    """The connector's fixed folder comes from the account database; in tests it is always a temp folder.
    Both sources of the real folder are replaced, and so is ``home`` itself for every module that imported it."""
    from intelligence_cloud.connector import cli, config, core
    fake_home = tmp_path / "account-home"
    monkeypatch.setattr(config, "passwd_home", lambda: fake_home)
    monkeypatch.setattr(config, "windows_local_appdata", lambda: tmp_path / "local-appdata")
    real_home = config.home

    def temp_home(platform=None, account_home=None, appdata=None):
        return real_home(platform, account_home or (lambda: fake_home), appdata or (lambda: tmp_path / "local-appdata"))
    monkeypatch.setattr(config, "home", temp_home)
    monkeypatch.setattr(core, "home", temp_home)
    monkeypatch.setattr(cli, "home", temp_home)
