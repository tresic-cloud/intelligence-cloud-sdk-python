"""The two checks that run before any call data is returned. Both fail closed.

**Device check**: the disk must be encrypted. macOS: ``fdesetup status`` says FileVault is on. Windows: the
system drive's BitLocker protection, read without elevation through the shell's volume property. Anything
else (off, still encrypting, unreadable, Linux or another system) is a refusal. The command runs through
one injectable function, ``run``, so tests never touch the machine.

**Health check**: the connector does not serve a healthcare organisation. :func:`visible_industries` reads
the industry of every team the signed-in user can see, from the published location fields a user login
reads (``GET /locations``: ``vertical_id``, ``vertical_name``), and decides on the id against the table in
:mod:`.industries`. A healthcare id is a refusal; an id that is missing or not in the table is a refusal; a
name that reads as healthcare is a refusal too. It sees the industries of the person's own teams only, not
the whole company.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from . import policy
from .window import powershell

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
        lines = [ln.strip().lower() for ln in out.strip().splitlines() if ln.strip()]
        text = " ".join(lines)
        on, off = "filevault is on" in text, "filevault is off" in text
        unfinished = any(w in text for w in ("in progress", "deferred", "restart", "pending"))
        if on and not off and not unfinished and lines == ["filevault is on."]:
            return CheckResult(True, "on", "FileVault is on.")
        if (off and not on) or (on and not off and unfinished):
            return CheckResult(False, "off", policy.DISK_OFF_MAC)
        return CheckResult(False, "unreadable", policy.DISK_UNREADABLE)
    if platform in ("win32", "cygwin"):
        drive = (env.get("SystemDrive") or "C:").rstrip("\\")
        if len(drive) != 2 or not drive[0].isalpha() or drive[1] != ":":
            return CheckResult(False, "unreadable", policy.DISK_UNREADABLE)
        script = ("(New-Object -ComObject Shell.Application).NameSpace('" + drive + "\\')"
                  ".Self.ExtendedProperty('System.Volume.BitLockerProtection')")
        out = run([powershell(), "-NoProfile", "-NonInteractive", "-Command", script])
        value = (out or "").strip()
        if value in _BITLOCKER_ON:
            return CheckResult(True, "on", "BitLocker is on for the system drive.")
        if value in _BITLOCKER_OFF:
            return CheckResult(False, "off", policy.DISK_OFF_WINDOWS)
        return CheckResult(False, "unreadable", policy.DISK_UNREADABLE)
    return CheckResult(False, "unsupported", policy.DISK_UNSUPPORTED)


# ---------------------------------------------------------------------------------------------- health

Industry = Tuple[Optional[str], Optional[str]]  # (vertical_id, vertical_name)


def visible_industries(reads: Any) -> List[Industry]:
    """``(vertical_id, vertical_name)`` of every team this login can see (None where the API gives none).
    ``reads`` is the connector's read-only wrapper (anything with ``visible_locations()``)."""
    out: List[Industry] = []
    for loc in reads.visible_locations():
        loc = loc if isinstance(loc, dict) else {}
        vid, name = loc.get("vertical_id"), loc.get("vertical_name")
        out.append((vid.strip().lower() if isinstance(vid, str) and vid.strip() else None,
                    name.strip() if isinstance(name, str) and name.strip() else None))
    return out


# The name is only ever an extra reason to refuse; the industry id decides. A wrong refusal locks out a
# legitimate customer while a miss is still caught by the id table, so these rules stay narrow: when in doubt,
# a name does not refuse.
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_HEALTH_EXACT = {
    "healthcare", "medical", "médical", "medicine", "telemedicine", "clinic", "clinics", "clinical", "dental",
    "dentist", "dentists", "dentistry", "orthodontic", "orthodontics", "orthodontist", "orthodontists", "hospital",
    "hospitals", "hospice", "physician", "physicians", "doctor", "doctors", "outpatient", "inpatient",
    "pharmacy", "pharmacies", "pharmacist", "pharmacists", "physiotherapy", "psychotherapy", "chemotherapy",
    "chiropractic", "chiropractor", "chiropractors", "optometry", "optometrist", "optometrists", "nursing",
    "dialysis", "laboratory", "laboratories", "medspa", "santé", "salud", "gesundheit", "hipaa",
    "cardiology", "dermatology", "oncology", "neurology", "radiology", "ophthalmology", "gastroenterology",
    "urology", "nephrology", "endocrinology", "rheumatology", "pulmonology", "hematology", "gynecology",
    "audiology", "pathology", "anesthesiology", "otolaryngology", "obstetrics", "podiatry", "psychiatry",
    "pediatrics", "paediatrics", "orthopedics", "orthopaedics", "geriatrics",
}
# words that make an adjacent "health" or "therapy" not healthcare ("Health & Fitness Clubs", "Health Insurance")
_HEALTH_NOT_NEXT = {"fitness", "club", "clubs", "food", "foods", "insurance", "insurer", "insurers", "gym", "gyms"}
_THERAPY_KINDS = {"physical", "occupational", "speech", "respiratory", "behavioral", "behavioural", "mental"}
_REHAB = {"rehab", "rehabilitation"}


def is_healthcare(industry: str) -> bool:
    """True when an industry name reads as healthcare. Only ever an extra reason to refuse (see above)."""
    words = [w.lower() for w in _WORD.findall(industry or "")]
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else ""
        prev = words[i - 1] if i > 0 else ""
        if w in _HEALTH_EXACT:
            return True
        if w.endswith("health") and nxt not in _HEALTH_NOT_NEXT:   # health, telehealth, ehealth, mhealth
            return True
        if w in ("therapy", "therapist", "therapists") and prev in _THERAPY_KINDS:
            return True
        if w == "med" and nxt == "spa":
            return True
        if w in ("urgent", "primary") and nxt == "care":
            return True
        if w in _REHAB and (prev.endswith("health") or prev in _HEALTH_EXACT or prev in _THERAPY_KINDS
                            or nxt.endswith("health") or nxt in _HEALTH_EXACT or nxt in ("center", "centers",
                                                                                          "clinic", "clinics")):
            return True
    return False


def _flag(value: Any) -> Optional[bool]:
    """A table value: an Industry (key, healthcare) or a plain bool."""
    if isinstance(value, bool):
        return value
    flag = getattr(value, "healthcare", None)
    return flag if isinstance(flag, bool) else None


def health(industries: Sequence[Industry], table: Mapping[str, Any]) -> CheckResult:
    """Refuse when any team is healthcare (by id, or by name as an extra reason) or its industry id is not in
    ``table``; and when there is no team at all."""
    if not industries:
        return CheckResult(False, "unknown", policy.INDUSTRY_UNKNOWN)
    known = {str(k).lower(): _flag(v) for k, v in table.items()}
    unknown = False
    for vid, name in industries:
        vid = vid.strip().lower() if isinstance(vid, str) and vid.strip() else None
        if (vid is not None and known.get(vid) is True) or (name is not None and is_healthcare(name)):
            return CheckResult(False, "healthcare", policy.HEALTHCARE_REFUSAL)
        if vid is None or known.get(vid) is not False:
            unknown = True
    if unknown:
        return CheckResult(False, "unknown", policy.INDUSTRY_UNKNOWN)
    return CheckResult(True, "ok", "None of your teams is in a healthcare industry.")
