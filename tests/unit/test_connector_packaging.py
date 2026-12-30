"""The extra stays optional: the base package imports without it, the connector says plainly what is missing,
and the version is the same everywhere."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import intelligence_cloud
from intelligence_cloud.connector import EXTRA_MISSING

ROOT = Path(__file__).resolve().parents[2]

BLOCK = "import sys\nfor m in ('mcp', 'mcp_types', 'keyring'):\n    sys.modules[m] = None\n"


def py(code: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)


def test_base_package_imports_without_the_extra():
    done = py(BLOCK + "import intelligence_cloud, intelligence_cloud.testing\n"
              "assert not any(m.startswith('intelligence_cloud.connector') for m in sys.modules)\n"
              "print(intelligence_cloud.__version__)")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "0.5.0"


def test_connector_without_the_extra_says_what_to_install():
    done = py(BLOCK + "from intelligence_cloud.connector import main\nraise SystemExit(main(['status']))")
    assert done.returncode == 2
    assert done.stderr.strip() == EXTRA_MISSING
    assert 'pip install "intelligence-cloud[connector]"' in done.stderr


def test_version_matches_pyproject():
    text = (ROOT / "pyproject.toml").read_text()
    assert re.search(r'^version = "(.+)"', text, re.M).group(1) == intelligence_cloud.__version__ == "0.5.0"
    assert 'ic-connector = "intelligence_cloud.connector:main"' in text
    assert re.search(r'^connector = \["mcp>=2\.3,<3", "keyring>=24,<26"\]', text, re.M)


def test_a_broken_mcp_install_gives_the_plain_message(tmp_path):
    """A partial install: the package is found but importing it fails. No traceback, the same message."""
    pkg = tmp_path / "mcp"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise ImportError('half installed')\n")
    done = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n"
                           "from intelligence_cloud.connector import main\nraise SystemExit(main(['status']))"
                           % str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 2
    assert done.stderr.strip() == EXTRA_MISSING and "Traceback" not in done.stderr
