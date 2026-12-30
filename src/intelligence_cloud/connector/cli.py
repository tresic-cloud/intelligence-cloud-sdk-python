"""``ic-connector``: connect, disconnect, status, settings and serve.

Most people never type any of these: the assistant's ``connect`` tool opens the same key window. ``connect`` here
asks at a hidden prompt in a terminal, or in the window with no terminal. Strict mode can be turned off only by
``connect --no-strict`` in a terminal, with the key; ``settings --strict`` turns it back on and needs nothing.
``serve`` never prompts by itself; it is what an assistant starts.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, TextIO

import httpx

from ..client import DEFAULT_BASE_URL
from . import checks, policy, window
from .brand import Brand, BrandError, load
from .config import home
from .errors import public_error
from .guard import quiet_logging
from .session import default_keyring

KEY_ON_LINE = ("Refused: a key is never taken on the command line. Treat the one you typed as exposed (it may be in your "
               "shell history): revoke it at {page} and create a new one, then run: ic-connector connect")


def has_terminal() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


@dataclass
class Deps:
    """What the commands use; tests replace each part (no real terminal, window, keychain, network or machine)."""

    keyring: Any = None
    transport: Optional[httpx.BaseTransport] = None
    base_url: str = DEFAULT_BASE_URL
    folder: Optional[Path] = None
    device_check: Callable[[], checks.CheckResult] = checks.disk_encryption
    industries: Callable[[Any], List[checks.Industry]] = checks.visible_industries
    industry_table: Optional[Mapping[str, bool]] = None
    terminal: Callable[[], bool] = has_terminal
    ask_terminal: Callable[[str], str] = window.ask_in_terminal
    ask_window: Callable[[str, str], str] = window.ask_in_window
    open_page: Callable[[str], None] = window.open_page
    clear_clipboard: Callable[[str], None] = window.clear_clipboard
    updates: Any = None
    brand: Brand = field(default_factory=Brand)
    out: TextIO = field(default_factory=lambda: sys.stdout)

    def say(self, text: str) -> None:
        print(text, file=self.out)

    def connector(self):
        from .core import Connector
        if self.folder is None:
            self.folder = home()
        if self.keyring is None:
            self.keyring = default_keyring()
        return Connector(folder=self.folder, keyring=self.keyring, transport=self.transport, base_url=self.base_url,
                         device_check=self.device_check, industries=self.industries,
                         industry_table=self.industry_table, brand=self.brand, updates=self.updates,
                         ask=self.ask_window, open_page=self.open_page, clear_clipboard=self.clear_clipboard)


def cmd_connect(d: Deps, strict: bool = True) -> int:
    from .connect import steps
    terminal = d.terminal()
    if not strict and not terminal:
        d.say("Turning strict mode off needs a terminal window: ic-connector connect --no-strict")
        return 2
    c = d.connector()
    device = c.device()
    if not device.ok:
        d.say(device.message)
        return 1
    try:
        d.open_page(d.brand.keys_page)
        if terminal:
            d.say(f"Create a key at {d.brand.keys_page} (Full access, 90 days).")
            key = d.ask_terminal("Paste the key (hidden): ")
        else:
            key = d.ask_window(f"Connect {d.brand.name}", steps(d.brand))
        me = c.connecting.connect(key, strict=strict)
    except Exception as exc:  # noqa: BLE001
        d.say(public_error(exc).message)
        return 1
    d.say(f"Connected as {me.name or 'you'}{f' ({me.email})' if me.email else ''}.")
    d.say(f"Teams: {', '.join(t.name for t in me.teams) or 'none'}.")
    d.say("Strict mode is on: no transcripts or recordings." if strict
          else "Strict mode is off for this key: transcripts (one call per request) and recording links are "
               f"available, each costing {policy.TRANSCRIPT_COST} call items. Restart your assistant to apply. "
               "`ic-connector settings --strict` turns it back on.")
    return 0


def cmd_disconnect(d: Deps) -> int:
    c = d.connector()
    if not c.keychain.forget():
        d.say("The keychain did not let the connector delete the key. Delete the "
              f"'{policy.KEYRING_SERVICE}' entry in your keychain by hand.")
        return 1
    d.say(f"Disconnected: the key was deleted from this computer. It still works until you revoke it: {d.brand.keys_page}")
    return 0


def cmd_status(d: Deps) -> int:
    s = d.connector().status()
    d.say(f"Strict mode: {'on' if s['strict'] else 'off'}")
    if s.get("signed_in"):
        who, email = s.get("name") or "you", s.get("email")
        d.say(f"Connected as: {who}" + (f" ({email})" if email else ""))
        if s.get("key_until"):
            d.say(f"Key lasts until: {s['key_until']} at the latest")
    else:
        d.say(f"Connected: no. {s.get('problem') or policy.SIGNED_OUT}")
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
        d.say("Health check: runs once you are connected.")
    return 0


def cmd_settings(d: Deps, strict: Optional[bool]) -> int:
    keychain = d.connector().keychain
    if strict:
        try:
            tightened = keychain.tighten()
        except Exception as exc:  # noqa: BLE001
            d.say(public_error(exc).message)
            return 1
        d.say("Strict mode on: transcripts and recording links are not available from the next request." if tightened
              else "Strict mode is on (you are not connected).")
        return 0
    d.say(f"Strict mode: {'on' if keychain.strict() else 'off'}. Turning it off needs your key again, in a terminal "
          "window: `ic-connector connect --no-strict`.")
    return 0


def cmd_serve(d: Deps) -> int:
    import anyio

    from .server import serve_stdio
    quiet_logging()
    anyio.run(serve_stdio, d.connector())
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ic-connector", description=(
        "A read-only connector that gives an AI assistant your own calls, alerts and tasks."))
    p.add_argument("--brand", help="a brand file: the name and links your provider uses")
    sub = p.add_subparsers(dest="command")
    c = sub.add_parser("connect", help="connect with your own API key (pasted at a hidden prompt); again to replace it")
    c.add_argument("--no-strict", dest="no_strict", action="store_true",
                   help="allow transcripts and recording links with this key")
    sub.add_parser("disconnect", help="delete the key from this computer")
    sub.add_parser("status", help="who is connected, strict mode, today's budget, device and health checks")
    s = sub.add_parser("settings", help="show strict mode, or turn it back on")
    s.add_argument("--strict", dest="strict", action="store_true", default=None,
                   help="no transcripts or recordings (the default)")
    sub.add_parser("serve", help="run the connector over stdio (what an assistant starts)")
    return p


def run(argv: Optional[List[str]] = None, deps: Optional[Deps] = None) -> int:
    d = deps or Deps()
    argv = list(sys.argv[1:] if argv is None else argv)
    if any("icl_" in a for a in argv):  # before argparse, whose own error would print it back
        d.say(KEY_ON_LINE.format(page=d.brand.keys_page))
        return 2
    args = parser().parse_args(argv)
    if args.brand:
        try:
            d.brand = load(args.brand)
        except BrandError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    command = args.command
    if command is None:
        if d.terminal():
            parser().print_help(d.out)
            return 0
        command = "serve"
    if command == "connect":
        return cmd_connect(d, strict=not args.no_strict)
    if command == "disconnect":
        return cmd_disconnect(d)
    if command == "status":
        return cmd_status(d)
    if command == "settings":
        return cmd_settings(d, args.strict)
    return cmd_serve(d)
