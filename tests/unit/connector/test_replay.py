"""The remaining replay paths: a keychain that refuses to delete or write, real OS processes started with
different environments, a process killed mid-renewal while others wait, lock timeouts, a fresh connection
for renewal, and the order of the sign-in marker."""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import time
from pathlib import Path

import httpx
import pytest

from intelligence_cloud.connector.config import Busy, file_lock
from intelligence_cloud.connector.guard import ReadOnlyTransport

from . import mp_helpers
from .conftest import BASE, KEY, FakeTerminal


def ok(result):
    data, is_error = result
    assert not is_error, data
    return data


def err(result):
    data, is_error = result
    assert is_error, data
    return data["error"]


class Tap(httpx.BaseTransport):
    """Records each refresh token sent; can lose the answer of the first renewal (the service used it)."""

    def __init__(self, inner, lose_first=False):
        self.inner, self.lose, self.sent, self.headers = inner, lose_first, [], []

    def handle_request(self, r):
        if r.url.path.endswith("/auth/refresh"):
            self.sent.append(json.loads(r.content)["refresh_token"])
            self.headers.append(dict(r.headers))
            resp = self.inner.handle_request(r)
            if self.lose:
                self.lose = False
                raise httpx.ReadTimeout("lost", request=r)
            return resp
        return self.inner.handle_request(r)


# ---------------------------------------------------------------------------------------------- 1. keychain

def test_a_keychain_that_refuses_to_delete_never_lets_a_token_be_sent_twice(signed_in):
    def refuse(*a):
        raise RuntimeError("keychain refused delete")
    signed_in.keyring.delete_password = refuse
    tap = Tap(signed_in.transport, lose_first=True)
    c = signed_in.connector(transport=tap)
    e = err(c.call("whoami"))
    assert e["code"] == "signed_out" and "keychain" in e["message"].lower()
    assert tap.sent == []  # the delete could not be confirmed: nothing was sent
    assert err(c.call("whoami"))["code"] == "signed_out"
    assert tap.sent == []


def test_a_possibly_spent_token_left_in_the_keychain_is_never_sent_again(signed_in):
    """The delete works for the tombstone but the keychain then refuses every change: the spent list stops it."""
    tap = Tap(signed_in.transport, lose_first=True)
    c = signed_in.connector(transport=tap)
    first = signed_in.stored()
    assert err(c.call("whoami"))["code"] == "signed_out"  # the answer was lost: the token counts as spent
    assert len(tap.sent) == 1
    signed_in.keyring.items[KEY] = json.dumps(first)  # e.g. a keychain backup restores the old entry
    assert err(c.call("whoami"))["code"] == "signed_out"
    assert len(tap.sent) == 1  # never sent a second time
    assert KEY not in signed_in.keyring.items


def test_a_failed_write_after_renewal_leaves_nothing_readable(signed_in):
    tap = Tap(signed_in.transport)
    signed_in.keyring.fail_set = True
    c = signed_in.connector(transport=tap)
    assert err(c.call("whoami"))["code"] == "signed_out"
    assert KEY not in signed_in.keyring.items and len(tap.sent) == 1


def test_logout_reports_a_keychain_that_will_not_delete(signed_in):
    from intelligence_cloud.connector.cli import run

    def refuse(*a):
        raise RuntimeError("no")
    signed_in.keyring.delete_password = refuse
    assert run(["logout"], signed_in.deps()) == 1
    assert "by hand" in signed_in.output()


# ---------------------------------------------------------------------------------------------- 2. processes

def _spawn(target, args_list):
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=target, args=a) for a in args_list]
    [p.start() for p in procs]
    [p.join(120) for p in procs]
    return procs


def _ledger(folder: Path):
    path = folder / "ledger.txt"
    return path.read_text().split() if path.exists() else []


def test_processes_started_with_different_environments_share_one_lock(tmp_path):
    mp_helpers.seed(tmp_path)
    homes = [str(tmp_path / f"env-home-{i}") for i in range(4)]
    procs = _spawn(mp_helpers.renew_worker, [(str(tmp_path), h, 25) for h in homes])
    assert all(p.exitcode == 0 for p in procs)
    sent = _ledger(tmp_path)
    assert len(sent) == 100 and len(sent) == len(set(sent))  # every renewal sent a fresh token: zero reuse
    locks = list((tmp_path / "account-home").rglob("session.lock"))
    assert len(locks) == 1  # one lock, whatever HOME / XDG_CONFIG_HOME / APPDATA said


def test_a_process_killed_mid_renewal_while_others_wait_causes_no_replay(tmp_path):
    mp_helpers.seed(tmp_path)
    homes = [str(tmp_path / f"env-home-{i}") for i in range(4)]
    args = [(str(tmp_path), homes[0], 25, 3)] + [(str(tmp_path), h, 25) for h in homes[1:]]
    procs = _spawn(mp_helpers.renew_worker, args)
    assert procs[0].exitcode == 3  # killed after the service used its third token
    sent = _ledger(tmp_path)
    assert len(sent) == len(set(sent))  # nobody sent a token twice
    stored = json.loads(json.loads((tmp_path / "kr.json").read_text()).get(mp_helpers.SERVICE, "null") or "null")
    assert stored is None or stored["refresh"] not in sent  # whatever is left was never sent


# ---------------------------------------------------------------------------------------------- 8. lock timeout

def test_the_lock_times_out_with_a_plain_busy_error(tmp_path):
    lock = tmp_path / "session.lock"
    ready = tmp_path / "ready"
    p = mp.get_context("spawn").Process(target=mp_helpers.hold_lock, args=(str(lock), 3.0, str(ready)))
    p.start()
    try:
        for _ in range(500):
            if ready.exists():
                break
            time.sleep(0.01)
        start = time.monotonic()
        with pytest.raises(Busy):
            with file_lock(lock, timeout=0.3):
                pytest.fail("entered without the lock")
        assert time.monotonic() - start < 2.0
    finally:
        p.join(10)


def test_a_busy_session_is_a_plain_error(signed_in, monkeypatch):
    c = signed_in.connector()
    import contextlib

    @contextlib.contextmanager
    def busy():
        raise Busy()
        yield
    monkeypatch.setattr(c.keychain, "lock", busy)
    e = err(c.call("whoami"))
    assert e["code"] == "busy" and "Try again" in e["message"]


# ---------------------------------------------------------------------------------------------- 6. fresh connection

def test_renewal_uses_a_fresh_connection_that_is_closed(signed_in):
    tap = Tap(signed_in.transport)
    c = signed_in.connector(transport=tap)
    ok(c.call("whoami"))
    assert tap.headers and tap.headers[0].get("connection") == "close"


def test_the_guard_gives_a_new_pool_for_renewal_when_it_owns_the_transport():
    own = ReadOnlyTransport(BASE)
    fresh = own.fresh()
    assert fresh._inner is not own._inner and fresh._closable and not own._closable
    fresh.close()
    injected = httpx.MockTransport(lambda r: httpx.Response(200))
    shared = ReadOnlyTransport(BASE, injected)
    assert shared.fresh()._inner is injected and not shared.fresh()._closable


# ---------------------------------------------------------------------------------------------- 7. marker order

def test_the_marker_changes_before_the_new_entry_is_saved(signed_in):
    from intelligence_cloud.connector.core import Session
    markers = []
    before = Session(signed_in.folder).marker()
    real = signed_in.keyring.set_password

    def record(*a):
        markers.append(Session(signed_in.folder).marker())
        real(*a)
    signed_in.keyring.set_password = record
    term = FakeTerminal([signed_in.user], ["pw"])
    from intelligence_cloud.connector.cli import run
    assert run(["login"], signed_in.deps(term)) == 0
    assert markers and markers[0] != before  # already changed when the new entry was written
    assert Session(signed_in.folder).marker() not in (before, markers[0])  # and changed again after


def test_a_running_server_drops_the_previous_person_at_any_moment(signed_in):
    c = signed_in.connector()
    assert ok(c.call("whoami"))["name"] == "Dana Cho"
    real = signed_in.keyring.set_password
    seen = []

    def look_in_between(*a):
        seen.append(c.call("whoami"))  # the server looks while the new entry is being saved
        real(*a)
    signed_in.keyring.set_password = look_in_between
    from intelligence_cloud.connector.cli import run
    assert run(["login"], signed_in.deps(FakeTerminal([signed_in.user], ["pw"]))) == 0
    signed_in.keyring.set_password = real
    assert ok(c.call("whoami"))["name"].startswith("Base User")


def test_fixture_never_touches_the_real_account_folder():
    from intelligence_cloud.connector import config
    assert "account-home" in str(config.passwd_home())
    assert os.path.realpath(str(config.passwd_home())) != os.path.realpath(os.path.expanduser("~"))
