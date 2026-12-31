"""Whose name the connector carries. A provider ships the connector under its own name with one small JSON file
(``ic-connector serve --brand brand.json``); without one it is Intelligence Cloud's own.

A brand changes words and links only. It can never change where the key is sent: that is the API's own host,
fixed in the code, whatever a brand file says.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

COMMAND = re.compile(r"[a-z][a-z0-9-]{1,30}")
PLUGIN = re.compile(r"[a-z][a-z0-9-]{1,30}@[a-z][a-z0-9-]{1,60}")
RESERVED = ("claude", "anthropic")


class BrandError(ValueError):
    pass


@dataclass(frozen=True)
class Brand:
    command: str = "ic"                                  # typed as /ic
    name: str = "Intelligence Cloud"                     # who the person knows the service by
    product: str = "Intelligence Cloud"                  # what their web app is called
    app_url: str = "https://app.intelligence.cloud"      # their web app: links and the API Keys page
    support: str = "your provider"                       # who helps: an address, or words
    updates_url: Optional[str] = None                    # the release notes file; None: no update check
    plugin: Optional[str] = None                         # "ic@intelligence-cloud" when installed as a plugin

    @property
    def keys_page(self) -> str:
        return self.app_url + "/api-keys"


def _https(value: str, what: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise BrandError(f"{what}: a plain https:// address")
    return value.rstrip("/")


def make(data: dict) -> Brand:
    known = {f.name for f in fields(Brand)}
    if not isinstance(data, dict) or set(data) - known:
        raise BrandError("brand: only " + ", ".join(sorted(known)))
    for k, v in data.items():
        if v is None and k in ("updates_url", "plugin"):
            continue
        if not isinstance(v, str) or not v.strip() or len(v) > 200 or any(ord(c) < 32 for c in v):
            raise BrandError(f"{k}: one line of text")
    b = Brand(**data)
    if not COMMAND.fullmatch(b.command) or b.command.startswith(RESERVED):
        raise BrandError("command: lower-case letters, digits and dashes, not starting with claude or anthropic")
    out = dict(vars(b), app_url=_https(b.app_url, "app_url"))
    if b.updates_url is not None:
        out["updates_url"] = _https(b.updates_url, "updates_url")
    if b.plugin is not None and not PLUGIN.fullmatch(b.plugin):
        raise BrandError("plugin: plugin@marketplace")
    return Brand(**out)


def load(path: Optional[str]) -> Brand:
    if not path:
        return Brand()
    try:
        return make(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        if isinstance(exc, BrandError):
            raise
        raise BrandError("The brand file could not be read.") from None
