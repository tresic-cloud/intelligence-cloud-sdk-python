"""Sign-in in a terminal, the keychain, single-use refresh tokens under a lock, session over, logout, status."""
from __future__ import annotations

import json

import httpx
import pytest

from intelligence_cloud.connector import policy
from intelligence_cloud.connector.cli import run
from intelligence_cloud.connector.session import KeychainTokenStore

from .conftest import PASSWORD, FakeTerminal, MfaTransport

KEY = (policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT)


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


# ---------------------------------------------------------------------------------------------- login

def test_login_stores_only_the_refresh_token(world):
    assert world.login() == 0, world.output()
    assert list(world.keyring.items) == [KEY]
    stored = world.keyring.items[KEY]
    assert stored.startswith("fake-refresh-")
    out = world.output()
    assert "Signed in as Dana Cho" in out and "Device check: FileVault is on." in out
    assert "Health check: None of your teams" in out and "Strict mode is on" in out
    text = folder_text(world)
    assert "fake-access-" not in text and "fake-refresh-" not in text and "dana.cho" not in text
    assert PASSWORD not in out and stored not in out
    assert world.term.secret_prompts == ["Password (hidden): "]


def test_login_needs_a_real_terminal(world):
    term = FakeTerminal(["dana.cho@example.com"], [PASSWORD], interactive=False)
    assert run(["login"], world.deps(term)) == 2
    assert "terminal window" in world.output()
    assert world.api.auth_log == [] and world.keyring.items == {}


def test_a_hidden_prompt_that_falls_back_to_echo_is_refused(world):
    term = FakeTerminal(["dana.cho@example.com"], [None])  # getpass could not hide the input
    assert run(["login"], world.deps(term)) == 1
    assert world.api.auth_log == [] and world.keyring.items == {}


def test_login_has_no_password_argument():
    from intelligence_cloud.connector.cli import parser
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
    assert "email or password is wrong" in world.output().lower() or "Sign-in failed" in world.output()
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
    assert any("cannot be renewed" in s for s in term.said)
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
    world.api.fail_next(sign_in="mfa_required")  # the published shape: status only
    assert world.login() == 1
    assert "emailed sign-in code" in world.output() and world.keyring.items == {}


# ---------------------------------------------------------------------------------------------- renewal

class LockSpy:
    """Records the order of lock and keychain events."""

    def __init__(self, store: KeychainTokenStore, keyring):
        self.events = []
        real_lock = store.lock
        real_set = keyring.set_password

        def lock():
            import contextlib

            @contextlib.contextmanager
            def cm():
                with real_lock():
                    self.events.append("lock")
                    yield
                    self.events.append("unlock")
            return cm()

        def set_password(*a):
            self.events.append("write")
            real_set(*a)
        store.lock = lock
        keyring.set_password = set_password


def test_renewal_writes_the_new_token_before_the_lock_is_released(signed_in):
    c = signed_in.connector()
    first = signed_in.keyring.items[KEY]
    spy = LockSpy(c.store, signed_in.keyring)
    ok(c.call("whoami"))  # no access token in this process yet: one renewal
    second = signed_in.keyring.items[KEY]
    assert second != first
    assert spy.events == ["lock", "write", "unlock"]
    signed_in.api.expire_access_tokens()
    ok(c.call("find_calls"))
    assert signed_in.keyring.items[KEY] not in (first, second)
    assert spy.events == ["lock", "write", "unlock"] * 2
    assert all(kind != "refresh_reused" for kind, _ in signed_in.api.auth_log)


def test_two_processes_share_one_session_without_reusing_a_token(signed_in):
    a = signed_in.connector()
    b = signed_in.connector()
    ok(a.call("whoami"))
    ok(b.call("whoami"))  # b renews with the token a wrote, not the one a used
    signed_in.api.expire_access_tokens()
    ok(a.call("find_calls"))
    ok(b.call("find_calls"))
    assert all(kind != "refresh_reused" for kind, _ in signed_in.api.auth_log)


def test_a_failed_renewal_deletes_the_token_and_tools_say_signed_out(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    signed_in.api._end_sessions(signed_in.manager)  # the session ended elsewhere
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


# ---------------------------------------------------------------------------------------------- logout, status

def test_logout_forgets_locally_and_ends_no_other_session(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    other = signed_in.api.client(role="user", as_user=signed_in.manager)
    other.conversations.me()  # the person's other session (the web app, say)
    signed_in.api.reset_log()
    assert run(["logout"], signed_in.deps()) == 0
    assert signed_in.keyring.items == {}
    assert signed_in.api.requests == [] and signed_in.api.auth_log == []
    assert other.conversations.me().name == "Dana Cho"  # still signed in elsewhere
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


def test_settings_strict_and_no_strict(world):
    assert run(["settings"], world.deps(FakeTerminal())) == 0
    assert "Strict mode: on" in world.output()
    assert run(["settings", "--no-strict"], world.deps(FakeTerminal(interactive=False))) == 2
    assert not (world.folder / "settings.json").exists()
    assert world.connector().strict is True
    assert run(["settings", "--no-strict"], world.deps(FakeTerminal())) == 0
    assert world.connector().strict is False
    assert run(["settings", "--strict"], world.deps(FakeTerminal(interactive=False))) == 0
    assert world.connector().strict is True
    assert json.loads((world.folder / "settings.json").read_text()) == {"strict": True}


def test_a_settings_file_with_anything_but_false_stays_strict(world):
    (world.folder / "settings.json").write_text('{"strict": "no"}')
    assert world.connector().strict is True
    (world.folder / "settings.json").write_text("not json")
    assert world.connector().strict is True


def test_keychain_store_holds_the_access_token_in_memory_only(tmp_path):
    from .conftest import MemoryKeyring
    from intelligence_cloud.auth import Tokens
    kr = MemoryKeyring()
    store = KeychainTokenStore(kr, tmp_path / "lock")
    assert store.get() is None
    store.set(Tokens(access_token="A1", refresh_token="R1", expires_at=9e9))
    assert kr.items == {KEY: "R1"}
    t = store.get()
    assert (t.access_token, t.refresh_token) == ("A1", "R1")
    fresh = KeychainTokenStore(kr, tmp_path / "lock")  # another process: no access token
    t2 = fresh.get()
    assert t2.access_token == "" and t2.refresh_token == "R1" and t2.expired()
    store.set(None)
    assert kr.items == {} and store.get() is None


def test_the_guard_wraps_the_sign_in_too(world):
    """Sign-in goes through the read-only transport: a redirect of the sign-in elsewhere is refused."""
    seen = []
    world.transport = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={}))
    term = FakeTerminal([world.manager], [PASSWORD])
    run(["login"], world.deps(term))
    assert [r.url.path for r in seen] == ["/api/v1/auth/login"]
