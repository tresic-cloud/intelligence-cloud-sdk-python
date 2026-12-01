"""``ic-connector``: login, logout, status, settings and serve.

``login`` works only in a real terminal and needs the password; strict mode can be turned off only there
(``login --no-strict``). ``settings --strict`` turns it back on and needs nothing. ``serve`` never prompts; it
is what an assistant starts, and it is also what runs with no arguments and no terminal.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, TextIO

import httpx

from ..client import DEFAULT_BASE_URL
from ..errors import WrongLoginError
from . import checks, industries as known, policy
from .config import home
from .errors import ConnectorError, public_error
from .guard import ReadOnlyTransport, quiet_logging
from .session import NO_TERMINAL, KeychainSession, Terminal, check_user_login, default_keyring, sign_in

ADMIN_REFUSED = ("This is an administrator login. The connector works only with your own user login (the one "
                 "you use to see your calls in the app). Nothing was stored.")


@dataclass
class Deps:
    """What the commands use; tests replace each part (no real terminal, keychain, network or machine)."""

    term: Any = None
    keyring: Any = None
    transport: Optional[httpx.BaseTransport] = None
    base_url: str = DEFAULT_BASE_URL
    folder: Optional[Path] = None
    device_check: Callable[[], checks.CheckResult] = checks.disk_encryption
    industries: Callable[[Any], List[checks.Industry]] = checks.visible_industries
    industry_table: Optional[Mapping[str, bool]] = None
    out: TextIO = field(default_factory=lambda: sys.stdout)

    def say(self, text: str) -> None:
        print(text, file=self.out)

    def connector(self, strict: Optional[bool] = None):
        from .core import Connector
        return Connector(folder=self.folder, keyring=self._keyring(), transport=self.transport,
                         base_url=self.base_url, strict=strict, device_check=self.device_check,
                         industries=self.industries, industry_table=self.industry_table)

    def table(self) -> Mapping[str, bool]:
        return known.KNOWN_INDUSTRIES if self.industry_table is None else self.industry_table

    def keychain(self, transport: Optional[ReadOnlyTransport] = None) -> KeychainSession:
        return KeychainSession(self._keyring(), self._folder() / "session.lock",
                               transport or ReadOnlyTransport(self.base_url, self.transport), self.base_url)

    def _keyring(self) -> Any:
        if self.keyring is None:
            self.keyring = default_keyring()
        return self.keyring

    def _folder(self) -> Path:
        if self.folder is None:
            self.folder = home()
        return self.folder

    def _term(self) -> Any:
        if self.term is None:
            self.term = Terminal()
        return self.term


def cmd_login(d: Deps, strict: bool = True) -> int:
    term = d._term()
    if not term.interactive():
        d.say(NO_TERMINAL)
        return 2
    from .core import Session
    transport = ReadOnlyTransport(d.base_url, d.transport)
    try:
        signed = sign_in(term, transport, d.base_url)
        reads, me, mem = check_user_login(signed.tokens, transport, d.base_url)
    except WrongLoginError:
        d.say(ADMIN_REFUSED)
        return 1
    except ConnectorError as exc:
        d.say(exc.message)
        return 1
    except Exception as exc:  # noqa: BLE001
        d.say(public_error(exc).message)
        return 1
    device = d.device_check()
    try:
        health = checks.health(d.industries(reads), d.table())
    except Exception:  # noqa: BLE001 - fails closed
        health = checks.CheckResult(False, "unknown", policy.INDUSTRY_UNKNOWN)
    if not health.ok:
        d.say(health.message)
        d.say("Nothing was stored: you are not signed in.")
        return 1
    folder = d._folder()
    # The marker changes before the new entry is saved, and again after: a running connector drops the previous
    # person's identity, health result and budget owner whichever moment it looks.
    Session(folder).new()
    try:
        d.keychain(transport).save(mem.get(), strict=strict)
    except Exception as exc:  # noqa: BLE001
        d.say(public_error(exc).message)
        return 1
    Session(folder).new()
    d.say(f"Signed in as {me.name or 'you'}{f' ({me.email})' if me.email else ''}.")
    d.say(f"Teams: {', '.join(t.name for t in me.teams) or 'none'}.")
    d.say(f"Health check: {health.message}")
    d.say(f"Device check: {device.message}" if device.ok else f"Device check: not passed. {device.message}")
    if signed.used_code:
        d.say(policy.CODE_SESSION_NOTE)
    d.say("Strict mode is on: no transcripts or recordings." if strict
          else "Strict mode is off for this sign-in: transcripts (one call per request) and recording links are "
               f"available, each costing {policy.TRANSCRIPT_COST} call items. Restart your assistant to apply. "
               "`ic-connector settings --strict` turns it back on.")
    return 0


def cmd_logout(d: Deps) -> int:
    from .core import Session
    folder = d._folder()
    Session(folder).clear()  # first, so a running connector drops what it holds for this sign-in
    if not d.keychain().forget():
        d.say("The OS keychain did not let the connector delete the session. Delete the "
              f"'{policy.KEYRING_SERVICE}' entry in your keychain by hand.")
        return 1
    d.say("Signed out on this computer. Your other sessions, such as the web app, are not affected.")
    return 0


def cmd_status(d: Deps) -> int:
    s = d.connector().status()
    d.say(f"Strict mode: {'on' if s['strict'] else 'off'}")
    if s.get("signed_in"):
        who = s.get("name") or "you"
        email = s.get("email")
        d.say(f"Signed in as: {who}" + (f" ({email})" if email else ""))
    else:
        d.say(f"Signed in: no. {s.get('problem') or policy.SIGNED_OUT}")
    for key, label in (("content", "Call items today"), ("aggregate", "Summary requests today"),
                       ("analysis", "Analysis reads today"), ("scanned", "Rows read for analysis today"),
                       ("facts", "Call fact rows today")):
        b = (s.get("budget") or {}).get(key)
        if b and "problem" in b:
            d.say(f"{label}: unavailable. {b['problem']}")
        elif b:
            d.say(f"{label}: {b['used']} used, {b['left']} left of {b['limit']}")
    dev = s["device"]
    d.say(f"Device check: {'passed. ' if dev['ok'] else 'not passed. '}{dev['message']}")
    h = s.get("health")
    if h:
        d.say(f"Health check: {'passed. ' if h['ok'] else 'not passed. '}{h['message']}")
    elif s.get("signed_in") is False:
        d.say("Health check: runs once you are signed in.")
    return 0


def cmd_settings(d: Deps, strict: Optional[bool]) -> int:
    keychain = d.keychain()
    if strict:
        if keychain.tighten():
            d.say("Strict mode on: transcripts and recording links are not available from the next request.")
        else:
            d.say("Strict mode is on (you are not signed in).")
        return 0
    d.say(f"Strict mode: {'on' if keychain.strict() else 'off'}. Turning it off needs a new sign-in in a terminal "
          "window: `ic-connector login --no-strict`.")
    return 0


def cmd_serve(d: Deps) -> int:
    import anyio

    from .server import serve_stdio
    quiet_logging()
    anyio.run(serve_stdio, d.connector())
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ic-connector", description=(
        "A read-only connector that gives an AI assistant your own Intelligence Cloud calls, alerts and tasks."))
    sub = p.add_subparsers(dest="command")
    lg = sub.add_parser("login", help="sign in (in a terminal window)")
    lg.add_argument("--no-strict", dest="no_strict", action="store_true",
                    help="allow transcripts and recording links for this sign-in")
    sub.add_parser("logout", help="forget the session on this computer")
    sub.add_parser("status", help="who is signed in, strict mode, today's budget, device and health checks")
    s = sub.add_parser("settings", help="show strict mode, or turn it back on")
    s.add_argument("--strict", dest="strict", action="store_true", default=None,
                   help="no transcripts or recordings (the default)")
    sub.add_parser("serve", help="run the assistant connector over stdio (what an assistant starts)")
    return p


def run(argv: Optional[List[str]] = None, deps: Optional[Deps] = None) -> int:
    d = deps or Deps()
    args = parser().parse_args(argv)
    command = args.command
    if command is None:
        if sys.stdin is not None and sys.stdin.isatty():
            parser().print_help(d.out)
            return 0
        command = "serve"
    if command == "login":
        return cmd_login(d, strict=not args.no_strict)
    if command == "logout":
        return cmd_logout(d)
    if command == "status":
        return cmd_status(d)
    if command == "settings":
        return cmd_settings(d, args.strict)
    return cmd_serve(d)
