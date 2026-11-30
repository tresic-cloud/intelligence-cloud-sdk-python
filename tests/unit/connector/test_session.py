"""Sign-in in a terminal, the keychain entry, single-use refresh tokens renewed under a lock with a tombstone,
crashes and network failures at renewal, session over, logout, status, and the strict-mode bypasses."""
from __future__ import annotations

import json
import threading

import httpx
import pytest

from intelligence_cloud.auth import Tokens
from intelligence_cloud.connector import config, policy
from intelligence_cloud.connector.cli import parser, run
from intelligence_cloud.connector.guard import ReadOnlyTransport
from intelligence_cloud.connector.session import KeychainSession, Terminal, windows_console

from .conftest import BASE, KEY, PASSWORD, FakeTerminal, MemoryKeyring, MfaTransport


def ok(result):
    data, is_error = result
    assert not is_error, data
    return data


def err(result):
    data, is_error = result
    assert is_error, data
    return data["error"]


def folder_text(world) -> str:
    return "\n".join(p.read_text(errors="replace") for p in world.folder.iterdir() if p.is_file())


def reused(world) -> bool:
    return any(kind == "refresh_reused" for kind, _ in world.api.auth_log)


# ---------------------------------------------------------------------------------------------- login

def test_login_stores_only_the_refresh_token_and_the_strict_choice(world):
    assert world.login() == 0, world.output()
    assert list(world.keyring.items) == [KEY]
    entry = world.stored()
    assert set(entry) == {"refresh", "strict"} and entry["strict"] is True
    assert entry["refresh"].startswith("fake-refresh-")
    out = world.output()
    assert "Signed in as Dana Cho" in out and "Device check: FileVault is on." in out
    assert "Health check: None of your teams" in out and "Strict mode is on" in out
    text = folder_text(world)
    assert "fake-access-" not in text and "fake-refresh-" not in text and "dana.cho" not in text
    assert PASSWORD not in out and entry["refresh"] not in out
    assert world.term.secret_prompts == ["Password (hidden): "]


def test_login_needs_a_real_terminal(world):
    term = FakeTerminal(["dana.cho@example.com"], [PASSWORD], interactive=False)
    assert run(["login"], world.deps(term)) == 2
    assert "terminal window" in world.output()
    assert world.api.auth_log == [] and world.keyring.items == {}


def test_a_hidden_prompt_that_falls_back_to_echo_is_refused(world):
    term = FakeTerminal(["dana.cho@example.com"], [None])
    assert run(["login"], world.deps(term)) == 1
    assert world.api.auth_log == [] and world.keyring.items == {}


def test_login_has_no_password_argument():
    with pytest.raises(SystemExit):
        parser().parse_args(["login", "--password", "x"])
    with pytest.raises(SystemExit):
        parser().parse_args(["login", "x@example.com", "secret"])


def test_login_ignores_the_environment(world, monkeypatch):
    monkeypatch.setenv("IC_USER_PASSWORD", PASSWORD)
    monkeypatch.setenv("IC_PASSWORD", PASSWORD)
    term = FakeTerminal(["dana.cho@example.com"], [])
    assert run(["login"], world.deps(term)) == 1
    assert world.api.auth_log == []


def test_an_administrator_login_is_refused_and_nothing_is_stored(world):
    assert world.login(world.admin_email) == 1
    assert "administrator login" in world.output() and "Nothing was stored" in world.output()
    assert world.keyring.items == {}
    assert not (world.folder / "session.json").exists()


def test_wrong_password(world):
    world.api.fail_next(sign_in="invalid_credentials")
    assert world.login() == 1
    assert world.keyring.items == {}


def test_expired_password(world):
    world.api.fail_next(sign_in="password_expired")
    assert world.login() == 1
    assert "expired" in world.output() and world.keyring.items == {}


def test_emailed_code_sign_in(world):
    world.transport = MfaTransport(world.api)
    term = FakeTerminal([world.manager], [PASSWORD, "r", "000000", "123456"])
    assert run(["login"], world.deps(term)) == 0, world.output()
    assert any("sign-in code was sent to b***@example.com" in s for s in term.said)
    assert "cannot be renewed" in world.output()
    assert world.transport.calls[:4] == ["POST /api/v1/auth/login", "POST /api/v1/auth/mfa/challenge",
                                         "POST /api/v1/auth/mfa/verify", "POST /api/v1/auth/mfa/verify"]
    assert term.secret_prompts[1:] == ["Code (hidden, or r to resend): "] * 3
    assert KEY in world.keyring.items


def test_emailed_code_not_accepted(world):
    world.transport = MfaTransport(world.api)
    term = FakeTerminal([world.manager], [PASSWORD, "1", "2", "3"])
    assert run(["login"], world.deps(term)) == 1
    assert "not accepted" in world.output() and world.keyring.items == {}


def test_mfa_without_the_code_flow_is_refused_plainly(world):
    world.api.fail_next(sign_in="mfa_required")
    assert world.login() == 1
    assert "emailed sign-in code" in world.output() and world.keyring.items == {}


def test_the_guard_wraps_the_sign_in_too(world):
    seen = []
    world.transport = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={}))
    run(["login"], world.deps(FakeTerminal([world.manager], [PASSWORD])))
    assert [r.url.path for r in seen] == ["/api/v1/auth/login"]


# ---------------------------------------------------------------------------------------------- renewal

class Recorder(MemoryKeyring):
    """A keyring that records each change, so the order against the lock and the request can be checked."""

    def __init__(self, base: MemoryKeyring, events: list):
        super().__init__()
        self.items = base.items
        self.events = events

    def set_password(self, *a):
        self.events.append("write")
        super().set_password(*a)

    def delete_password(self, *a):
        self.events.append("delete")
        super().delete_password(*a)


def test_renewal_takes_the_token_out_before_sending_and_writes_the_new_one_before_unlocking(signed_in):
    events = []
    inner = signed_in.transport

    class Tap(httpx.BaseTransport):
        def handle_request(self, r):
            if r.url.path.endswith("/auth/refresh"):
                events.append("send")
                assert KEY not in signed_in.keyring.items  # the tombstone is in place while the request is out
            return inner.handle_request(r)
    signed_in.keyring = Recorder(signed_in.keyring, events)
    c = signed_in.connector(transport=Tap())
    real_lock = c.keychain.lock

    import contextlib

    @contextlib.contextmanager
    def lock():
        with real_lock():
            events.append("lock")
            yield
            events.append("unlock")
    c.keychain.lock = lock
    first = signed_in.stored()["refresh"]
    ok(c.call("whoami"))
    renewal = ["lock", "delete", "send", "write", "unlock"]
    starts = [i for i in range(len(events)) if events[i:i + 5] == renewal]
    assert len(starts) == 1 and [e for e in events if e in ("delete", "send", "write")] == renewal[1:4]
    assert signed_in.stored()["refresh"] != first and signed_in.stored()["strict"] is True
    signed_in.api.expire_access_tokens()  # the service refuses the access token: one more renewal
    ok(c.call("find_calls"))
    assert events.count("send") == 2 and not reused(signed_in)


class Crash(KeyboardInterrupt):
    """The process stops (killed, interrupted) at a chosen point: nothing after it runs."""


def test_a_crash_after_the_refresh_left_never_replays_the_used_token(signed_in):
    inner = signed_in.transport

    class AfterSend(httpx.BaseTransport):
        def handle_request(self, r):
            resp = inner.handle_request(r)  # the service has used the token
            if r.url.path.endswith("/auth/refresh"):
                raise Crash()
            return resp
    c = signed_in.connector(transport=AfterSend())
    with pytest.raises(Crash):
        c.call("whoami")
    assert signed_in.keyring.items == {}  # nothing left to replay
    signed_in.api.reset_log()
    nxt = signed_in.connector()  # the next start
    assert err(nxt.call("whoami"))["code"] == "signed_out"
    assert signed_in.api.auth_log == [] and not reused(signed_in)
    other = signed_in.api.client(role="user", as_user=signed_in.manager)
    assert other.conversations.me().name == "Dana Cho"  # the person's other sessions were not ended


def test_a_crash_before_the_refresh_left_also_leaves_no_token(signed_in):
    inner = signed_in.transport

    class BeforeSend(httpx.BaseTransport):
        def handle_request(self, r):
            if r.url.path.endswith("/auth/refresh"):
                raise Crash()
            return inner.handle_request(r)
    with pytest.raises(Crash):
        signed_in.connector(transport=BeforeSend()).call("whoami")
    assert signed_in.keyring.items == {}  # fails safe: a new sign-in, never a replay


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_a_renewal_that_never_left_keeps_the_session(signed_in, failure):
    inner = signed_in.transport
    down = [True]

    class Down(httpx.BaseTransport):
        def handle_request(self, r):
            if down[0] and r.url.path.endswith("/auth/refresh"):
                raise failure("down", request=r)
            return inner.handle_request(r)
    before = signed_in.stored()
    c = signed_in.connector(transport=Down())
    e = err(c.call("whoami"))
    assert e["code"] == "network" and "could not be reached" in e["message"]
    assert signed_in.stored() == before  # put back exactly
    down[0] = False
    assert ok(c.call("whoami"))["name"] == "Dana Cho"
    assert not reused(signed_in)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError,
                                     httpx.ReadError])
def test_a_renewal_that_may_have_reached_the_service_counts_the_token_as_spent(signed_in, failure):
    inner = signed_in.transport

    class Lost(httpx.BaseTransport):
        def handle_request(self, r):
            if r.url.path.endswith("/auth/refresh"):
                inner.handle_request(r)
                raise failure("lost", request=r)
            return inner.handle_request(r)
    c = signed_in.connector(transport=Lost())
    assert err(c.call("whoami"))["code"] == "signed_out"
    assert signed_in.keyring.items == {}


def test_a_rate_limited_renewal_keeps_the_session(signed_in):
    before = signed_in.stored()
    signed_in.api.fail_next(429, path="/auth/refresh")
    c = signed_in.connector()
    assert err(c.call("whoami"))["code"] == "rate_limited"
    assert signed_in.stored() == before
    assert ok(c.call("whoami"))


def test_two_processes_renewing_at_once_never_reuse_a_token(signed_in):
    """Two connectors (separate keychain sessions, as two processes) renew in parallel threads, many times."""
    import time
    inner = signed_in.transport

    class Slow(httpx.BaseTransport):
        def handle_request(self, r):
            if r.url.path.endswith("/auth/refresh"):
                time.sleep(0.01)  # widen the window between send and store
            return inner.handle_request(r)
    a = signed_in.connector(transport=Slow())
    b = signed_in.connector(transport=Slow())
    errors = []

    def work(c):
        for _ in range(5):
            c.keychain.drop_access()
            data, is_error = c.call("whoami")
            if is_error:
                errors.append(data)
    threads = [threading.Thread(target=work, args=(x,)) for x in (a, b, a, b)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and not reused(signed_in)
    assert sum(1 for kind, _ in signed_in.api.auth_log if kind == "refresh") >= 10


def test_two_processes_one_crashes_mid_renewal(signed_in):
    inner = signed_in.transport
    crashed = threading.Event()

    class AfterSend(httpx.BaseTransport):
        def handle_request(self, r):
            resp = inner.handle_request(r)
            if r.url.path.endswith("/auth/refresh"):
                crashed.set()
                raise Crash()
            return resp
    a = signed_in.connector(transport=AfterSend())
    b = signed_in.connector()

    def run_a():
        try:
            a.call("whoami")
        except Crash:
            pass
    t = threading.Thread(target=run_a)
    t.start()
    t.join()
    assert crashed.is_set()
    assert err(b.call("whoami"))["code"] == "signed_out"
    assert not reused(signed_in)


def test_a_failed_renewal_deletes_the_token_and_tools_say_signed_out(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    signed_in.api._end_sessions(signed_in.manager)
    e = err(c.call("find_calls"))
    assert e == {"status": 401, "code": "signed_out", "message": policy.SIGNED_OUT}
    assert signed_in.keyring.items == {}
    assert err(c.call("whoami"))["code"] == "signed_out"


def test_a_keychain_that_cannot_be_written_signs_out(signed_in):
    c = signed_in.connector()
    signed_in.keyring.fail_set = True
    assert err(c.call("whoami"))["code"] == "signed_out"
    assert signed_in.keyring.items == {}


def test_not_signed_in(world):
    c = world.connector()
    e = err(c.call("find_calls"))
    assert e["code"] == "signed_out" and "ic-connector login" in e["message"]
    assert world.api.requests == [] and world.api.auth_log == []


def test_a_new_login_is_picked_up_by_a_running_server(signed_in):
    c = signed_in.connector()
    assert ok(c.call("whoami"))["name"] == "Dana Cho"
    assert signed_in.login(signed_in.user) == 0
    assert ok(c.call("whoami"))["name"].startswith("Base User")


def test_the_sdk_client_never_renews_or_signs_in_by_itself(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    client = c._signed_in()._me.__self__._c
    with pytest.raises(Exception):
        client.login()
    assert client._store.get() is None  # the SDK's own token store is never used


# ---------------------------------------------------------------------------------------------- logout, status

def test_logout_forgets_locally_and_ends_no_other_session(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    other = signed_in.api.client(role="user", as_user=signed_in.manager)
    other.conversations.me()
    signed_in.api.reset_log()
    assert run(["logout"], signed_in.deps()) == 0
    assert signed_in.keyring.items == {}
    assert signed_in.api.requests == [] and signed_in.api.auth_log == []
    assert other.conversations.me().name == "Dana Cho"
    assert err(c.call("whoami"))["code"] == "signed_out"
    assert "not affected" in signed_in.output()


def test_status_shows_everything_but_tokens(signed_in):
    c = signed_in.connector()
    ok(c.call("find_calls", {"limit": 2}))
    assert run(["status"], signed_in.deps()) == 0
    out = signed_in.output()
    assert "Strict mode: on" in out and "Signed in as: Dana Cho (dana.cho@example.com)" in out
    assert f"Call items today: 2 used, {policy.DAILY_CONTENT_ITEMS - 2} left of {policy.DAILY_CONTENT_ITEMS}" in out
    assert "Device check: passed" in out and "Health check: passed" in out
    assert "fake-access-" not in out and "fake-refresh-" not in out


def test_status_when_signed_out(world):
    assert run(["status"], world.deps()) == 0
    assert "Signed in: no." in world.output()


# ---------------------------------------------------------------------------------------------- strict mode

def test_strict_mode_is_relaxed_only_by_a_new_sign_in(world):
    assert world.login(strict=False) == 0
    assert world.stored()["strict"] is False and "Strict mode is off" in world.output()
    assert world.connector().strict is False


def test_settings_no_strict_no_longer_exists(world):
    assert world.login() == 0
    with pytest.raises(SystemExit):
        parser().parse_args(["settings", "--no-strict"])
    assert world.stored()["strict"] is True


def test_settings_strict_tightens_without_a_password_and_a_running_server_follows(world):
    assert world.login(strict=False) == 0
    c = world.connector()
    assert "transcript" in [t.name for t in c.current_tools()]
    assert ok(c.call("transcript", {"call_id": world.call_ids[0]}))
    assert run(["settings", "--strict"], world.deps(FakeTerminal(interactive=False))) == 0
    assert world.stored()["strict"] is True
    assert err(c.call("transcript", {"call_id": world.call_ids[0]}))["code"] == "unknown_tool"
    assert "transcript" not in [t.name for t in c.current_tools()]


def test_a_settings_file_written_by_hand_changes_nothing(world):
    assert world.login() == 0
    (world.folder / "settings.json").write_text('{"strict": false}')
    c = world.connector()
    assert c.strict is True
    assert err(c.call("transcript", {"call_id": world.call_ids[0]}))["code"] == "unknown_tool"


def test_a_faked_terminal_cannot_relax_strict_mode_without_the_password(world):
    """`script` gives a command a real terminal; relaxing still needs the password typed at a sign-in."""
    assert world.login() == 0
    term = FakeTerminal([world.manager], [""], interactive=True)  # a terminal, but no password typed
    assert run(["login", "--no-strict"], world.deps(term)) == 1
    assert world.stored()["strict"] is True
    world.api.fail_next(sign_in="invalid_credentials")
    assert run(["login", "--no-strict"], world.deps(FakeTerminal([world.manager], ["guess"]))) == 1
    assert world.stored()["strict"] is True


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_no_environment_variable_moves_the_folder(monkeypatch, tmp_path, platform):
    account = tmp_path / "account"
    appdata = tmp_path / "known-folder"
    first = config.home(platform=platform, account_home=lambda: account, appdata=lambda: appdata)
    for name in ("IC_CONNECTOR_HOME", "HOME", "XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / ("moved-" + name)))
    again = config.home(platform=platform, account_home=lambda: account, appdata=lambda: appdata)
    assert again == first
    assert str(first).startswith(str(appdata if platform == "win32" else account))
    assert not any(p.name.startswith("moved-") for p in tmp_path.iterdir())


def test_the_posix_home_comes_from_the_account_database(monkeypatch):
    import os
    pwd = pytest.importorskip("pwd")
    monkeypatch.setenv("HOME", "/nonexistent-elsewhere")
    from importlib import reload
    import intelligence_cloud.connector.config as fresh_config
    real = reload(fresh_config).passwd_home  # the shipped function, not the test double
    assert str(real()) == pwd.getpwuid(os.getuid()).pw_dir
    reload(fresh_config)


def test_the_keychain_lock_lives_in_the_fixed_folder(world):
    c = world.connector()
    assert c.keychain._lock_path == world.folder / "session.lock"


class ConsoleAPI:
    """An injected console API: the handle and GetConsoleMode answers a real Windows would give."""

    def __init__(self, handle=7, mode=True, fail=False):
        self.handle, self.mode, self.fail, self.calls = handle, mode, fail, []

    def get_osfhandle(self, fd):
        self.calls.append(("handle", fd))
        if self.fail:
            raise OSError("bad fd")
        return self.handle

    def get_console_mode(self, handle):
        self.calls.append(("mode", handle))
        return self.mode


class Stdin:
    def fileno(self):
        return 0


@pytest.mark.parametrize("api,expected", [
    (ConsoleAPI(), True),                       # a console
    (ConsoleAPI(mode=False), False),            # NUL or a pipe: isatty may say yes, GetConsoleMode says no
    (ConsoleAPI(handle=-1), False),             # an invalid handle
    (ConsoleAPI(fail=True), False),             # cannot be determined
    (ConsoleAPI(mode=1), False),                # anything but a real True
])
def test_windows_console_detection_through_the_console_api(api, expected):
    assert windows_console(Stdin(), api=api) is expected
    assert api.calls[0] == ("handle", 0)


def test_windows_console_detection_refuses_without_a_handle():
    class NotAConsole:
        def fileno(self):
            raise OSError("no handle")
    assert windows_console(NotAConsole(), api=ConsoleAPI()) is False


def test_windows_terminal_uses_the_console_api(monkeypatch):
    import io
    import sys

    class TtyNul(io.StringIO):
        def isatty(self):
            return True  # NUL says it is a tty on Windows
    monkeypatch.setattr(sys, "stdin", TtyNul())
    monkeypatch.setattr("os.name", "nt")
    from intelligence_cloud.connector import session
    seen = []
    monkeypatch.setattr(session, "windows_console", lambda: seen.append(1) or False)
    assert Terminal().interactive() is False and seen == [1]


def test_keychain_session_holds_the_access_token_in_memory_only(tmp_path):
    kr = MemoryKeyring()
    s = KeychainSession(kr, tmp_path / "lock", ReadOnlyTransport(BASE, httpx.MockTransport(lambda r: None)), BASE)
    assert not s.has_session() and s.strict() is True
    s.save(Tokens(access_token="A1", refresh_token="R1", expires_at=9e9), strict=False)
    assert json.loads(kr.items[KEY]) == {"refresh": "R1", "strict": False}
    assert s.access_token().access_token == "A1"
    assert "A1" not in kr.items[KEY]
    s.forget()
    assert kr.items == {} and s.strict() is True
