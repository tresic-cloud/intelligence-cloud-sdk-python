"""The connector without the protocol: one :meth:`Connector.call` that applies every guardrail to every tool.

Order for each call: the tool must be registered and allowed in the current strict mode; its arguments are
checked; the device check; a stored session; who is signed in (a user login); the health check; the daily
budget is *reserved* (the most the call could cost, atomically, before it runs); the tool runs against the
read-only wrapper; the unused part of the reservation is refunded (all of it on failure); the result is
projected onto the tool's field list and, when it carries call text, marked untrusted. Any exception becomes
a status, a stable code and a plain sentence.

Strict mode comes from the keychain entry written at sign-in. The tools registered at start follow it; if
the person tightens it while the server runs (``ic-connector settings --strict``), the transcript tools are
refused from the next call on. Relaxing it needs a new sign-in and a restart.
"""
from __future__ import annotations

import secrets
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
from .config import home, read_json, write_json
from .errors import ConnectorError, SignedOut, public_error
from .guard import ReadOnlyTransport, quiet_logging
from .reads import ReadOnlyConversations
from .session import KeychainSession, default_keyring, session_client
from .tools.common import check_args
from .tools.registry import ANALYSIS, CONTENT, Allowance, ToolSpec, by_name, project, tools_for

SESSION_FILE = "session.json"  # a random marker of the current sign-in; no token, no email


class Session:
    """The marker file: changes on every sign-in and sign-out, so a running server notices a new login."""

    def __init__(self, folder: Path):
        self.path = folder / SESSION_FILE

    def marker(self) -> Optional[str]:
        value = read_json(self.path).get("session")
        return value if isinstance(value, str) else None

    def new(self) -> None:
        write_json(self.path, {"session": secrets.token_hex(8)})

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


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
                 client_options: Optional[Dict[str, Any]] = None):
        quiet_logging()
        self.folder = folder or home()
        self.base_url = base_url
        self.transport = ReadOnlyTransport(base_url, transport)
        self.keychain = KeychainSession(keyring if keyring is not None else default_keyring(),
                                        self.folder / "session.lock", self.transport, base_url)
        # Tests may force strict mode on or off; shipped code reads it from the keychain entry only.
        self.strict = self.keychain.strict() if strict is None else bool(strict)
        self._strict_forced = strict is not None
        self.tools = tools_for(self.strict)
        self._by_name = by_name(self.tools)
        self.budget = budgets.Budget(self.folder, clock)
        self.session = Session(self.folder)
        self._device_check = device_check
        self._industries = industries
        self._table = dict(known.KNOWN_INDUSTRIES if industry_table is None else industry_table)
        self._monotonic = monotonic
        self._wall = wall
        self._client_options = dict(client_options or {})
        self._lock = threading.RLock()
        self._device: Optional[checks.CheckResult] = None
        self._reset()

    # ------------------------------------------------------------------ state for one sign-in
    def _reset(self) -> None:
        self._marker: Optional[str] = None
        self._reads: Optional[ReadOnlyConversations] = None
        self._me: Optional[Any] = None
        self._health: Optional[checks.CheckResult] = None
        self._health_at = 0.0
        self._health_wall = 0.0
        self.keychain.drop_access()

    def _signed_in(self) -> ReadOnlyConversations:
        with self._lock:
            marker = self.session.marker()
            if marker != self._marker:
                self._reset()
                self._marker = marker
            if not self.keychain.has_session():
                raise SignedOut()
            if self._reads is None:
                self._reads = ReadOnlyConversations(session_client(self.keychain, self.transport, self.base_url,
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

    def _gate(self) -> Tuple[ReadOnlyConversations, Any]:
        dev = self.device()
        if not dev.ok:
            code = "device_not_encrypted" if dev.state == "off" else "device_unverified"
            raise ConnectorError(code, dev.message, 403)
        reads = self._signed_in()
        me = self.me(reads)
        h = self.health(reads)
        if not h.ok:
            raise ConnectorError("healthcare" if h.state == "healthcare" else "industry_unknown", h.message, 403)
        return reads, me

    # ------------------------------------------------------------------ the one entry point
    def call(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], bool]:
        """(result, is_error). Never raises."""
        try:
            return self._call(name, arguments), False
        except BaseException as exc:  # noqa: BLE001 - every failure becomes a plain error
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if isinstance(exc, (AuthError, SignedOut)):
                with self._lock:
                    self._reads = None
                    self._me = None
                    self._health = None
            return public_error(exc).to_dict(), True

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


__all__ = ["Connector", "Session"]
