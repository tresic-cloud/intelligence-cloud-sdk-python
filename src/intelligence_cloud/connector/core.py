"""The connector without the protocol: one :meth:`Connector.call` that applies every guardrail to every tool.

Order for each call: the tool must be registered in this mode; its arguments are checked; the device check;
a stored session; who is signed in (a user login); the health check; the daily budget; the tool runs against
the read-only wrapper; the result is projected onto the tool's field list and, when it carries call text,
marked untrusted; the budget is spent. Any exception becomes a status, a stable code and a plain sentence.
"""
from __future__ import annotations

import secrets
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from ..client import DEFAULT_BASE_URL
from ..errors import AuthError
from . import budget as budgets
from . import checks, policy
from .config import Settings, home, read_json, write_json
from .errors import ConnectorError, SignedOut, public_error
from .guard import ReadOnlyTransport, quiet_logging
from .reads import ReadOnlyConversations
from .session import KeychainTokenStore, default_keyring, make_client
from .tools.common import check_args
from .tools.registry import AGGREGATE, CONTENT, Allowance, ToolSpec, by_name, project, tools_for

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
                 industries: Callable[[Any], List[Optional[str]]] = checks.visible_industries,
                 clock: Callable[[], datetime] = datetime.now,
                 client_options: Optional[Dict[str, Any]] = None):
        quiet_logging()
        self.folder = folder or home()
        self.settings = Settings(self.folder)
        self.strict = self.settings.strict if strict is None else bool(strict)
        self.tools = tools_for(self.strict)
        self._by_name = by_name(self.tools)
        self.budget = budgets.Budget(self.folder, clock)
        self.store = KeychainTokenStore(keyring if keyring is not None else default_keyring(),
                                        self.folder / "session.lock")
        self.session = Session(self.folder)
        self.base_url = base_url
        self.transport = ReadOnlyTransport(base_url, transport)
        self._device_check = device_check
        self._industries = industries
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
        self.store._access = None

    def _signed_in(self) -> ReadOnlyConversations:
        with self._lock:
            marker = self.session.marker()
            if marker != self._marker:
                self._reset()
                self._marker = marker
            if not self.store.has_session():
                raise SignedOut()
            if self._reads is None:
                self._reads = ReadOnlyConversations(make_client(self.store, self.transport, self.base_url,
                                                                **self._client_options))
            return self._reads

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
        with self._lock:
            if self._health is not None and self._health.ok:
                return self._health
            self._health = checks.health(self._industries(reads))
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
        spec: Optional[ToolSpec] = self._by_name.get(name) if isinstance(name, str) else None
        if spec is None:
            raise ConnectorError("unknown_tool", "There is no such tool in this connector.", 404)
        args = check_args(spec, arguments if isinstance(arguments, dict) else {})
        reads, me = self._gate()
        uid = me.user_id
        if spec.kind == CONTENT:
            left = self.budget.available(uid, budgets.CONTENT, need=spec.cost)
            allowance = Allowance(items=left // spec.cost)
        else:
            self.budget.available(uid, budgets.AGGREGATE, need=1)
            allowance = Allowance(items=0)
        out = spec.run(reads, args, allowance)
        if spec.kind == CONTENT:
            usage = self.budget.spend(uid, budgets.CONTENT, out.items * spec.cost)
        else:
            usage = self.budget.spend(uid, budgets.AGGREGATE, 1)
        data = project(out.data, spec.fields)
        result: Dict[str, Any] = {}
        if out.content:
            result[policy.UNTRUSTED_FIELD] = True
            result["notice"] = policy.UNTRUSTED_NOTICE
        result.update(data)
        result["budget_left_today"] = {"kind": "call items" if spec.kind == CONTENT else "summary requests",
                                       "left": usage.left, "limit": usage.limit}
        return result

    # ------------------------------------------------------------------ status (for the terminal)
    def status(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"strict": self.strict, "signed_in": False}
        dev = self.device()
        out["device"] = {"ok": dev.ok, "state": dev.state, "message": dev.message}
        try:
            reads = self._signed_in()
            me = self.me(reads)
            out.update(signed_in=True, name=me.name, email=me.email, role=me.role)
            h = self.health(reads)
            out["health"] = {"ok": h.ok, "state": h.state, "message": h.message}
            out["budget"] = {}
            for k in (budgets.CONTENT, budgets.AGGREGATE):
                u = self.budget.usage(me.user_id, k)
                out["budget"][k] = {"used": u.used, "left": u.left, "limit": u.limit}
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            out["problem"] = public_error(exc).message
        return out


__all__ = ["Connector", "Session", "AGGREGATE", "CONTENT"]
