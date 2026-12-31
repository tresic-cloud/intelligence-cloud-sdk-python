"""The connector without the protocol: one :meth:`Connector.call` that applies every guardrail to every tool.

Order for each call: the tool must be registered and allowed in the current strict mode; its arguments are
checked; the device check; a stored key; whose key it is (a user's); the version is still allowed to read; the health check; the daily
budget is *reserved* (the most the call could cost, atomically, before it runs); the tool runs against the
read-only wrapper; the unused part of the reservation is refunded (all of it on failure); the result is
projected onto the tool's field list and, when it carries call text, marked untrusted. Any exception becomes
a status, a stable code and a plain sentence.

Two things work without a key: ``connect``, which opens a window for one, and ``my_setup``, which says what is
missing. Neither returns call data without passing the checks above.

Strict mode comes from the keychain entry written when the key was connected. The tools registered at start follow
it; if the person tightens it while the server runs (``ic-connector settings --strict``), the transcript tools are
refused from the next call on. Relaxing it needs the key again, in a terminal, and a restart.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx

from ..client import DEFAULT_BASE_URL
from ..errors import AuthError
from . import budget as budgets
from . import checks, industries as known, policy
from . import updates as releases, window
from .brand import Brand
from .config import home
from .connect import Connecting
from .errors import ConnectorError, SignedOut, public_error
from .guard import ReadOnlyTransport, quiet_logging
from .reads import ReadOnlyConversations
from .session import KeychainKey, default_keyring, key_client
from .tools.common import check_args
from .tools.registry import ANALYSIS, CONTENT, Allowance, ToolSpec, by_name, project, tools_for


def check_no_args(arguments: Any) -> None:
    if arguments:
        raise ConnectorError("invalid_argument", "This tool takes no arguments. A key is never passed to it.", 400)


CONNECT = "connect"
SETUP = "my_setup"


class Connector:
    def __init__(self, *, folder: Optional[Path] = None, keyring: Any = None,
                 transport: Optional[httpx.BaseTransport] = None, base_url: str = DEFAULT_BASE_URL,
                 strict: Optional[bool] = None,
                 device_check: Callable[[], checks.CheckResult] = checks.disk_encryption,
                 industries: Callable[[Any], List[checks.Industry]] = checks.visible_industries,
                 industry_table: Optional[Mapping[str, bool]] = None,
                 clock: Callable[[], datetime] = datetime.now,
                 monotonic: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time,
                 client_options: Optional[Dict[str, Any]] = None, brand: Optional[Brand] = None,
                 updates: Optional[releases.Updates] = None,
                 ask: Callable[[str, str, bool], str] = window.ask_in_window,
                 open_page: Callable[[str], None] = window.open_page,
                 clear_clipboard: Callable[[str], None] = window.clear_clipboard):
        quiet_logging()
        self.folder = folder or home()
        self.base_url = base_url
        self.transport = ReadOnlyTransport(base_url, transport)
        self.brand = brand or Brand()
        self.keychain = KeychainKey(keyring if keyring is not None else default_keyring(),
                                    self.folder / "session.lock")
        # Tests may force strict mode on or off; shipped code reads it from the keychain entry only.
        self.strict = self.keychain.strict() if strict is None else bool(strict)
        self._strict_forced = strict is not None
        self.tools = tools_for(self.strict)
        self._by_name = by_name(self.tools)
        self.budget = budgets.Budget(self.folder, clock)
        self._device_check = device_check
        self._industries = industries
        self._table = dict(known.KNOWN_INDUSTRIES if industry_table is None else industry_table)
        self._monotonic = monotonic
        self._wall = wall
        self._client_options = dict({"app_url": self.brand.app_url}, **(client_options or {}))
        self.updates = updates if updates is not None else releases.Updates(self.brand.updates_url)
        self.connecting = Connecting(self.brand, self.keychain, self.transport, base_url, self._table, industries,
                                     self.folder, ask, open_page, clear_clipboard)
        self._lock = threading.RLock()
        self._device: Optional[checks.CheckResult] = None
        self._reset()

    # ------------------------------------------------------------------ state for one key
    def _reset(self) -> None:
        self._key: Optional[str] = None
        self._reads: Optional[ReadOnlyConversations] = None
        self._me: Optional[Any] = None
        self._health: Optional[checks.CheckResult] = None
        self._health_at = 0.0
        self._health_wall = 0.0

    def _signed_in(self) -> ReadOnlyConversations:
        with self._lock:
            try:
                key = self.keychain.key()  # read every time: a disconnect or a new key counts from the next call
            except ConnectorError:
                self._reset()
                raise
            if key != self._key:
                self._reset()
                self._key = key
            if self._reads is None:
                self._reads = ReadOnlyConversations(key_client(key, self.transport, self.base_url,
                                                               **self._client_options))
            return self._reads

    def current_tools(self) -> List[ToolSpec]:
        """The tools allowed now: those registered at start, less the non-strict ones once strict is on."""
        if self.strict or self._strict_forced or not self.keychain.strict():
            return list(self.tools)
        return [t for t in self.tools if t.strict]

    def device(self) -> checks.CheckResult:
        """The device check, cached for this process once it passes (a refusal is checked again next time)."""
        with self._lock:
            if self._device is not None and self._device.ok:
                return self._device
            self._device = self._device_check()
            return self._device

    def me(self, reads: ReadOnlyConversations) -> Any:
        with self._lock:
            if self._me is None:
                self._me = reads.me()
            return self._me

    def health(self, reads: ReadOnlyConversations) -> checks.CheckResult:
        """Checked at start and again once ``HEALTH_RECHECK_SECONDS`` have passed on either clock: the
        monotonic clock (which stops while a computer sleeps) or the wall clock; a wall clock that went
        backwards also forces a check. A refusal is checked again at the next call."""
        with self._lock:
            mono, wall = self._monotonic(), self._wall()
            limit = policy.HEALTH_RECHECK_SECONDS
            fresh = (mono - self._health_at < limit and 0 <= wall - self._health_wall < limit)
            if self._health is not None and self._health.ok and fresh:
                return self._health
            self._health = checks.health(self._industries(reads), self._table)
            self._health_at, self._health_wall = self._monotonic(), self._wall()
            return self._health

    def _allowed_version(self) -> None:
        found = self.updates.found
        if found is not None and found.required:
            raise ConnectorError("update_required", f"{self.brand.name} has changed and this version can no longer read "
                                 f"it safely. Update it first. {self._how_to_update(found)}", 426)

    def _gate(self) -> Tuple[ReadOnlyConversations, Any]:
        dev = self.device()
        if not dev.ok:
            code = "device_not_encrypted" if dev.state == "off" else "device_unverified"
            raise ConnectorError(code, dev.message, 403)
        self._allowed_version()
        reads = self._signed_in()
        me = self.me(reads)
        h = self.health(reads)
        if not h.ok:
            raise ConnectorError("healthcare" if h.state == "healthcare" else "industry_unknown", h.message, 403)
        return reads, me

    # ------------------------------------------------------------------ the one entry point
    def call(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], bool]:
        """(result, is_error). Never raises."""
        self.updates.check()
        self.updates.first()
        try:
            if name == CONNECT:
                check_no_args(arguments)
                return self._connect(), False
            if name == SETUP:
                check_no_args(arguments)
                return self._setup(), False
            return self._call(name, arguments), False
        except BaseException as exc:  # noqa: BLE001 - every failure becomes a plain error
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            self._forget_identity(exc)
            return public_error(exc).to_dict(), True

    # ------------------------------------------------------------------ the two that work before connecting
    def connect_description(self) -> str:
        return (f"Connect to {self.brand.name}, or replace a key that expired: opens the person's API Keys page and a "
                "private window on this computer where they paste their key. Returns at once; the key never comes back to the "
                "assistant. Tell the person to finish in the window and say when they are done, then call my_setup.")

    def _connect(self) -> Dict[str, Any]:
        dev = self.device()
        if not dev.ok:  # say so before the person makes a key they could not use here
            raise ConnectorError("device_not_encrypted" if dev.state == "off" else "device_unverified", dev.message, 403)
        opened = self.connecting.start()
        return {"state": "waiting", "keys_page": self.brand.keys_page,
                "message": ("A window is open on this computer for the key, and the API Keys page opened in the browser. "
                            "Ask the person to follow the windows (a short notice to accept the first time, the key, then a check that it is their account) and say when they are done."
                            if opened else "The window is already open. It may be behind another window.")}

    def _setup(self) -> Dict[str, Any]:
        """The connection and, when everything passes, the setup itself. A problem is part of the answer here."""
        head: Dict[str, Any] = {"connected": False}
        attempt = self.connecting.last
        if attempt.state == "waiting":
            return {"connected": False, "state": "waiting", "problem": "A window for connecting is still open. Ask the "
                    "person to finish there, then call my_setup again.", "support": self.brand.support}
        try:
            out = self._call(SETUP, {})
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            self._forget_identity(exc)
            problem = public_error(exc)
            head.update(state=problem.code, problem=problem.message)
            if attempt.state == "failed":
                head["last_attempt"] = attempt.message
            head["support"] = self.brand.support
            head.update(self._update_note())
            return head
        head = {"connected": True, "strict_mode": self.keychain.strict()}
        if attempt.state == "failed":
            head["last_attempt"] = attempt.message
        head.update(self._key_note())
        head.update(self._update_note())
        return {**head, **out, "support": self.brand.support}

    def _key_note(self) -> Dict[str, Any]:
        found = self.keychain.expiry()
        if found is None:
            return {}
        day, left = found
        note: Dict[str, Any] = {"lasts_until_at_most": day.isoformat()}
        if left <= policy.KEY_WARN_DAYS:
            note["reminder"] = ("This key stops working soon. Offer to connect a new one now (the connect tool); it takes "
                                f"a minute. The old one can then be revoked at {self.brand.keys_page}")
        return {"key": note}

    def _update_note(self) -> Dict[str, Any]:
        found = self.updates.found
        if found is None:
            return {}
        return {"update": {"version": found.latest, "required": found.required, "whats_new": found.changes,
                           "how": self._how_to_update(found) + " Their key stays connected."}}

    def _how_to_update(self, found: releases.Update) -> str:
        if self.brand.plugin is None:
            return (f"The person downloads the new file from {found.download} , opens it and chooses Install.")
        market = self.brand.plugin.split("@")[1]
        return (f"Offer to install it. On a yes, run `claude plugin marketplace update {market}` and then `claude plugin "
                f"update {self.brand.plugin}`, and ask the person to type /reload-plugins.")

    def _forget_identity(self, exc: BaseException) -> None:
        if isinstance(exc, (AuthError, SignedOut)):
            with self._lock:
                self._reads = None
                self._me = None
                self._health = None

    def _call(self, name: str, arguments: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        spec: Optional[ToolSpec] = None
        if isinstance(name, str):
            spec = by_name(self.current_tools()).get(name)
        if spec is None:
            raise ConnectorError("unknown_tool", "There is no such tool in this connector.", 404)
        args = check_args(spec, arguments if isinstance(arguments, dict) else {})
        reads, me = self._gate()
        uid = me.user_id
        if spec.kind == ANALYSIS:
            return self._analysis(spec, args, reads, uid)
        if spec.kind == CONTENT:
            kind, cost = budgets.CONTENT, spec.cost
            most = max(1, spec.most(args)) * cost
        else:
            kind, cost, most = budgets.AGGREGATE, 1, 1
        reservation = self.budget.reserve(uid, kind, most, need=cost)
        try:
            out = spec.run(reads, args, Allowance(items=reservation.amount // cost))
        except BaseException:
            self.budget.refund(reservation)
            raise
        spent = min(reservation.amount, out.items * cost if spec.kind == CONTENT else 1)
        usage = self.budget.refund(reservation, reservation.amount - spent)
        data = project(out.data, spec.fields)
        result: Dict[str, Any] = {}
        if out.content:
            result[policy.UNTRUSTED_FIELD] = True
            result["notice"] = policy.UNTRUSTED_NOTICE
        result.update(data)
        result["budget_left_today"] = {"kind": "call items" if spec.kind == CONTENT else "summary requests",
                                       "left": usage.left, "limit": usage.limit}
        return result

    def _analysis(self, spec: ToolSpec, args: Dict[str, Any], reads: ReadOnlyConversations,
                  uid: str) -> Dict[str, Any]:
        """Analysis tools: what ``spec.charges`` plans (service reads, rows read, fact rows), each reserved before
        the tool runs and settled by what it used; a failed call is charged what it read."""
        wanted = spec.charges(args, reads) if spec.charges else {budgets.ANALYSIS: (1, 1)}
        held: Dict[str, budgets.Reservation] = {}
        allowance: Optional[Allowance] = None
        try:
            for kind, (most, need) in wanted.items():
                if most > 0 or need > 0:
                    held[kind] = self.budget.reserve(uid, kind, most, need=need)
            allowance = Allowance(items=0, budget={k: r.amount for k, r in held.items()})
            out = spec.run(reads, args, allowance)
        except BaseException:
            # a failed call is charged what it actually read (and nothing else)
            read = allowance.meter if allowance is not None else {}
            for kind, r in held.items():
                self._settle(uid, r, read.get(kind, 0))
            raise
        used = dict(out.used)
        left: Dict[str, Any] = {}
        for kind, r in held.items():
            u = self._settle(uid, r, max(0, used.get(kind, 0)))
            left[kind] = {"left": u.left, "limit": u.limit}
        data = project(out.data, spec.fields)
        result: Dict[str, Any] = {}
        if out.content:
            result[policy.UNTRUSTED_FIELD] = True
            result["notice"] = policy.UNTRUSTED_NOTICE
        result.update(data)
        result["budget_left_today"] = {"kind": "analysis", "left": left[budgets.ANALYSIS]["left"],
                                       "limit": left[budgets.ANALYSIS]["limit"],
                                       "rows_scanned_left": left.get(budgets.SCANNED, {}).get("left"),
                                       "fact_rows_left": left.get(budgets.FACTS, {}).get("left")}
        return result

    def _settle(self, uid: str, r: budgets.Reservation, used: int) -> budgets.Usage:
        """Refund what a reservation did not use; when more was used than reserved (the service sent more rows
        than asked), charge the difference too, so nothing read goes uncounted."""
        if used <= r.amount:
            return self.budget.refund(r, r.amount - used)
        return self.budget.spend(uid, r.kind, used - r.amount)

    # ------------------------------------------------------------------ status (for the terminal)
    def budget_lines(self, user_id: str) -> Dict[str, Any]:
        """Each budget's use today; a budget that cannot be read says why instead of hiding every line."""
        out: Dict[str, Any] = {}
        for k in budgets.LIMITS:
            try:
                u = self.budget.usage(user_id, k)
                out[k] = {"used": u.used, "left": u.left, "limit": u.limit}
            except ConnectorError as exc:
                out[k] = {"problem": exc.message}
        return out

    def status(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"strict": self.keychain.strict(), "signed_in": False}
        dev = self.device()
        out["device"] = {"ok": dev.ok, "state": dev.state, "message": dev.message}
        try:
            reads = self._signed_in()
            me = self.me(reads)
            out.update(signed_in=True, name=me.name, email=me.email, role=me.role)
            until = self.keychain.expiry()
            out["key_until"] = until[0].isoformat() if until else None
            h = self.health(reads)
            out["health"] = {"ok": h.ok, "state": h.state, "message": h.message}
            out["budget"] = self.budget_lines(me.user_id)
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            out["problem"] = public_error(exc).message
            if "budget" not in out:
                key = self.budget.only_user()  # who cannot be read: show the one person the counter holds
                if key is not None:
                    out["budget"] = {}
                    for k in budgets.LIMITS:
                        try:
                            u = self.budget.usage_by_key(key, k)
                            out["budget"][k] = {"used": u.used, "left": u.left, "limit": u.limit}
                        except (OSError, ValueError, KeyError):
                            out["budget"][k] = {"problem": "the counter could not be read"}
        return out


__all__ = ["Connector"]
