"""The session guard's snapshot notices a change, on a temp folder (never the real one)."""
from __future__ import annotations

import os
import time

from .conftest import real_folders, snapshot


def test_snapshot_sees_a_new_file_a_rewrite_and_a_removal(tmp_path):
    folder = tmp_path / "ic-connector"
    assert snapshot([folder]) == {str(folder): ("absent", None)}
    folder.mkdir()
    (folder / "budget.json").write_text("{}")
    first = snapshot([folder])
    time.sleep(0.01)
    (folder / "budget.json").write_text('{"date": "x"}')
    assert snapshot([folder]) != first
    os.remove(folder / "budget.json")
    assert snapshot([folder]) == {str(folder): ("present", ())}


def test_the_guard_watches_the_account_folders_without_touching_them():
    before = {str(p): p.exists() for p in real_folders()}
    snapshot()
    assert {str(p): p.exists() for p in real_folders()} == before
