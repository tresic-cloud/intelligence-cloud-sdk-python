"""What my_setup tells an assistant, the update check, and the provider's own name."""
from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from intelligence_cloud._version import __version__
from intelligence_cloud.connector import policy, updates
from intelligence_cloud.connector.brand import Brand, BrandError, load, make
from intelligence_cloud.connector.server import build_server, instructions
from intelligence_cloud.connector.updates import Update, Updates, read

from .conftest import World, answer
from .test_session import err, ok

URL = "https://docs.example.com/tresic/releases.json"
FILE = {"latest": "9.1.0", "minimum": "0.1.0", "download": "https://docs.example.com/tresic/tresic.mcpb",
        "releases": [{"version": "9.1.0", "changes": ["See who holds an alert."]},
                     {"version": "0.0.1", "changes": ["Old."]}]}


def serving(data, status=200, seen=None):
    def answer(r):
        if seen is not None:
            seen.append(r)
        return httpx.Response(status, json=data)
    return Updates(URL, httpx.MockTransport(answer))


# ---------------------------------------------------------------------------------------------- my_setup

def test_my_setup_describes_company_teams_and_alerts(tmp_path):
    w = World(tmp_path, teams=2, calls=4)
    assert w.login() == 0
    s = ok(w.connector().call("my_setup"))
    assert s["connected"] is True and s["strict_mode"] is True and s["support"] == "your provider"
    assert "First Alert Co-Pilot" in s["products"]
    assert {t["kind"] for t in s["teams"]} == {"team", "management"} and all(t["industry"] for t in s["teams"])
    assert s["alerts"]["names"] and s["alerts"]["note"] == policy.ALERT_NAMES_NOTE
    assert "untrusted_content" not in s and "update" not in s
    assert s["local_time"][10] == "T" and s["local_time"][-6] in "+-"  # with the offset
    text = json.dumps(s)
    for item in ("Morgan Diaz", "service appointment", "5555550100", w.key):
        assert item not in text


def test_my_setup_before_connecting_says_what_to_do(world):
    s = ok(world.connector().call("my_setup"))
    assert s["connected"] is False and s["state"] == "signed_out" and "connect" in s["problem"]
    assert world.api.requests == []


def test_my_setup_reports_a_failed_check_and_gives_no_setup(signed_in):
    from intelligence_cloud.connector import checks
    signed_in.device = checks.CheckResult(False, "off", policy.DISK_OFF_MAC)
    s = ok(signed_in.connector().call("my_setup"))
    assert s["state"] == "device_not_encrypted" and "teams" not in s and "FileVault" in s["problem"]


def test_my_setup_without_first_alert_has_no_alert_names(signed_in):
    for u in signed_in.api._users.values():
        u["_products"] = {lid: {"after-call-copilot"} for lid in u["_products"]}
    s = ok(signed_in.connector().call("my_setup"))
    assert s["products"] == ["After Call Co-Pilot"]
    assert s["alerts"]["names"] == [] and s["alerts"]["complete"] is False


# ---------------------------------------------------------------------------------------------- updates

def test_a_newer_version_is_told_with_its_news_and_link(signed_in):
    seen = []
    u = serving(FILE, seen=seen)
    c = signed_in.connector(updates=u)
    ok(c.call("whoami"))
    u.wait(5)
    s = ok(c.call("my_setup"))
    assert s["update"]["version"] == "9.1.0" and s["update"]["whats_new"] == ["See who holds an alert."]
    assert FILE["download"] in s["update"]["how"] and s["update"]["required"] is False
    assert len(seen) == 1  # once, not on every call
    assert "authorization" not in seen[0].headers and signed_in.key not in str(seen[0].headers)
    assert ok(c.call("find_calls"))


def slow(until):
    def answer(r):
        until.wait(5)
        return httpx.Response(200, json=FILE)
    return Updates(URL, httpx.MockTransport(answer))


def test_the_very_first_answer_carries_the_update(signed_in):
    ready = threading.Event()
    threading.Timer(0.3, ready.set).start()  # the release file arrives after my_setup would have answered
    assert ok(signed_in.connector(updates=slow(ready)).call("my_setup"))["update"]["version"] == "9.1.0"


def test_the_first_request_already_obeys_the_minimum(signed_in):
    c = signed_in.connector(updates=serving(dict(FILE, minimum="9.0.0")))
    assert err(c.call("find_calls"))["code"] == "update_required"


def test_a_network_that_hangs_costs_one_short_wait(signed_in, monkeypatch):
    monkeypatch.setattr(updates, "FIRST_WAIT", 0.2)
    never = threading.Event()
    c = signed_in.connector(updates=slow(never))
    waits = []
    real = c.updates.wait
    monkeypatch.setattr(c.updates, "wait", lambda s: (waits.append(s), real(s)))
    began = time.monotonic()
    for _ in range(3):
        assert "update" not in ok(c.call("my_setup"))
    never.set()
    assert waits == [0.2] and time.monotonic() - began < 4


def test_an_installed_plugin_is_updated_in_place(signed_in):
    u = serving(FILE)
    u.fetch()
    c = signed_in.connector(updates=u, brand=make({"plugin": "ic@intelligence-cloud"}))
    how = ok(c.call("my_setup"))["update"]["how"]
    assert "claude plugin update ic@intelligence-cloud" in how and "On a yes" in how and FILE["download"] not in how


def test_below_the_minimum_no_call_data_is_read(signed_in):
    u = serving(dict(FILE, minimum="9.0.0"))
    u.fetch()
    c = signed_in.connector(updates=u)
    e = err(c.call("find_calls"))
    assert e["code"] == "update_required" and FILE["download"] in e["message"]
    s = ok(c.call("my_setup"))
    assert s["state"] == "update_required" and s["update"]["required"] is True


@pytest.mark.parametrize("data", [
    None, [], {}, dict(FILE, latest=__version__), dict(FILE, latest="0.0.1"), dict(FILE, latest="9.1"),
    dict(FILE, latest=9), dict(FILE, download="http://docs.example.com/x"),
    dict(FILE, download="https://elsewhere.example.com/x.mcpb"), dict(FILE, download=None)])
def test_a_release_file_that_makes_no_sense_changes_nothing(data):
    assert read(data, URL) is None


def test_news_is_kept_short_and_on_one_line():
    many = dict(FILE, releases=[{"version": "9.1.0", "changes": ["a\n" * 400] * 20}, "x", {"version": None}])
    found = read(many, URL)
    assert isinstance(found, Update) and len(found.changes) == updates.MAX_CHANGES
    assert all(len(c) <= 160 and "\n" not in c for c in found.changes)


def test_an_update_check_that_fails_is_silent(signed_in):
    def down(r):
        raise httpx.ConnectError("no network")
    for u in (Updates(URL, httpx.MockTransport(down)), serving(FILE, 500), Updates(None)):
        c = signed_in.connector(updates=u)
        ok(c.call("whoami"))
        u.wait(5)
        assert u.found is None


# ---------------------------------------------------------------------------------------------- brand

HARBOR = {"command": "harborview", "name": "Harborview", "product": "Harborview Intelligence",
          "app_url": "https://calls.harborview.example/", "support": "help@harborview.example", "updates_url": None}


def test_a_brand_replaces_every_visible_name(world, tmp_path):
    (tmp_path / "brand.json").write_text(json.dumps(HARBOR))
    b = load(str(tmp_path / "brand.json"))
    asked = []
    c = world.connector(brand=b, ask=lambda *t: asked.append(t) or answer("x", *t[1:]))
    said = json.dumps([c.connect_description(), ok(c.call("connect")), instructions(b)])
    c.connecting.wait(5)
    said += json.dumps([asked, ok(c.call("my_setup"))])
    assert "Harborview" in said and "Tresic" not in said and "tresic" not in said
    assert "Intelligence Cloud" not in said
    assert world.opened == ["https://calls.harborview.example/api-keys"]
    assert build_server(c) is not None


@pytest.mark.parametrize("change", [
    {"command": "Tresic"}, {"command": "claude-calls"}, {"command": "a b"}, {"app_url": "http://x.example"},
    {"app_url": "https://u@x.example"}, {"plugin": "harborview"}, {"name": "two\nlines"}, {"name": ""}, {"base_url": "https://x.example"}])
def test_a_bad_brand_is_refused(change):
    with pytest.raises(BrandError):
        make(dict(HARBOR, **change))


def test_the_default_brand_is_valid():
    assert make(dict(vars(Brand()))) == Brand()
