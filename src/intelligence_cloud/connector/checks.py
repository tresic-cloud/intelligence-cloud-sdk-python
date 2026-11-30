"""The two checks that run before any call data is returned. Both fail closed.

**Device check**: the disk must be encrypted. macOS: ``fdesetup status`` says FileVault is on. Windows: the
system drive's BitLocker protection, read without elevation through the shell's volume property. Anything
else (off, still encrypting, unreadable, Linux or another system) is a refusal. The command runs through
one injectable function, ``run``, so tests never touch the machine.

**Health check**: the connector does not serve a healthcare organisation. :func:`visible_industries` reads
the industry of every team the signed-in user can see, from the published location fields a user login
reads (``GET /locations``: ``vertical_name``). Any healthcare industry is a refusal; a team whose industry
cannot be read, or no team at all, is a refusal too.
"""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Sequence

from . import policy

Runner = Callable[[Sequence[str]], Optional[str]]


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    state: str      # device: on | off | unreadable | unsupported; health: ok | healthcare | unknown
    message: str    # a plain sentence for the person


# ---------------------------------------------------------------------------------------------- device

def run_command(argv: Sequence[str]) -> Optional[str]:
    """The command's standard output, or None when it cannot be run or fails. No shell; nothing logged."""
    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, timeout=policy.DEVICE_CHECK_TIMEOUT,
                              check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout or ""


# BitLocker protection values of the shell's System.Volume.BitLockerProtection property.
_BITLOCKER_ON = {"1", "6"}          # on; on and locked
_BITLOCKER_OFF = {"0", "2", "3", "4", "5"}  # unencryptable/off, off, encrypting, decrypting, suspended


def disk_encryption(platform: Optional[str] = None, run: Runner = run_command,
                    env: Optional[dict] = None) -> CheckResult:
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    if platform == "darwin":
        out = run(["/usr/bin/fdesetup", "status"])
        if out is None:
            return CheckResult(False, "unreadable", policy.DISK_UNREADABLE)
        text = out.strip().lower()
        if "filevault is on" in text and "in progress" not in text:
            return CheckResult(True, "on", "FileVault is on.")
        if "filevault is off" in text or "in progress" in text:
            return CheckResult(False, "off", policy.DISK_OFF_MAC)
        return CheckResult(False, "unreadable", policy.DISK_UNREADABLE)
    if platform in ("win32", "cygwin"):
        drive = (env.get("SystemDrive") or "C:").rstrip("\\")
        if len(drive) != 2 or not drive[0].isalpha() or drive[1] != ":":
            return CheckResult(False, "unreadable", policy.DISK_UNREADABLE)
        script = ("(New-Object -ComObject Shell.Application).NameSpace('" + drive + "\\')"
                  ".Self.ExtendedProperty('System.Volume.BitLockerProtection')")
        out = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
        value = (out or "").strip()
        if value in _BITLOCKER_ON:
            return CheckResult(True, "on", "BitLocker is on for the system drive.")
        if value in _BITLOCKER_OFF:
            return CheckResult(False, "off", policy.DISK_OFF_WINDOWS)
        return CheckResult(False, "unreadable", policy.DISK_UNREADABLE)
    return CheckResult(False, "unsupported", policy.DISK_UNSUPPORTED)


# ---------------------------------------------------------------------------------------------- health

def visible_industries(reads: Any) -> List[Optional[str]]:
    """The industry name of every team this login can see (None where the API gives none). ``reads`` is the
    connector's read-only wrapper (anything with ``visible_locations()``)."""
    out: List[Optional[str]] = []
    for loc in reads.visible_locations():
        name = loc.get("vertical_name") if isinstance(loc, dict) else None
        out.append(name.strip() if isinstance(name, str) and name.strip() else None)
    return out


def is_healthcare(industry: str) -> bool:
    low = industry.lower()
    return any(word in low for word in policy.HEALTHCARE_WORDS)


def health(industries: Sequence[Optional[str]]) -> CheckResult:
    if not industries or any(i is None for i in industries):
        return CheckResult(False, "unknown", policy.INDUSTRY_UNKNOWN)
    if any(is_healthcare(i) for i in industries if i):
        return CheckResult(False, "healthcare", policy.HEALTHCARE_REFUSAL)
    return CheckResult(True, "ok", "None of your teams is in a healthcare industry.")
