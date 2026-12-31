"""The key: how it gets in, what is refused, where it is kept, and that it goes nowhere else."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from datetime import date, timedelta

import httpx
import pytest

from intelligence_cloud.connector import config, policy, window
from intelligence_cloud.connector.cli import run
from intelligence_cloud.connector.errors import ConnectorError
from intelligence_cloud.connector.session import KeychainKey, key_client
from intelligence_cloud.testing import FAKE_API_KEY, FAKE_REVOKED_API_KEY

from .conftest import answer, BASE, HEALTH_VERTICAL, KEY


def ok(result):
    data, is_error = result
    assert not is_error, data
    return data


def err(result):
    data, is_error = result
    assert is_error, data
    return data["error"]


def finish(c):
    c.connecting.wait(5)
    return c.connecting.last


# ---------------------------------------------------------------------------------------------- terminal

def test_connect_keeps_only_the_key_the_strict_choice_and_the_day(world):
    assert world.login() == 0
    assert world.stored() == {"key": world.key, "strict": True, "connected_on": date.today().isoformat()}
    assert list(world.keyring.items) == [KEY]
    assert world.key not in world.output() and world.opened == ["https://app.intelligence.cloud/api-keys"]
    assert world.cleared == [world.key]


@pytest.mark.parametrize("bad", ["", "hello", "icl_live_short", FAKE_API_KEY[:-1] + "0"])
def test_what_is_not_a_whole_key_is_never_sent(world, bad):
    assert run(["connect"], world.deps(bad)) == 1
    assert policy.NOT_A_KEY in world.output()
    assert world.api.requests == [] and world.keyring.items == {}


def test_keys_that_cannot_be_used_store_nothing(world):
    restricted = world.api.user_key(world.manager, restricted=True)
    for key, message in ((FAKE_API_KEY, policy.ADMIN_KEY), (FAKE_REVOKED_API_KEY, policy.KEY_REFUSED_NEW),
                         (restricted, policy.RESTRICTED_KEY)):
        world.out.truncate(0)
        assert run(["connect"], world.deps(key)) == 1
        assert message in world.output() and key not in world.output()
        assert world.keyring.items == {}


def test_a_failed_replacement_leaves_the_working_key(signed_in):
    before = signed_in.stored()
    assert run(["connect"], signed_in.deps(FAKE_REVOKED_API_KEY)) == 1
    assert signed_in.stored() == before
    assert ok(signed_in.connector().call("whoami"))


@pytest.mark.parametrize("argv", [["connect", FAKE_API_KEY], ["connect", "--key=" + FAKE_API_KEY], [FAKE_API_KEY]])
def test_a_key_on_the_command_line_is_refused_and_not_repeated(world, argv, capsys):
    assert run(argv, world.deps()) == 2
    said = capsys.readouterr()
    assert "revoke it" in world.output()
    assert FAKE_API_KEY not in world.output() + said.out + said.err and world.keyring.items == {}


def test_the_environment_is_never_read_for_a_key(world, monkeypatch):
    monkeypatch.setenv("IC_API_KEY", world.api.user_key(world.manager))
    assert err(world.connector().call("whoami"))["code"] == "signed_out"
    assert world.api.requests == []


def test_an_unencrypted_disk_is_said_before_a_key_is_made(world):
    from intelligence_cloud.connector import checks
    world.device = checks.CheckResult(False, "off", policy.DISK_OFF_MAC)
    assert run(["connect"], world.deps(world.api.user_key(world.manager))) == 1
    assert world.asked == [] and world.opened == []
    assert err(world.connector().call("connect"))["code"] == "device_not_encrypted"


def says(world, **typed):
    """Someone who types these at the notice, the key and the account check."""
    def ask(title, text, secret):
        what = "key" if secret else "accept" if "Type accept" in text else "yes"
        world.asked.append(what)
        return typed.get(what, what)
    return ask


def test_the_notice_comes_before_the_key_and_once_per_computer(world):
    key = world.api.user_key(world.manager)
    c = world.connector(ask=says(world, key=key))
    ok(c.call("connect"))
    assert finish(c).state == "connected" and world.asked == ["accept", "key", "yes"]
    ok(c.call("connect"))
    finish(c)
    assert world.asked[3:] == ["key", "yes"]
    assert set(json.loads((world.folder / "accepted.json").read_text())) == {"version", "accepted_on"}


def test_without_accepting_there_is_no_key_window(world):
    c = world.connector(ask=says(world, accept="ok"))
    ok(c.call("connect"))
    assert "not accepted" in finish(c).message
    assert world.asked == ["accept"] * 3 and world.opened == [] and world.keyring.items == {}


def test_the_wrong_account_is_not_kept(world):
    key = world.api.user_key(world.user)
    c = world.connector(ask=says(world, key=key, yes="no"))
    ok(c.call("connect"))
    assert "not confirmed" in finish(c).message
    assert world.keyring.items == {} and world.cleared == [key]


def test_the_account_check_names_the_person_and_their_teams(world):
    assert world.login() == 0
    assert "Dana Cho\ndana.cho@example.com\nTeams: Riverbend" in world.asked[-1]


# ---------------------------------------------------------------------------------------------- the assistant's tool

def test_the_assistant_opens_a_window_and_never_sees_the_key(world):
    key = world.api.user_key(world.manager)
    gate = threading.Event()

    def ask(title, text, secret):
        gate.wait(5)
        return answer(key, text, secret)
    c = world.connector(ask=ask)
    first = ok(c.call("connect"))          # answers while the window is still open
    assert first["state"] == "waiting"
    assert "already open" in ok(c.call("connect"))["message"]
    waiting = ok(c.call("my_setup"))
    assert waiting["connected"] is False and waiting["state"] == "waiting"
    gate.set()
    assert finish(c).state == "connected"
    setup = ok(c.call("my_setup"))
    assert setup["connected"] is True and setup["person"]["name"] == "Dana Cho"
    assert key not in json.dumps([first, waiting, setup]) and world.stored()["strict"] is True


def test_the_tool_takes_no_key(world):
    e = err(world.connector().call("connect", {"key": FAKE_API_KEY}))
    assert e["code"] == "invalid_argument" and "icl_" not in e["message"]
    assert world.keyring.items == {}


@pytest.mark.parametrize("typed,expect", [
    (FAKE_REVOKED_API_KEY, policy.KEY_REFUSED_NEW), ("nonsense", policy.NOT_A_KEY), (None, "closed without a key")])
def test_a_failed_window_says_why_in_my_setup_and_can_be_opened_again(world, typed, expect):
    def ask(title, text, secret):
        if typed is None:
            raise window.Cancelled()
        return answer(typed, text, secret)
    c = world.connector(ask=ask)
    ok(c.call("connect"))
    assert finish(c).state == "failed"
    s = ok(c.call("my_setup"))
    assert s["connected"] is False and expect in s["last_attempt"] and "nonsense" not in json.dumps(s)
    assert ok(c.call("connect"))["state"] == "waiting"


def test_healthcare_is_refused_in_the_window_too(world):
    world.set_industry(HEALTH_VERTICAL)
    key = world.api.user_key(world.manager)
    c = world.connector(ask=lambda title, text, secret: answer(key, text, secret))
    ok(c.call("connect"))
    assert finish(c).message == policy.HEALTHCARE_REFUSAL and world.keyring.items == {}


# ---------------------------------------------------------------------------------------------- a running connector

def test_a_revoked_key_says_so_and_a_new_one_takes_over(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    signed_in.api.revoke_key(signed_in.key)
    e = err(c.call("find_calls"))
    assert e["code"] == "key_refused" and "connect" in e["message"]
    s = ok(c.call("my_setup"))
    assert s["connected"] is False and s["state"] == "key_refused"
    assert signed_in.login() == 0
    assert ok(c.call("whoami"))


def test_a_new_person_and_a_disconnect_count_from_the_next_call(signed_in):
    c = signed_in.connector()
    assert ok(c.call("whoami"))["name"] == "Dana Cho"
    assert signed_in.login(signed_in.user) == 0
    assert ok(c.call("whoami"))["name"] != "Dana Cho"
    assert run(["disconnect"], signed_in.deps()) == 0
    sent = len(signed_in.api.requests)
    assert err(c.call("whoami"))["code"] == "signed_out"
    assert len(signed_in.api.requests) == sent and signed_in.keyring.items == {}
    assert "revoke" in signed_in.output()


def test_the_key_is_sent_only_to_the_api_host(world):
    from intelligence_cloud.connector.brand import make
    seen = []
    inner = world.transport

    class Tap(httpx.BaseTransport):
        def handle_request(self, r):
            seen.append((r.url.host, r.headers.get("Authorization", "")))
            return inner.handle_request(r)
    assert world.login() == 0
    c = world.connector(transport=Tap(), brand=make({"app_url": "https://calls.harborview.example"}))
    found = ok(c.call("find_calls", {"limit": 1}))
    assert {h for h, _ in seen} == {"app.intelligence.cloud"} and all(world.key in a for _, a in seen)
    assert found["calls"][0]["link"].startswith("https://calls.harborview.example/")  # links follow the brand


def test_expiry_is_counted_from_the_day_it_was_connected(signed_in):
    k = KeychainKey(signed_in.keyring, signed_in.folder / "session.lock")
    assert k.expiry()[1] == 90
    assert "reminder" not in ok(signed_in.connector().call("my_setup"))["key"]
    k.save(signed_in.key, today=date.today() - timedelta(days=80))
    note = ok(signed_in.connector().call("my_setup"))["key"]
    assert note["lasts_until_at_most"] == (date.today() + timedelta(days=10)).isoformat()
    assert "connect" in note["reminder"]


# ---------------------------------------------------------------------------------------------- strict mode

def test_strict_mode_is_relaxed_only_in_a_terminal_with_the_key(world):
    key = world.api.user_key(world.manager)
    assert run(["connect", "--no-strict"], world.deps(key, terminal=False)) == 2
    assert world.keyring.items == {}
    assert run(["connect", "--no-strict"], world.deps(key)) == 0
    assert world.stored()["strict"] is False
    running = world.connector()
    assert "transcript" in [t.name for t in running.current_tools()]
    assert run(["settings", "--strict"], world.deps()) == 0
    assert "transcript" not in [t.name for t in running.current_tools()]


def test_connecting_from_the_assistant_is_always_strict(world):
    assert world.login(strict=False) == 0
    key = world.api.user_key(world.manager)
    c = world.connector(ask=lambda title, text, secret: answer(key, text, secret))
    ok(c.call("connect"))
    assert finish(c).state == "connected" and world.stored()["strict"] is True


# ---------------------------------------------------------------------------------------------- keychain, status

def test_a_keychain_that_fails(world):
    world.keyring.fail_set = True
    assert world.login() == 1
    assert policy.KEYCHAIN_NOT_SAVED in world.output()

    class Locked:
        def get_password(self, *a):
            raise RuntimeError("locked")
    e = err(world.connector(keyring=Locked()).call("whoami"))
    assert e["code"] == "keychain_unavailable" and "locked" in e["message"]


def test_a_damaged_entry_is_not_connected_and_strict(world):
    for value in ("not json", "[]", "{}", '{"key": "icl_live_x", "strict": false}'):
        world.keyring.items[KEY] = value
        c = world.connector()
        assert c.strict is True and err(c.call("whoami"))["code"] == "signed_out"


def test_status_never_shows_the_key(signed_in):
    assert run(["status"], signed_in.deps()) == 0
    out = signed_in.output()
    assert "Connected as: Dana Cho" in out and "Key lasts until" in out and signed_in.key not in out


def test_the_client_needs_the_guard_and_takes_no_unmasking(world):
    with pytest.raises(ValueError):
        key_client(FAKE_API_KEY, httpx.MockTransport(world.api), BASE)
    from intelligence_cloud.connector.guard import ReadOnlyTransport
    with pytest.raises(ValueError):
        key_client(FAKE_API_KEY, ReadOnlyTransport(BASE, world.transport), BASE, mask_numbers=False)
    with pytest.raises(ConnectorError):
        KeychainKey(world.keyring, world.folder / "session.lock").save("nope")


# ---------------------------------------------------------------------------------------------- the window

class Done:
    def __init__(self, code=0, out=b"", err=b""):
        self.returncode, self.stdout, self.stderr = code, out, err


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_the_window_masks_and_returns_only_through_the_pipe(platform):
    seen = {}

    def fake(argv, **kw):
        seen.update(argv=argv, **kw)
        return Done(out=b" " + FAKE_API_KEY.encode() + b"\r\n")
    assert window.ask_in_window("Connect X", "steps", run=fake, platform=platform) == FAKE_API_KEY
    assert (seen["argv"][-1] if platform == "darwin" else seen["env"]["IC_WINDOW_HIDE"]) == "1"
    assert seen["capture_output"] and seen["stdin"] == subprocess.DEVNULL
    script = window._MAC if platform == "darwin" else window._WIN
    assert ("hidden answer hide" if platform == "darwin" else "UseSystemPasswordChar = $true") in script


@pytest.mark.parametrize("done,error", [
    (Done(1, err=b"execution error: User canceled. (-128)"), window.Cancelled), (Done(10), window.Cancelled),
    (Done(1, err=b"error: timeout (5000)"), window.Cancelled), (Done(1, err=b"no display"), window.NoWindow)])
def test_a_window_that_gives_no_key(done, error):
    with pytest.raises(error):
        window.ask_in_window("t", "x", run=lambda *a, **k: done, platform="darwin")
    with pytest.raises(window.NoWindow):
        window.ask_in_window("t", "x", platform="linux")


def test_the_windows_window_needs_no_policy_change_and_a_full_path():
    argv, _ = window.command("t", "x", platform="win32")
    assert "Bypass" not in argv and argv[0].endswith(r"\System32\WindowsPowerShell\v1.0\powershell.exe")


def test_a_cut_short_key_is_cleared_from_the_clipboard_too(world):
    cut = world.api.user_key(world.manager)[:-3]
    assert run(["connect"], world.deps(cut)) == 1
    assert world.cleared == [cut]


def test_no_setting_can_choose_another_keychain(monkeypatch):
    import types
    from intelligence_cloud.connector.session import NoKeychain, default_keyring
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

    class Vault:
        persist = "enterprise"
    monkeypatch.setitem(sys.modules, "keyring.backends.Windows", types.SimpleNamespace(WinVaultKeyring=Vault))
    assert default_keyring("win32").persist == "local machine"
    monkeypatch.setitem(sys.modules, "keyring.backends.Windows", None)
    none = default_keyring("win32")
    assert isinstance(none, NoKeychain)
    with pytest.raises(ConnectorError):
        KeychainKey(none, None).key()


# ---------------------------------------------------------------------------------------------- the folder

@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_no_environment_variable_moves_the_folder(monkeypatch, tmp_path, platform):
    account, appdata = tmp_path / "account", tmp_path / "known-folder"
    first = config.home(platform=platform, account_home=lambda: account, appdata=lambda: appdata)
    for name in ("IC_CONNECTOR_HOME", "HOME", "XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / ("moved-" + name)))
    assert config.home(platform=platform, account_home=lambda: account, appdata=lambda: appdata) == first
