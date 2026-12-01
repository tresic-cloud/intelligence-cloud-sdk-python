"""The connector's folder (always the injected temp folder here) vanishing or failing while a server runs:
what can be recreated is recreated; what cannot gives a plain error, never ``internal``; status still prints
the budget lines."""
from __future__ import annotations

import os
import shutil

import pytest

from intelligence_cloud.connector.cli import run

from .test_analysis import err, ok


def test_a_folder_removed_while_running_is_recreated(signed_in):
    c = signed_in.connector()
    ok(c.call("find_calls", {"limit": 2}))
    shutil.rmtree(signed_in.folder)
    data = ok(c.call("find_calls", {"limit": 1}))  # a missing counter is a fresh day, as documented
    assert data["budget_left_today"]["left"] == data["budget_left_today"]["limit"] - 1
    assert (signed_in.folder / "budget.json").exists() and (signed_in.folder / "budget.lock").exists()
    assert ok(c.call("whoami"))


@pytest.mark.parametrize("name", ["budget.json", "budget.lock", "session.lock", "session.json", "spent.json"])
def test_a_file_removed_while_running_is_not_an_error(signed_in, name):
    c = signed_in.connector()
    ok(c.call("whoami"))
    (signed_in.folder / name).unlink(missing_ok=True)
    signed_in.api.expire_access_tokens()
    c.keychain.drop_access()
    assert ok(c.call("find_calls", {"limit": 1}))


def test_status_prints_the_budget_lines_after_the_folder_vanished(signed_in):
    ok(signed_in.connector().call("find_calls", {"limit": 2}))
    shutil.rmtree(signed_in.folder)
    assert run(["status"], signed_in.deps()) == 0
    out = signed_in.output()
    assert "Call items today: 0 used" in out and "Analysis reads today:" in out


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs POSIX permissions and a non-root user")
def test_an_unwritable_folder_gives_a_plain_error_and_status_still_prints(signed_in):
    c = signed_in.connector()
    ok(c.call("find_calls", {"limit": 2}))
    os.chmod(signed_in.folder, 0o500)
    try:
        e = err(c.call("find_calls", {"limit": 1}))
        assert e["code"] == "folder_unavailable" and "folder" in e["message"]
        e2 = err(c.call("whoami"))
        assert e2["code"] == "folder_unavailable"  # every later call: plain, never "internal"
        assert run(["status"], signed_in.deps()) == 0
        out = signed_in.output()
        assert "Call items today: 2 used" in out and "folder" in out
        assert signed_in.stored() is not None  # a renewal that could not record the token kept the session
    finally:
        os.chmod(signed_in.folder, 0o700)
    assert ok(c.call("find_calls", {"limit": 1}))


def test_a_folder_replaced_by_a_file_gives_a_plain_error(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    shutil.rmtree(signed_in.folder)
    signed_in.folder.write_text("not a folder")
    e = err(c.call("find_calls", {"limit": 1}))
    assert e["code"] in ("folder_unavailable", "signed_out")
    assert e["code"] != "internal"
