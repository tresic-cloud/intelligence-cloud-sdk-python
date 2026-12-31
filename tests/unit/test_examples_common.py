"""examples/_common.py: the examples read the person's own API key (IC_USER_API_KEY) for conversation
data, the admin key (IC_API_KEY) for administration, and fall back to the deprecated email and password."""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

from intelligence_cloud.testing import FakeAPI

ADMIN_KEY = FakeAPI().new_api_key()
USER_KEY = FakeAPI().new_api_key()
NAMES = ("IC_API_KEY", "IC_USER_API_KEY", "IC_ADMIN_EMAIL", "IC_ADMIN_PASSWORD", "IC_USER_EMAIL",
         "IC_USER_PASSWORD", "IC_DATA_EMAIL", "IC_DATA_PASSWORD")


@pytest.fixture
def common(monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    path = pathlib.Path(__file__).resolve().parents[2] / "examples" / "_common.py"
    spec = importlib.util.spec_from_file_location("examples_common", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_user_examples_use_the_persons_own_key(common, monkeypatch):
    monkeypatch.setenv("IC_USER_API_KEY", USER_KEY)
    monkeypatch.setenv("IC_USER_EMAIL", "sam@example.com")
    monkeypatch.setenv("IC_USER_PASSWORD", "pw")
    assert common.client_from_env("user").auth_method == "api_key"  # the key wins over the password


def test_user_examples_never_take_the_admin_key(common, monkeypatch):
    monkeypatch.setenv("IC_API_KEY", ADMIN_KEY)
    with pytest.raises(SystemExit, match="IC_USER_API_KEY"):
        common.client_from_env("user")


def test_user_examples_fall_back_to_the_deprecated_password(common, monkeypatch):
    monkeypatch.setenv("IC_DATA_EMAIL", "sam@example.com")
    monkeypatch.setenv("IC_DATA_PASSWORD", "pw")
    assert common.client_from_env("user").auth_method == "password"


def test_admin_examples_use_the_admin_key(common, monkeypatch):
    monkeypatch.setenv("IC_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("IC_USER_API_KEY", USER_KEY)
    assert common.client_from_env("admin")._api_key == ADMIN_KEY


def test_any_takes_a_key_before_a_password(common, monkeypatch):
    monkeypatch.setenv("IC_ADMIN_EMAIL", "pat@example.com")
    monkeypatch.setenv("IC_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("IC_USER_API_KEY", USER_KEY)
    assert common.client_from_env("any")._api_key == USER_KEY
    monkeypatch.setenv("IC_API_KEY", ADMIN_KEY)
    assert common.client_from_env("any")._api_key == ADMIN_KEY


def test_nothing_set_names_every_choice(common):
    with pytest.raises(SystemExit) as e:
        common.client_from_env("any")
    text = str(e.value)
    for name in ("IC_API_KEY", "IC_USER_API_KEY", "IC_ADMIN_EMAIL", "IC_USER_PASSWORD"):
        assert name in text
