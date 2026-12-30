"""The account layer: create and maintain a customer on Base User and Base Manager licenses.

A customer is one company with teams and a Management location. "Team" is the packaging word; in
the API each team is a location.

- Every team has five groups (Customer Threats, Upset Customers, Low Sentiment Calls, Insights Hub
  Access, Insights Hub Weekly Reports), three alert rules (Customer Threat, Upset Customer, Low
  Sentiment), each routed to its group, and its own connector to the phone system.
- ``<Company> - Management`` holds the managers' own lines and the company-wide weekly reports
  group. It has no alert rules.
- A **Base User** has After Call on their own line at one team.
- A **Base Manager** has all three products, is on Management (own line there) and on each team
  they run, holds those teams' lines and is in their alert, Insights Hub and weekly reports groups.
- An **integration user** reads data for another system: tagged ``department: "integration"``.

Every helper finds what exists before it writes, so running it again with the same input writes
nothing. Lists that the API replaces in full are read, merged and written back. A helper that stops
part-way raises :class:`AccountError` with the step it reached and the result so far. Alert email is
off for every person the helpers create, and Insights Hub "monitor all numbers" stays off.
"""
from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import threading
import warnings

import httpx

from ._apikey import MFA_OFF_DEPRECATION, MFA_OFF_WITH_KEY
from ._base import Namespace, unwrap
from ._deprecation import quiet as quiet_deprecations
from ._spec import check_path_value, is_uuid
from .errors import (
    ApiKeyNotAllowedError,
    NotFoundError,
    AccountError,
    ApiError,
    ConflictError,
    ConnectorError,
    ConnectorTimeoutError,
    ExtensionMappingError,
    IntelligenceCloudError,
    InvalidRequestError,
    ValidationError,
    WrongLoginError,
)
from .resources import PRODUCT_KEYS, RUNNING, merge_mappings, numbers_for

AFTER_CALL = "after-call-copilot"
FIRST_ALERT = "first-alert-copilot"
BASE_USER_PRODUCTS = (AFTER_CALL, FIRST_ALERT)
INSIGHTS_HUB = "insights-hub"
INTEGRATION_DEPARTMENT = "integration"
COMPANY_NAME_CONFLICT = "company_name_conflict"
MANAGEMENT_SUFFIX = " - Management"

# Team groups: Team.groups field -> group name. Management has only weekly_reports.
TEAM_GROUPS: Dict[str, str] = {
    "customer_threats": "Customer Threats",
    "upset_customers": "Upset Customers",
    "low_sentiment_calls": "Low Sentiment Calls",
    "insights_hub_access": "Insights Hub Access",
    "weekly_reports": "Insights Hub Weekly Reports",
}
ALERT_GROUPS = ("customer_threats", "upset_customers", "low_sentiment_calls")


@dataclass(frozen=True)
class _RuleDef:
    name: str
    priority: str
    has_phrases: bool
    default_level: int
    group: str


# Team.rules field -> the rule. Priorities are fixed; levels are the defaults in the API guide.
RULES: Dict[str, _RuleDef] = {
    "customer_threat": _RuleDef("Customer Threat", "high", True, -20, "customer_threats"),
    "upset_customer": _RuleDef("Upset Customer", "medium", True, -20, "upset_customers"),
    "low_sentiment": _RuleDef("Low Sentiment", "low", False, -40, "low_sentiment_calls"),
}
PHRASE_ALERTS = ("customer_threat", "upset_customer")
LICENSES = ("base_user", "base_manager", "integration", "other")
_SECRET_WORDS = ("key", "secret", "token", "password", "passwd", "pwd", "credential", "auth")
_RANK = {"active": 0, "connected": 0, "connecting": 1, "error": 2, "deactivating": 3, "inactive": 4}


# ---------------------------------------------------------------------- specs


@dataclass
class TeamSpec:
    """A team's location. ``vertical`` is a vertical id, or its key from ``locations.list_verticals()``."""

    name: str
    street: str
    city: str
    state: str
    country: str
    zipcode: str
    vertical: str


def _is_secret(name: Any) -> bool:
    low = str(name).lower()
    return any(w in low for w in _SECRET_WORDS)


def _wrap(value: Any) -> Any:
    """Nested mappings become _Config (so they print masked too); lists are wrapped item by item."""
    if isinstance(value, Mapping) and not isinstance(value, _Config):
        return _Config(value)
    if isinstance(value, (list, tuple)):
        return [_wrap(v) for v in value]
    return value


class _Config(dict):
    """A connector's settings. Values whose names contain key, secret, token, password, pwd,
    credential or auth are hidden when printed, at any depth."""

    def __init__(self, *args: Any, **kw: Any):
        super().__init__(*args, **kw)
        for k in list(self):
            dict.__setitem__(self, k, _wrap(dict.__getitem__(self, k)))

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key, _wrap(value))

    def __repr__(self) -> str:
        from ._redact import redact
        return repr(redact(dict(self)))

    __str__ = __repr__


@dataclass(repr=False)
class ConnectorSpec:
    """A connection to a phone system. ``type`` is the platform as the API names it
    (``connectors.list_connector_types()``); ``config`` is that platform's own settings, sent to the API
    as given. The connection key is sent when the connector is created or repaired and is never kept,
    logged or shown: give it in full each time."""

    type: str
    config: Dict[str, Any]
    name: Optional[str] = None  # default "<location name> phone system"
    timeout: float = 600.0  # seconds to wait for a new connector to settle

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "config":
            if not isinstance(value, Mapping):
                raise InvalidRequestError("ConnectorSpec.config must be a mapping")
            value = value if isinstance(value, _Config) else _Config(value)
        object.__setattr__(self, name, value)

    def __repr__(self) -> str:
        return (f"ConnectorSpec(type={self.type!r}, config={self.config!r}, name={self.name!r}, "
                f"timeout={self.timeout!r})")

    @classmethod
    def netsapiens(cls, api_url: str, domain: str, api_key: str, name: Optional[str] = None,
                   timeout: float = 600.0) -> "ConnectorSpec":
        """The documented phone system: its API root (ending in /ns-api/v2), domain and a read/write key."""
        return cls(type="netsapiens", config={"api_url": api_url, "domain": domain, "api_key": api_key},
                   name=name, timeout=timeout)


@dataclass
class PersonSpec:
    email: str
    first_name: str
    last_name: str
    phone_number: Optional[str] = None
    auth_method: str = "password"  # "sso" once the customer's single sign-on is connected


@dataclass
class AlertSetting:
    """One alert's settings. ``None`` keeps what the rule has (or the default level on a new rule)."""

    phrases: Optional[List[str]] = None
    sentiment_below: Optional[int] = None  # a whole number from -100 to -1


@dataclass
class AlertSettings:
    customer_threat: Optional[AlertSetting] = None
    upset_customer: Optional[AlertSetting] = None
    low_sentiment: Optional[AlertSetting] = None  # level only; it has no phrases


@dataclass
class CustomerSpec:
    company_name: str
    admin: PersonSpec  # primary contact, invited as company admin; phone_number is required
    team: TeamSpec  # the first team
    connector: Optional[ConnectorSpec] = None  # used for the team and for Management
    alerts: Optional[AlertSettings] = None
    reseller_id: Optional[str] = None  # default: the signed-in reseller
    company_code: Optional[str] = None
    # The company to use, from an earlier run. Without it, a company with the same name is used only
    # when its primary contact email is admin.email; otherwise ConflictError is raised.
    company_id: Optional[str] = None
    # Deprecated: switches sign-in codes off for an integration user who signs in with a password. Not
    # available with an API key (ApiKeyNotAllowedError before any request); removed with password sign-in.
    mfa_off: bool = False
    sso_domain: Optional[str] = None
    reactivate: bool = False  # reactivate a company or location found inactive


# ---------------------------------------------------------------------- results


@dataclass
class TeamGroups:
    customer_threats: Optional[str] = None
    upset_customers: Optional[str] = None
    low_sentiment_calls: Optional[str] = None
    insights_hub_access: Optional[str] = None
    weekly_reports: Optional[str] = None


@dataclass
class TeamRules:
    customer_threat: Optional[str] = None
    upset_customer: Optional[str] = None
    low_sentiment: Optional[str] = None


@dataclass
class Team:
    location_id: str
    name: str
    kind: str = "team"  # "team" or "management"
    groups: TeamGroups = field(default_factory=TeamGroups)
    rules: TeamRules = field(default_factory=TeamRules)
    connector_id: Optional[str] = None
    connector_status: Optional[str] = None
    connector_state_reason: Optional[str] = None


@dataclass
class Customer:
    """A snapshot of the customer's layout. Every helper that takes it first checks it against the live
    location list (one request) and re-reads the layout when it differs, updating this object in place;
    group and rule ids are always read live for the teams a helper touches. ``refreshed_at`` is when it
    was last read or checked."""

    company_id: str
    management: Optional[Team] = None
    teams: List[Team] = field(default_factory=list)
    # Items still to do: "customer_threat" and "upset_customer" until their phrases arrive (set_alerts),
    # and, for a layout this SDK does not recognise, what is missing.
    pending: List[str] = field(default_factory=list)
    sso_domain_id: Optional[str] = None
    sso_txt_record: Optional[Dict[str, str]] = None  # {"name": ..., "value": ...} for the customer's DNS
    created: List[str] = field(default_factory=list)
    existing: List[str] = field(default_factory=list)
    refreshed_at: Optional[datetime] = None


@dataclass
class Member:
    user_id: str
    email: str
    license: str  # "base_user", "base_manager", "integration" or "other"
    # Location ids of EVERY team the person is on after the call (Management not listed), not only the
    # teams named in it: helpers that return a Member read the person's teams back.
    teams: List[str] = field(default_factory=list)
    lines: List[str] = field(default_factory=list)
    created: bool = False
    invited: bool = False  # an invitation was emailed by this call
    notes: List[str] = field(default_factory=list)


CustomerRef = Union[Customer, str]
TeamRef = Union[Team, str]


# ---------------------------------------------------------------------- helpers


def _uniq(values: Iterable[str]) -> List[str]:
    out: List[str] = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


LINE_RE = re.compile(r"\+?[0-9*#]{1,32}")


def _line(value: Any, name: str = "line") -> str:
    """A line (extension or number): the whole value matches ``\\+?[0-9*#]{1,32}``, nothing trimmed,
    the same in every SDK. Anything else (a space, a dash, letters) is refused before any request."""
    if not isinstance(value, str) or not LINE_RE.fullmatch(value):
        raise InvalidRequestError(f"{name}: an extension or number of 1 to 32 digits, * or # "
                                  "(an optional leading +), with no spaces or other characters")
    return value


def _str(value: Any, name: str, required: bool = True) -> Optional[str]:
    """A string argument: refused (InvalidRequestError, before any request) when it is not a string, or
    empty when required. Returns it stripped, or None when it is optional and absent."""
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise InvalidRequestError(f"{name}: a string" + ("" if required else " or None"))
    v = value.strip()
    if required and not v:
        raise InvalidRequestError(f"{name} is required")
    return v


def _list(value: Any, name: str) -> List[Any]:
    """A list argument, materialised once (a generator is read a single time)."""
    if value is None or isinstance(value, (str, bytes, Team, Mapping)):
        raise InvalidRequestError(f"{name}: a list")
    try:
        return list(value)
    except TypeError:
        raise InvalidRequestError(f"{name}: a list") from None


def _check_setting(key: str, s: Optional[AlertSetting]) -> Optional[AlertSetting]:
    """The setting checked and copied, with ``phrases`` as a list read once."""
    if s is None:
        return None
    if not isinstance(s, AlertSetting):
        raise InvalidRequestError(f"alerts.{key} must be an AlertSetting")
    if s.sentiment_below is not None:
        lvl = s.sentiment_below
        if isinstance(lvl, bool) or not isinstance(lvl, int) or not -100 <= lvl <= -1:
            raise InvalidRequestError(f"alerts.{key}.sentiment_below: a whole number from -100 to -1")
    phrases = None
    if s.phrases is not None:
        if not RULES[key].has_phrases:
            raise InvalidRequestError(f"alerts.{key} has no phrases; set sentiment_below only")
        phrases = _list(s.phrases, f"alerts.{key}.phrases")
        if not all(isinstance(p, str) for p in phrases):
            raise InvalidRequestError(f"alerts.{key}.phrases must be a list of strings")
        if not [p for p in phrases if p.strip()]:
            raise InvalidRequestError(f"alerts.{key}.phrases is empty; pass None to keep the current phrases")
    return AlertSetting(phrases=phrases, sentiment_below=s.sentiment_below)


def _check_alerts(alerts: Optional[AlertSettings]) -> Optional[AlertSettings]:
    """The settings checked and copied (lists read once)."""
    if alerts is None:
        return None
    if not isinstance(alerts, AlertSettings):
        raise InvalidRequestError("alerts must be an AlertSettings")
    return AlertSettings(**{key: _check_setting(key, getattr(alerts, key)) for key in RULES})


def _clean_phrases(phrases: Optional[List[str]]) -> Optional[List[str]]:
    if phrases is None:
        return None
    return _uniq(p.strip() for p in phrases if p and p.strip())


def _rule_settings(rule: Mapping[str, Any]) -> Tuple[Optional[List[str]], Optional[int]]:
    """(phrases, sentiment level) on a rule as read back."""
    phrases = level = None
    for t in rule.get("triggers") or []:
        cfg = t.get("config") or {}
        if t.get("trigger_type") == "sentiment" and isinstance(cfg.get("threshold"), int):
            level = cfg["threshold"]
        elif t.get("trigger_type") == "keyword_match":
            phrases = list(cfg.get("keywords") or [])
    return phrases, level


def _triggers(key: str, phrases: Optional[List[str]], level: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = [{"trigger_type": "sentiment", "config": {"operator": "lt", "threshold": level}}]
    if RULES[key].has_phrases:
        out.append({"trigger_type": "keyword_match", "config": {"keywords": list(phrases or []), "match_logic": "any"}})
    return out


def rule_body(key: str, group_id: str, phrases: Optional[List[str]] = None, level: Optional[int] = None,
              enabled: bool = False) -> Dict[str, Any]:
    """The create body for one of the three team rules (``customer_threat``, ``upset_customer``,
    ``low_sentiment``). Phrase rules need phrases, which the caller provides."""
    d = RULES[key]
    if d.has_phrases and not phrases:
        raise InvalidRequestError(f"{d.name} needs its phrases")
    return {"name": d.name, "priority": d.priority, "match_logic": "all" if d.has_phrases else "any",
            "enabled": enabled, "triggers": _triggers(key, phrases, level if level is not None else d.default_level),
            "group_ids": [group_id]}


def _norm_triggers(rule: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [{"trigger_type": t.get("trigger_type"), "config": t.get("config")} for t in rule.get("triggers") or []]


def _is_integration(row: Mapping[str, Any]) -> bool:
    return (row.get("department") or "").strip().lower() == INTEGRATION_DEPARTMENT


@dataclass
class _Person:
    """One person across the customer's locations, as read back."""

    id: str
    email: str
    status: Optional[str]
    department: Optional[str] = None
    invited_at: Optional[str] = None
    invite_expires_at: Optional[str] = None
    locs: Dict[str, Dict[str, set]] = field(default_factory=dict)  # location id -> {"products", "groups"}
    mappings: List[Dict[str, Any]] = field(default_factory=list)
    license: str = "other"
    teams: List[str] = field(default_factory=list)

    def numbers(self, connector_id: Optional[str] = None) -> List[str]:
        return numbers_for(self.mappings, connector_id)

    @property
    def active(self) -> bool:
        return self.status != "deactivated"


class _Run:
    def __init__(self, client: Any, result: Any, convert: Any = None):
        self.client = client
        self.start = client._writes
        self.result = result
        self.convert = convert  # turns a partial dict result into the helper's result type
        self.step = "start"


# ---------------------------------------------------------------------- the namespace


class Accounts(Namespace):
    """Create and maintain customers (administrator login)."""

    def __init__(self, client: Any):
        super().__init__(client)
        self._me: Optional[Dict[str, Any]] = None
        self._verticals: Optional[List[Dict[str, Any]]] = None
        self._connector_types: Optional[List[str]] = None
        self._local = threading.local()  # which helper call is running (for "read live in this call")

    # ------------------------------------------------------------------ plumbing

    def _require_admin(self) -> Dict[str, Any]:
        if self._me is None:
            self._me = unwrap(self._c.account.get_me()) or {}
        if self._me.get("role") == "frontline_user":
            raise WrongLoginError(self._me.get("role"), "admin")
        return self._me

    def _run(self, result: Any, convert: Any = None) -> _Run:
        return _Run(self._c, result, convert)

    def _stop(self, run: _Run, exc: BaseException) -> None:
        """Re-raise ``exc`` as it is when nothing was written yet; otherwise as AccountError."""
        if isinstance(exc, AccountError) or self._c._writes == run.start:
            raise exc
        result = run.convert(run.result) if run.convert else run.result
        raise AccountError(run.step, result, exc) from exc

    def _resolve(self, customer: CustomerRef) -> Customer:
        """The customer for this helper call. Starts a new call: teams read from here on count as live."""
        self._local.call = object()  # a token unique to this call
        if isinstance(customer, Customer):
            return self._sync(customer)
        if isinstance(customer, str) and customer.strip():
            return self.get_customer(customer.strip())
        raise InvalidRequestError("customer: a Customer or a company id")

    def _sync(self, cust: Customer) -> Customer:
        """One live read (the company's locations). A Customer that carries a location the company does
        not have is refused; one whose teams, Management or their active state differ is re-read in full
        and updated in place."""
        try:
            live = list(self._c.locations.iter_company_locations(cust.company_id))
        except NotFoundError:
            raise InvalidRequestError("This Customer's company is not visible to this login") from None
        by_id = {x.get("id"): x for x in live}
        carried = self._locations(cust)
        for t in carried:
            if t.location_id not in by_id:
                raise InvalidRequestError(f"This Customer carries a location that company {cust.company_id} "
                                          "does not have: read it with get_customer(company_id)")
        active = {x["id"] for x in live if x.get("is_active", True)}
        if active != {t.location_id for t in carried}:
            fresh = self.get_customer(cust.company_id)
            cust.management, cust.teams, cust.pending = fresh.management, fresh.teams, fresh.pending
            cust.sso_domain_id, cust.sso_txt_record = fresh.sso_domain_id, fresh.sso_txt_record
        cust.refreshed_at = datetime.now(timezone.utc)
        return cust

    def _live(self, team: Team, need: Iterable[str] = ()) -> Team:
        """Read the team's groups and rules now and put their ids on ``team``. Raises InvalidRequestError
        when a group in ``need`` (Team.groups field names) is missing."""
        call = getattr(self._local, "call", None)
        if call is None or getattr(team, "_read_in_call", None) is not call:
            groups, rules = self._read_groups_rules(team.location_id)
            team.groups, team.rules = groups, rules
            team._read_in_call = getattr(self._local, "call", None)  # type: ignore[attr-defined]
        missing = [TEAM_GROUPS[f] for f in need if getattr(team.groups, f) is None]
        if missing:
            raise InvalidRequestError(f"{team.name}: group {', '.join(missing)} is missing; run create_customer "
                                      "(or add_team) again to restore the layout")
        return team

    @staticmethod
    def _team(cust: Customer, team: TeamRef) -> Team:
        if isinstance(team, Team):
            want = team.location_id
            for t in cust.teams:
                if t.location_id == want:
                    return t
            raise InvalidRequestError("team is not one of this customer's teams")
        for t in cust.teams:
            if team in (t.location_id, t.name):
                return t
        raise InvalidRequestError(f"Unknown team {team!r}: use a Team, its location id or its name")

    def _teams(self, cust: Customer, team: Optional[TeamRef]) -> List[Team]:
        return [self._team(cust, team)] if team is not None else list(cust.teams)

    @staticmethod
    def _locations(cust: Customer) -> List[Team]:
        return ([cust.management] if cust.management else []) + list(cust.teams)

    def _vertical_id(self, vertical: str) -> str:
        if is_uuid(vertical):
            return vertical
        if self._verticals is None:
            self._verticals = unwrap(self._c.locations.list_verticals()) or []
        for v in self._verticals:
            if vertical in (v.get("key"), v.get("name")):
                return v["id"]
        raise InvalidRequestError(f"Unknown vertical {vertical!r}: use an id or key from list_verticals()")

    def _check_connector(self, cs: Optional[ConnectorSpec], required: bool = False) -> None:
        """The local checks only. The type's value is the platform's to judge: it refuses a type it does
        not have (the SDK passes any type through, with no list read first)."""
        _check_connector_local(cs, required)

    # ------------------------------------------------------------------ reading the layout

    def get_customer(self, company_id: str) -> Customer:
        """Read the customer's layout back: Management, teams, groups, rules, connectors and what is
        pending. A layout this SDK does not recognise (for example one built with 0.1.x) is returned with
        what is missing listed in ``pending``."""
        _check_customer_ref(company_id)
        self._require_admin()
        c = self._c
        company = unwrap(c.companies.get_company(company_id)) or {}
        name = company.get("company_name") or ""
        mgmt_name = name + MANAGEMENT_SUFFIX
        locs = [x for x in c.locations.iter_company_locations(company_id) if x.get("is_active", True)]
        locs.sort(key=lambda x: (x.get("created_at") or "", x.get("location_name") or ""))
        cust = Customer(company_id=company_id)
        for loc in locs:
            kind = "management" if loc.get("location_name") == mgmt_name else "team"
            team = self._read_team(loc["id"], loc.get("location_name") or "", kind)
            if kind == "management" and cust.management is None:
                cust.management = team
            else:
                cust.teams.append(team)
        cust.pending = self._pending(cust)
        cust.refreshed_at = datetime.now(timezone.utc)
        for dom in unwrap(c.sso.list_company_domains(company_id)) or []:
            cust.sso_domain_id = dom.get("id")
            ver = dom.get("verification") or {}
            cust.sso_txt_record = {"name": ver.get("name"), "value": ver.get("value")}
            break
        return cust

    def _read_groups_rules(self, location_id: str) -> Tuple[TeamGroups, TeamRules]:
        c = self._c
        groups, rules = TeamGroups(), TeamRules()
        by_name = {g.get("group_name"): g["id"] for g in c.groups.iter_user_groups(location_id)}
        for f, gname in TEAM_GROUPS.items():
            setattr(groups, f, by_name.get(gname))
        found = {r.get("name"): r["id"] for r in c.first_alert.iter_alert_rules(location_id)}
        for key, d in RULES.items():
            setattr(rules, key, found.get(d.name))
        return groups, rules

    def _read_team(self, location_id: str, name: str, kind: str) -> Team:
        team = Team(location_id=location_id, name=name, kind=kind)
        team.groups, team.rules = self._read_groups_rules(location_id)
        self._read_connector(team)
        team._read_in_call = getattr(self._local, "call", None)  # type: ignore[attr-defined]
        return team

    def _read_connector(self, team: Team) -> None:
        conns = sorted(self._c.connectors.iter_location_connectors(team.location_id),
                       key=lambda x: _RANK.get(x.get("status"), 5))
        if conns and conns[0].get("status") != "inactive":
            team.connector_id = conns[0]["id"]
            team.connector_status = conns[0].get("status")
            team.connector_state_reason = conns[0].get("state_reason")

    @staticmethod
    def _pending(cust: Customer) -> List[str]:
        out: List[str] = []
        for key in PHRASE_ALERTS:
            if any(getattr(t.rules, key) is None for t in cust.teams):
                out.append(key)
        if cust.management is None:
            out.append("management location")
        else:
            if cust.management.groups.weekly_reports is None:
                out.append(f"{cust.management.name}: group {TEAM_GROUPS['weekly_reports']}")
            if any(getattr(cust.management.rules, k) for k in RULES):
                out.append(f"{cust.management.name}: has alert rules (Management has none)")
        if not cust.teams:
            out.append("team")
        for t in cust.teams:
            for f, gname in TEAM_GROUPS.items():
                if getattr(t.groups, f) is None:
                    out.append(f"{t.name}: group {gname}")
            if t.rules.low_sentiment is None:
                out.append(f"{t.name}: rule {RULES['low_sentiment'].name}")
        return out

    # ------------------------------------------------------------------ create

    def create_customer(self, spec: CustomerSpec) -> Customer:
        """Create the customer, or finish one an earlier run started.

        The company with all three products; the SSO domain claim (if ``sso_domain``); the first team
        and ``<Company> - Management``; the connector at each (if given); five groups on the team and
        the weekly reports group at Management; the Low Sentiment rule, plus Customer Threat and Upset
        Customer when their phrases are given, all switched off; Insights Hub with "monitor all
        numbers" off. Alerts without phrases are listed in ``Customer.pending`` and follow with
        ``set_alerts``. Store ``company_id`` and pass it on later runs: a company is never adopted by
        its name alone."""
        c = self._c
        if not isinstance(spec, CustomerSpec):
            raise InvalidRequestError("spec must be a CustomerSpec")
        _str(spec.company_name, "company_name")
        _check_person(spec.admin)
        _str(spec.admin.phone_number, "admin.phone_number")
        _check_team_spec(spec.team)
        alerts = _check_alerts(spec.alerts)
        _check_connector_local(spec.connector)
        for f in ("reseller_id", "company_code", "company_id", "sso_domain"):
            if _str(getattr(spec, f), f, required=False) and f in ("reseller_id", "company_id"):
                check_path_value(getattr(spec, f), f)
        for f in ("mfa_off", "reactivate"):
            if not isinstance(getattr(spec, f), bool):
                raise InvalidRequestError(f"{f}: True or False")
        if spec.mfa_off:
            if self._c.auth_method == "api_key":
                raise ApiKeyNotAllowedError("PATCH /companies/{companyId}", message=MFA_OFF_WITH_KEY)
            warnings.warn(MFA_OFF_DEPRECATION, DeprecationWarning, stacklevel=2)
        if spec.team.name == spec.company_name + MANAGEMENT_SUFFIX:
            raise InvalidRequestError(f"{spec.team.name!r} is the Management location; name the team differently")
        me = self._require_admin()
        self._check_connector(spec.connector)
        reseller_id = spec.reseller_id or me.get("reseller_id")
        if not reseller_id:
            raise InvalidRequestError("reseller_id is required (this login has none)")
        mgmt_name = spec.company_name + MANAGEMENT_SUFFIX
        if spec.team.name == mgmt_name:
            raise InvalidRequestError(f"{mgmt_name!r} is the Management location; name the team differently")
        self._vertical_id(spec.team.vertical)  # unknown verticals are refused before any write

        result = Customer(company_id="")
        failures: List[BaseException] = []
        run = self._run(result)
        try:
            run.step = "company"
            company = self._find_company(reseller_id, spec)
            if company is None:
                body: Dict[str, Any] = {
                    "company_name": spec.company_name,
                    "primary_admin_contact_name": f"{spec.admin.first_name} {spec.admin.last_name}".strip(),
                    "primary_admin_contact_email": spec.admin.email,
                    "primary_admin_contact_phone": spec.admin.phone_number,
                    "enabled_products": list(PRODUCT_KEYS),
                }
                if spec.company_code:
                    body["company_code"] = spec.company_code
                company = unwrap(c.companies.create_company(reseller_id, body))
                result.created.append("company")
            else:
                result.existing.append("company")
                if not company.get("is_active", True):
                    if not spec.reactivate:
                        raise InvalidRequestError(f"Company {spec.company_name!r} exists but is inactive "
                                                  "(set reactivate=True to reactivate it)")
                    c.companies.reactivate_company(company["id"])
            company_id = result.company_id = company["id"]

            run.step = "mfa"
            if spec.mfa_off:
                current = unwrap(c.companies.get_company(company_id)) or {}
                if current.get("mfa_enforced"):
                    c.companies.update_company(company_id, {"mfa_enforced": False})
                    if (unwrap(c.companies.get_company(company_id)) or {}).get("mfa_enforced"):
                        text = "MFA is still on for the company after the update"
                        raise ApiError(200, None, text, public_message=text)

            run.step = "sso"
            if spec.sso_domain:
                self._ensure_domain(company_id, spec.sso_domain, result)

            run.step = "products"
            current = unwrap(c.companies.get_company(company_id)) or {}
            if not set(PRODUCT_KEYS) <= set(current.get("enabled_products") or []):
                c.companies.add_products(company_id, PRODUCT_KEYS)

            run.step = "locations"
            team = self._ensure_location(company_id, spec.team.name, spec.team, "team", spec.reactivate, result)
            mgmt = self._ensure_location(company_id, mgmt_name, spec.team, "management", spec.reactivate, result)
            result.teams = [team]
            result.management = mgmt

            run.step = "connectors"
            if spec.connector is not None:
                failures += [e for e in (self._ensure_connector(team, spec.connector, result),
                                         self._ensure_connector(mgmt, spec.connector, result)) if e]
            else:
                self._read_connector(team)
                self._read_connector(mgmt)

            run.step = "groups"
            self._ensure_groups(team, result)
            self._ensure_groups(mgmt, result)

            run.step = "rules"
            settings = self._settings_from(alerts)
            self._ensure_rules(team, settings, result)

            run.step = "insights_hub"
            self._ensure_insights_hub(team)
            self._monitor_all_off(mgmt.location_id)
            result.pending = self._pending(result)
            result.refreshed_at = datetime.now(timezone.utc)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        _raise_connector_failure(failures, result)
        return result

    def _find_company(self, reseller_id: str, spec: CustomerSpec) -> Optional[Dict[str, Any]]:
        """``spec.company_id``, or the one company with this exact name whose primary contact email is
        ``spec.admin.email``. Raises ConflictError, before any write, when the name is taken by another."""
        c = self._c
        if spec.company_id:
            return unwrap(c.companies.get_company(spec.company_id))
        same_name = c.companies.find_companies(reseller_id, spec.company_name)
        if not same_name:
            return None
        want = (spec.admin.email or "").strip().lower()
        matches = []
        for row in same_name:
            detail = unwrap(c.companies.get_company(row["id"])) or {}
            if (detail.get("primary_admin_contact_email") or "").strip().lower() == want:
                matches.append(detail)
        if len(matches) == 1:
            return matches[0]
        text = (f"A company named {spec.company_name!r} already exists with a different primary contact. "
                "Pass company_id to use an existing company, or choose a different company name.")
        raise ConflictError(409, COMPANY_NAME_CONFLICT, text, public_message=text)

    def _ensure_domain(self, company_id: str, domain: str, result: Customer) -> None:
        want = domain.strip().lower()
        dom = next((d for d in unwrap(self._c.sso.list_company_domains(company_id)) or []
                    if (d.get("domain") or "").strip().lower() == want), None)
        if dom is None:
            dom = unwrap(self._c.sso.claim_company_domain(company_id, {"domain": domain})) or {}
            result.created.append("sso_domain")
        else:
            result.existing.append("sso_domain")
        result.sso_domain_id = dom.get("id")
        ver = dom.get("verification") or {}
        result.sso_txt_record = {"name": ver.get("name"), "value": ver.get("value")}

    def _ensure_location(self, company_id: str, name: str, spec: TeamSpec, kind: str, reactivate: bool,
                         result: Customer) -> Team:
        c = self._c
        loc = c.locations.find_location(company_id, name)
        if loc is None:
            loc = unwrap(c.locations.create_location(company_id, {
                "location_name": name, "street": spec.street, "city": spec.city, "state": spec.state,
                "country": spec.country, "zipcode": spec.zipcode, "vertical_id": self._vertical_id(spec.vertical),
                "enabled_products": list(PRODUCT_KEYS),
            }))
            result.created.append(f"location:{name}")
        else:
            result.existing.append(f"location:{name}")
            if not loc.get("is_active", True):
                if not reactivate:
                    raise InvalidRequestError(f"Location {name!r} exists but is inactive "
                                              "(set reactivate=True to reactivate it)")
                c.locations.reactivate_location(company_id, loc["id"])
            if not set(PRODUCT_KEYS) <= set(loc.get("enabled_products") or []):
                c.locations.add_products(company_id, loc["id"], PRODUCT_KEYS)
        return Team(location_id=loc["id"], name=name, kind=kind)

    def _ensure_groups(self, team: Team, result: Customer) -> None:
        fields = list(TEAM_GROUPS) if team.kind == "team" else ["weekly_reports"]
        existing = {g.get("group_name"): g["id"] for g in self._c.groups.iter_user_groups(team.location_id)}
        for f in fields:
            gname = TEAM_GROUPS[f]
            gid = existing.get(gname)
            if gid is None:
                gid = unwrap(self._c.groups.create_user_group(team.location_id, {"group_name": gname}))["id"]
                result.created.append(f"group:{team.name}:{gname}")
            else:
                result.existing.append(f"group:{team.name}:{gname}")
            setattr(team.groups, f, gid)

    @staticmethod
    def _settings_from(alerts: Optional[AlertSettings]) -> Dict[str, Tuple[Optional[List[str]], Optional[int]]]:
        out: Dict[str, Tuple[Optional[List[str]], Optional[int]]] = {}
        for key in RULES:
            s = getattr(alerts, key, None) if alerts is not None else None
            out[key] = (_clean_phrases(s.phrases), s.sentiment_below) if s is not None else (None, None)
        return out

    def _ensure_rules(self, team: Team, settings: Mapping[str, Tuple[Optional[List[str]], Optional[int]]],
                      result: Optional[Customer]) -> List[str]:
        """Create missing rules (switched off) and apply the given phrases and levels to existing ones.
        Returns the ids of the rules created or changed."""
        fa = self._c.first_alert
        changed: List[str] = []
        found = {r.get("name"): r for r in fa.iter_alert_rules(team.location_id)}
        for key, d in RULES.items():
            phrases, level = settings.get(key, (None, None))
            group_id = getattr(team.groups, d.group)
            row = found.get(d.name)
            if row is None:
                if d.has_phrases and not phrases:
                    setattr(team.rules, key, None)
                    continue  # pending until its phrases arrive
                if not group_id:
                    raise InvalidRequestError(f"{team.name}: group {TEAM_GROUPS[d.group]} is missing")
                rule = unwrap(fa.create_alert_rule(team.location_id, rule_body(key, group_id, phrases, level)))
                setattr(team.rules, key, rule["id"])
                changed.append(rule["id"])
                if result is not None:
                    result.created.append(f"rule:{team.name}:{d.name}")
                continue
            if result is not None:
                result.existing.append(f"rule:{team.name}:{d.name}")
            rule = unwrap(fa.get_alert_rule(team.location_id, row["id"])) or {}
            setattr(team.rules, key, rule.get("id", row["id"]))
            have_groups = {g.get("id") for g in rule.get("groups") or []}
            if group_id and group_id not in have_groups:
                fa.add_rule_groups(team.location_id, row["id"], [group_id])
            cur_phrases, cur_level = _rule_settings(rule)
            new_phrases = phrases if phrases is not None else cur_phrases
            new_level = level if level is not None else (cur_level if cur_level is not None else d.default_level)
            if d.has_phrases and not new_phrases:
                continue  # a phrase rule read back without phrases: leave it for a person to check
            want = _triggers(key, new_phrases, new_level)
            if _norm_triggers(rule) != want:
                fa.update_alert_rule(team.location_id, row["id"], {"triggers": want})
                if row["id"] not in changed:
                    changed.append(row["id"])
        return changed

    def _ensure_insights_hub(self, team: Team) -> None:
        ih = self._c.insights_hub
        setup = unwrap(ih.get_insights_hub_setup(team.location_id)) or {}
        access = setup.get("group_access") or []
        gid = team.groups.insights_hub_access
        if gid and gid not in access:
            if not access and not setup.get("connector_mappings"):
                ih.save_insights_hub_setup(team.location_id, {"connector_mappings": [], "group_access": [gid]})
            else:
                ih.add_groups(team.location_id, [gid])
        self._monitor_all_off(team.location_id)

    def _monitor_all_off(self, location_id: str) -> None:
        cfg = unwrap(self._c.insights_hub.get_insights_hub_config(location_id)) or {}
        if cfg.get("monitor_all_numbers"):
            self._c.insights_hub.update_insights_hub_config(location_id, {"monitor_all_numbers": False})

    # ------------------------------------------------------------------ connectors

    def _find_connector(self, location_id: str, cs: ConnectorSpec, name: str) -> Optional[Dict[str, Any]]:
        """The location's connector of this type for the same phone-system domain (best status first),
        else one of this type with this name."""
        conns = self._c.connectors
        rows = sorted(conns.iter_location_connectors(location_id), key=lambda x: _RANK.get(x.get("status"), 5))
        want_domain = str(cs.config.get("domain") or "").strip().lower()
        by_name = None
        for row in rows:
            if row.get("type") and row.get("type") != cs.type:
                continue
            detail = unwrap(conns.get_connector(location_id, row["id"])) or {}
            have_domain = str((detail.get("config") or {}).get("domain") or "").strip().lower()
            if want_domain and have_domain == want_domain:
                return detail
            if by_name is None and detail.get("name") == name:
                by_name = detail
        return by_name

    def _ensure_connector(self, team: Team, cs: ConnectorSpec, result: Optional[Customer]) -> Optional[BaseException]:
        """Find, repair or create the team's connector and record its status on the team. Returns the
        ConnectorError or ConnectorTimeoutError when it did not become active (the caller raises it at
        the end, once everything else is built), else None."""
        name = cs.name or f"{team.name} phone system"
        conns = self._c.connectors
        config = _Config(cs.config)  # sent as given; printed (and in tracebacks) with its secrets hidden
        found = self._find_connector(team.location_id, cs, name)
        label = f"connector:{team.name}"
        if found is not None:
            have = found.get("config") or {}
            unchanged = found.get("name") == name and all(
                have.get(k) == v for k, v in config.items() if k in have and not _is_secret(k))
            if found.get("status") in RUNNING and unchanged:
                if result is not None:
                    result.existing.append(label)
                self._set_conn(team, found)
                return None
            if found.get("status") == "connecting" and unchanged:
                # Found still settling (an earlier run stopped at "connectors"): check it again, and restart
                # it once if it does not settle in time.
                if result is not None:
                    result.existing.append(label)
                try:
                    conn = conns.wait_for_status(team.location_id, found["id"], (*RUNNING, "error"), cs.timeout,
                                                 raise_on_error=False)
                except ConnectorTimeoutError:
                    conn = {"status": "connecting"}
                try:
                    if conn.get("status") not in RUNNING:
                        conns.deactivate_connector(team.location_id, found["id"], timeout=cs.timeout)
                        conn = unwrap(conns.reactivate_connector(team.location_id, found["id"], timeout=cs.timeout))
                except (ConnectorError, ConnectorTimeoutError) as exc:
                    self._set_conn(team, exc.connector)
                    return exc
                self._set_conn(team, conn)
                return None
        try:
            if found is not None:
                # In error, stopped or changed: apply the settings (and key) given now, then restart.
                if result is not None:
                    result.existing.append(label)
                    result.existing.append(label + ":updated")
                conns.update_connector(team.location_id, found["id"], {"name": name, "config": config})
                if found.get("status") == "inactive":
                    conn = unwrap(conns.reactivate_connector(team.location_id, found["id"], timeout=cs.timeout))
                else:
                    conn = conns.wait_for_status(team.location_id, found["id"], (*RUNNING, "error"), cs.timeout,
                                                 raise_on_error=False)
                    if conn.get("status") == "error":
                        conns.deactivate_connector(team.location_id, found["id"], timeout=cs.timeout)
                        conn = unwrap(conns.reactivate_connector(team.location_id, found["id"], timeout=cs.timeout))
            else:
                if result is not None:
                    result.created.append(label)
                conn = unwrap(conns.create_connector(team.location_id, {"name": name, "type": cs.type,
                                                                        "config": config}, timeout=cs.timeout))
        except (ConnectorError, ConnectorTimeoutError) as exc:
            self._set_conn(team, exc.connector)  # recorded on the team; user lines need it active
            return exc
        self._set_conn(team, conn)
        if conn.get("status") == "error":
            return ConnectorError(conn)
        return None

    @staticmethod
    def _set_conn(team: Team, conn: Mapping[str, Any]) -> None:
        team.connector_id = conn.get("id")
        team.connector_status = conn.get("status")
        team.connector_state_reason = conn.get("state_reason")

    # ------------------------------------------------------------------ teams and alerts

    def add_team(self, customer: CustomerRef, team: TeamSpec, connector: ConnectorSpec, *,
                 alerts: Optional[AlertSettings] = None, reactivate: bool = False) -> Team:
        """Add a further team: its location, connector (required; give the key in full each time),
        groups, rules (copying the phrases and levels of the first team's rules, except where
        ``alerts`` sets them) and Insights Hub setup. The rules are created switched off."""
        _check_customer_ref(customer)
        _check_team_spec(team)
        _check_connector_local(connector, required=True)
        alerts = _check_alerts(alerts)
        self._require_admin()
        self._check_connector(connector, required=True)
        cust = self._resolve(customer)
        if cust.management is not None and team.name == cust.management.name:
            raise InvalidRequestError("That name is the Management location; name the team differently")
        self._vertical_id(team.vertical)
        settings = self._settings_from(alerts)
        first = next((t for t in cust.teams if t.name != team.name), None)
        new = Team(location_id="", name=team.name)
        failure: Optional[BaseException] = None
        run = self._run(new)
        try:
            run.step = "copy_alerts"
            if first is not None:
                self._live(first)
                for key, d in RULES.items():
                    rid = getattr(first.rules, key)
                    if rid is None:
                        continue
                    phr, lvl = _rule_settings(unwrap(self._c.first_alert.get_alert_rule(first.location_id, rid)) or {})
                    given_phr, given_lvl = settings[key]
                    settings[key] = (given_phr if given_phr is not None else (phr if d.has_phrases else None),
                                     given_lvl if given_lvl is not None else lvl)
            run.step = "location"
            made = self._ensure_location(cust.company_id, team.name, team, "team", reactivate, cust)
            new.location_id = made.location_id
            run.step = "connector"
            failure = self._ensure_connector(new, connector, cust)
            run.step = "groups"
            self._ensure_groups(new, cust)
            run.step = "rules"
            self._ensure_rules(new, settings, cust)
            run.step = "insights_hub"
            self._ensure_insights_hub(new)
            existing = next((i for i, t in enumerate(cust.teams) if t.location_id == new.location_id), None)
            if existing is None:
                cust.teams.append(new)
            else:
                cust.teams[existing] = new
            cust.pending = self._pending(cust)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        _raise_connector_failure([failure] if failure else [], new)
        return new

    def set_alerts(self, customer: CustomerRef, alerts: AlertSettings, *, team: Optional[TeamRef] = None) -> List[str]:
        """Create or update the three rules' phrases and sentiment levels on one team or on every team.
        Anything left as None is kept. Existing rules keep their on or off state; a rule created here
        (one that was pending its phrases) starts switched off: ``activate_alerts`` switches it on.
        Returns the ids of the rules created or changed."""
        _check_customer_ref(customer)
        _check_team_ref(team, required=False)
        if alerts is None:
            raise InvalidRequestError("alerts: required")
        alerts = _check_alerts(alerts)
        if all(getattr(alerts, k) is None for k in RULES):
            raise InvalidRequestError("alerts: sets nothing, give at least one AlertSetting")
        if isinstance(customer, Customer) and team is not None:
            self._team(customer, team)
        self._require_admin()
        cust = self._resolve(customer)
        teams = [self._live(t, ALERT_GROUPS) for t in self._teams(cust, team)]
        settings = self._settings_from(alerts)
        changed: List[str] = []
        run = self._run(changed)
        try:
            for t in teams:
                run.step = f"rules:{t.name}"
                changed.extend(self._ensure_rules(t, settings, None))
            cust.pending = self._pending(cust)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return changed

    def set_connector(self, customer: CustomerRef, connector: ConnectorSpec, *,
                      team: Optional[TeamRef] = None) -> List[Team]:
        """Attach a phone system to a customer created without one: the named team, or the first team
        and Management. Refuses (InvalidRequestError, before any write) where an active connector
        exists. Returns the teams it attached."""
        _check_customer_ref(customer)
        _check_team_ref(team, required=False)
        _check_connector_local(connector, required=True)
        if isinstance(customer, Customer) and team is not None:
            self._team(customer, team)
        self._require_admin()
        self._check_connector(connector, required=True)
        cust = self._resolve(customer)
        if team is not None:
            targets = [self._team(cust, team)]
        else:
            if not cust.teams:
                raise InvalidRequestError("This customer has no team")
            targets = [cust.teams[0]] + ([cust.management] if cust.management else [])
        todo: List[Team] = []
        for t in targets:
            name = connector.name or f"{t.name} phone system"
            found = self._find_connector(t.location_id, connector, name)
            active = [x for x in self._c.connectors.iter_location_connectors(t.location_id)
                      if x.get("status") in RUNNING]
            same = found is not None and found.get("status") in RUNNING and all(
                (found.get("config") or {}).get(k) == v for k, v in connector.config.items()
                if k in (found.get("config") or {}) and not _is_secret(k))
            if active and not same:
                raise InvalidRequestError(f"{t.name} already has an active connector")
            if same:
                self._set_conn(t, found)  # type: ignore[arg-type]
                continue  # already attached: nothing to do
            todo.append(t)
        run = self._run(targets)
        failures: List[BaseException] = []
        try:
            for t in todo:
                run.step = f"connector:{t.name}"
                failure = self._ensure_connector(t, connector, cust)
                if failure:
                    failures.append(failure)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        _raise_connector_failure(failures, targets)
        return targets

    def activate_alerts(self, customer: CustomerRef, *, team: Optional[TeamRef] = None) -> "AlertActivation":
        """Switch the rules on for every team. A team does not need a manager: its alerts then show in the
        app only, and the team is listed under ``no_manager`` with the alert groups that have none.

        Returns ``{"switched_on": [rule ids], "no_manager": [{"location_id", "team", "missing"}]}``."""
        _check_customer_ref(customer)
        _check_team_ref(team, required=False)
        if isinstance(customer, Customer) and team is not None:
            self._team(customer, team)
        self._require_admin()
        cust = self._resolve(customer)
        out: Dict[str, Any] = {"switched_on": [], "no_manager": []}
        people = self._index(cust)
        managers = {p.id for p in people.values() if p.license == "base_manager"}
        run = self._run(out, _to_activation)
        targets = [self._live(t) for t in self._teams(cust, team)]
        try:
            for t in targets:
                run.step = f"activate:{t.name}"
                missing = []
                for f in ALERT_GROUPS:
                    gid = getattr(t.groups, f)
                    members = set()
                    if gid:
                        grp = unwrap(self._c.groups.get_user_group(t.location_id, gid)) or {}
                        members = {m.get("id") for m in grp.get("members") or []}
                    if not members & managers:
                        missing.append(TEAM_GROUPS[f])
                if missing:
                    out["no_manager"].append({"location_id": t.location_id, "team": t.name, "missing": missing})
                for key in RULES:
                    rid = getattr(t.rules, key)
                    if not rid:
                        continue
                    rule = unwrap(self._c.first_alert.get_alert_rule(t.location_id, rid)) or {}
                    if not rule.get("enabled"):
                        self._c.first_alert.update_alert_rule(t.location_id, rid, {"enabled": True})
                        out["switched_on"].append(rid)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return _to_activation(out)

    # ------------------------------------------------------------------ people: reading

    def _index(self, cust: Customer, include_inactive: bool = False) -> Dict[str, _Person]:
        """Everyone at the customer's locations, with products and groups per location, lines and license."""
        c = self._c
        people: Dict[str, _Person] = {}
        for t in self._locations(cust):
            for r in c.users.iter_location_users(t.location_id):
                p = people.get(r["id"])
                if p is None:
                    p = people[r["id"]] = _Person(id=r["id"], email=r.get("email") or "", status=r.get("status"))
                p.locs[t.location_id] = {"products": set(r.get("enabled_products") or []),
                                         "groups": set(r.get("groups") or [])}
        for u in c.users.iter_company_users(cust.company_id):
            p = people.get(u.get("id"))
            if p is not None:
                p.department = u.get("department")
                p.status = u.get("status") or p.status
                p.invited_at = u.get("invited_at")
                p.invite_expires_at = u.get("invite_expires_at")
        if not include_inactive:
            people = {k: v for k, v in people.items() if v.active}
        for p in people.values():
            if p.active:
                p.mappings = unwrap(c.users.get_user_number_mappings(cust.company_id, p.id)) or []
            self._classify(cust, p)
        self._local.last_index = people  # what the latest read in this call saw (for Member.teams)
        return people

    def _current_teams(self, uid: str, fallback: List[str]) -> List[str]:
        """All of the person's teams as the latest read in this call saw them."""
        people = getattr(self._local, "last_index", None) or {}
        return list(people[uid].teams) if uid in people else fallback

    @staticmethod
    def _classify(cust: Customer, p: _Person) -> None:
        team_ids = [t.location_id for t in cust.teams]
        mgmt = cust.management.location_id if cust.management else None
        alert_names = {TEAM_GROUPS[f] for f in ALERT_GROUPS}
        p.teams = [lid for lid in team_ids if lid in p.locs]
        if _is_integration({"department": p.department}):
            p.license = "integration"
            return
        all_three = any(set(PRODUCT_KEYS) <= v["products"] for v in p.locs.values())
        in_alert_groups = any(p.locs[lid]["groups"] & alert_names for lid in p.teams)
        if all_three and mgmt in p.locs and in_alert_groups:
            p.license = "base_manager"
            return
        conn = {t.location_id: t.connector_id for t in cust.teams}
        own_line = any(conn.get(lid) and p.numbers(conn[lid]) for lid in p.teams)
        # After Call, and First Alert for the alerts assigned to them: in no alert group, so they see no
        # others. After Call alone is a Base User too (set up before 0.5.1).
        products_ok = p.teams and all(
            p.locs[lid]["products"] == {AFTER_CALL}
            or (p.locs[lid]["products"] == {AFTER_CALL, FIRST_ALERT} and not in_alert_groups) for lid in p.teams)
        if products_ok and own_line and mgmt not in p.locs:
            p.license = "base_user"
            return
        p.license = "other"

    @staticmethod
    def _member(p: _Person, **kw: Any) -> Member:
        return Member(user_id=p.id, email=p.email, license=p.license, teams=list(p.teams), lines=p.numbers(), **kw)

    def _person(self, cust: Customer, user_id: str, include_inactive: bool = False) -> Tuple[_Person, Dict[str, _Person]]:
        people = self._index(cust, include_inactive=include_inactive)
        p = people.get(user_id)
        if p is None:
            raise InvalidRequestError(f"User {user_id} is not at any of this customer's locations")
        return p, people

    @staticmethod
    def _holders(team: Team, people: Mapping[str, _Person], exclude: Iterable[str] = ()) -> List[_Person]:
        """People who hold a team's lines: its Base Managers and integration users."""
        skip = set(exclude)
        return [p for p in people.values() if p.active and p.id not in skip and team.location_id in p.teams
                and p.license in ("base_manager", "integration")]

    @staticmethod
    def _owned_line(p: _Person, team: Team) -> Optional[str]:
        """The team line this person owns: anyone active on the team, not a Base Manager or integration
        user, with After Call on there and exactly one number on its connector. A Base User normally;
        also someone read back as "other" (for example added to an alert group in the app), whose
        line is never taken away."""
        if (not p.active or p.license in ("base_manager", "integration") or not team.connector_id
                or team.location_id not in p.teams or AFTER_CALL not in p.locs[team.location_id]["products"]):
            return None
        nums = p.numbers(team.connector_id)
        return nums[0] if len(nums) == 1 else None

    @classmethod
    def _owners(cls, team: Team, people: Mapping[str, _Person], exclude: Iterable[str] = ()) -> Dict[str, str]:
        """user id -> the team line they own."""
        skip = set(exclude)
        out: Dict[str, str] = {}
        for p in people.values():
            if p.id in skip:
                continue
            line = cls._owned_line(p, team)
            if line is not None:
                out[p.id] = line
        return out

    @classmethod
    def _team_lines(cls, team: Team, people: Mapping[str, _Person], exclude: Iterable[str] = ()) -> List[str]:
        """A team's lines: the line of every person who owns one there (see _owned_line)."""
        return _uniq(cls._owners(team, people, exclude).values())

    def _check_existing(self, cust: Customer, email: str, target: str) -> None:
        """Refuse, before any write, to give an existing person a different license through an add_*
        helper: that would take away lines they hold. change_license converts Base Users and Base
        Managers. A person read back as "other" (for example one an earlier run of this helper left
        part-way) is accepted when the helper cannot take anything away from them."""
        found = self._c.users.find_user_by_email(cust.company_id, email)
        if found is None:
            return
        p = self._index(cust, include_inactive=True).get(found["id"])
        if p is None or not p.active or p.license == target:
            return
        mgmt = cust.management.location_id if cust.management else None
        if p.license == "other":
            nums = _uniq(p.numbers())
            if target == "base_user" and len(nums) <= 1 and mgmt not in p.locs:
                return
            if target == "base_manager" and (not nums or mgmt in p.locs):
                return
            if target == "integration" and not nums:
                return
        hint = ("use change_license" if target in ("base_user", "base_manager")
                and p.license in ("base_user", "base_manager") else "remove them first, or use another person")
        raise InvalidRequestError(f"{email} is already set up as {p.license!r}, not {target!r}: {hint}")

    def _emptied_groups(self, cust: Customer, people: Mapping[str, _Person], uid: str,
                        team_ids: Iterable[str]) -> List[str]:
        """Notes for the teams whose alert groups this person leaves with no Base Manager in them."""
        notes: List[str] = []
        p = people.get(uid)
        wanted = set(team_ids)
        for t in cust.teams:
            if p is None or t.location_id not in wanted or t.location_id not in p.locs:
                continue
            empty = []
            for f in ALERT_GROUPS:
                name = TEAM_GROUPS[f]
                if name not in p.locs[t.location_id]["groups"]:
                    continue
                if not any(q.id != uid and q.active and q.license == "base_manager" and t.location_id in q.locs
                           and name in q.locs[t.location_id]["groups"] for q in people.values()):
                    empty.append(name)
            if empty:
                notes.append(f"{t.name} has no Base Manager left in {', '.join(empty)}; its alerts were not changed.")
        return notes

    def list_members(self, customer: CustomerRef, *, license: Optional[str] = None,
                     team: Optional[TeamRef] = None) -> List[Member]:
        """Everyone active at the customer's locations, with license, teams and lines.

        ``license``: "base_user", "base_manager", "integration" or "other". A Base User has After Call
        and First Alert on (or After Call alone), is in no alert group and has their own line mapped; a Base Manager has all three products, is on Management and is in
        the alert groups of at least one team; an integration user is tagged as one; anyone else is
        "other", listed so it can be corrected."""
        _check_customer_ref(customer)
        _check_team_ref(team, required=False)
        if license is not None and license not in LICENSES:
            raise InvalidRequestError(f"license: one of {list(LICENSES)}")
        if isinstance(customer, Customer) and team is not None:
            self._team(customer, team)
        self._require_admin()
        return self._members(self._resolve(customer), license, team)

    def _members(self, cust: Customer, license: Optional[str], team: Optional[TeamRef]) -> List[Member]:
        lid = self._team(cust, team).location_id if team is not None else None
        out = []
        for p in self._index(cust).values():
            if license is not None and p.license != license:
                continue
            if lid is not None and lid not in p.teams:
                continue
            out.append(self._member(p))
        return out

    def license_report(self, customer: CustomerRef) -> "LicenseReport":
        """People by license and the number of teams (Management not counted)."""
        _check_customer_ref(customer)
        self._require_admin()
        cust = self._resolve(customer)
        members = self._members(cust, None, None)  # the customer is read once
        by: Dict[str, List[Member]] = {k: [] for k in LICENSES}
        for m in members:
            by[m.license].append(m)
        return LicenseReport(base_user=len(by["base_user"]), base_manager=len(by["base_manager"]),
                             integration=len(by["integration"]), other=len(by["other"]),
                             teams=len(cust.teams), members=by)

    # ------------------------------------------------------------------ people: low-level steps

    def _ensure_user(self, cust: Customer, person: PersonSpec, location_ids: Sequence[str]) -> Tuple[str, bool, Dict[str, Any]]:
        """Find or create the person (never emailing an invitation here) and make sure they are on
        ``location_ids``. Returns (id, created, company user)."""
        users = self._c.users
        found = users.find_user_by_email(cust.company_id, person.email)
        if found is None:
            body: Dict[str, Any] = {
                "email": person.email, "first_name": person.first_name, "last_name": person.last_name,
                "role": "frontline_user", "location_ids": list(location_ids),
                "send_invitation": False, "auth_method": person.auth_method,
            }
            if person.phone_number:
                body["phone_number"] = person.phone_number
            row = unwrap(users.create_company_user(cust.company_id, body)) or {}
            row.setdefault("status", "invited")
            return row["id"], True, row
        uid = found["id"]
        if found.get("status") == "deactivated":
            users.reactivate_company_user(cust.company_id, uid)
        detail = unwrap(users.get_company_user(cust.company_id, uid)) or {}
        if detail.get("role") != "frontline_user":
            raise InvalidRequestError(f"{person.email} has role {detail.get('role')}; licensed people are frontline users")
        self._add_locations(cust, uid, location_ids, detail)
        return uid, False, detail

    def _add_locations(self, cust: Customer, uid: str, location_ids: Sequence[str],
                       detail: Optional[Dict[str, Any]] = None) -> None:
        detail = detail if detail is not None else unwrap(self._c.users.get_company_user(cust.company_id, uid)) or {}
        have = [x.get("location_id") for x in detail.get("locations") or []]
        if any(lid not in have for lid in location_ids):
            self._c.users.update_company_user(cust.company_id, uid, {"location_ids": _uniq(have + list(location_ids))})

    def _remove_locations(self, cust: Customer, uid: str, location_ids: Sequence[str]) -> None:
        detail = unwrap(self._c.users.get_company_user(cust.company_id, uid)) or {}
        have = [x.get("location_id") for x in detail.get("locations") or []]
        keep = [x for x in have if x not in set(location_ids)]
        if keep != have:
            self._c.users.update_company_user(cust.company_id, uid, {"location_ids": keep})

    def _products_on(self, location_id: str, uid: str, keys: Iterable[str]) -> None:
        row = unwrap(self._c.users.get_location_user(location_id, uid)) or {}
        have = set(row.get("enabled_products") or [])
        for key in keys:
            if key not in have:
                self._c.products.enable_user_product(location_id, uid, key)

    def _products_off(self, location_id: str, uid: str, keys: Iterable[str]) -> None:
        row = unwrap(self._c.users.get_location_user(location_id, uid)) or {}
        have = set(row.get("enabled_products") or [])
        for key in keys:
            if key in have:
                self._c.products.disable_user_product(location_id, uid, key)

    def _join_groups(self, location_id: str, uid: str, group_ids: Iterable[str]) -> None:
        group_ids = list(group_ids)
        if any(not g for g in group_ids):
            raise InvalidRequestError("A group the person should join is missing; run create_customer again")
        want = list(group_ids)
        current = self._c.groups.user_group_ids(location_id, uid)
        if any(g not in current for g in want):
            self._c.groups.set_user_group_membership(location_id, uid, {"group_ids": _uniq(current + want)})

    def _leave_groups(self, location_id: str, uid: str, group_ids: Optional[Iterable[str]] = None) -> None:
        current = self._c.groups.user_group_ids(location_id, uid)
        keep = [] if group_ids is None else [g for g in current if g not in set(group_ids)]
        if keep != current:
            self._c.groups.set_user_group_membership(location_id, uid, {"group_ids": keep})

    def _email_off(self, location_id: str, uid: str, created: bool, status: Optional[str]) -> None:
        """Alert email off for a person the helpers create. Someone who has signed in keeps their own
        choice."""
        if not (created or status == "invited"):
            return
        prefs = self._c.first_alert.get_alert_notification_preferences(location_id, uid) or {}
        if ((prefs.get("emailNotifications") or {}).get("masterEnabled")) is not False:
            self._c.first_alert.set_alert_email_preferences(location_id, uid, {"masterEnabled": False, "alerts": []})

    def _set_mappings(self, cust: Customer, uid: str, mappings: List[Dict[str, Any]]) -> None:
        try:
            self._c.users.set_user_number_mappings(cust.company_id, uid, {"mappings": mappings})
        except (ValidationError, ConflictError) as exc:
            raise ExtensionMappingError(uid, exc) from exc

    def _map(self, cust: Customer, uid: str, connector_id: str, numbers: Sequence[str],
             current: Optional[List[Dict[str, Any]]] = None, replace: bool = True) -> None:
        """Set (``replace``) or add to the person's numbers on one connector; other connectors are kept."""
        current = current if current is not None else unwrap(self._c.users.get_user_number_mappings(cust.company_id, uid)) or []
        have = numbers_for(current, connector_id)
        target = list(numbers) if replace else _uniq(have + list(numbers))
        if target == have:
            return
        others = [m for m in current if m.get("connector_id") != connector_id]
        self._set_mappings(cust, uid, merge_mappings(others, connector_id, add=target))

    def _invite(self, cust: Customer, uid: str, invite: bool) -> bool:
        """The last step: email the invitation to a person who has none yet."""
        if not invite:
            return False
        detail = unwrap(self._c.users.get_company_user(cust.company_id, uid)) or {}
        if detail.get("status") != "invited" or detail.get("invited_at"):
            return False
        self._c.users.resend_invitation(cust.company_id, uid)
        return True

    def _fa_numbers(self, team: Team) -> List[str]:
        cfg = unwrap(self._c.first_alert.get_first_alert_config(team.location_id)) or {}
        return numbers_for(cfg.get("connector_mappings") or [], team.connector_id)

    def _ih_numbers(self, team: Team) -> List[str]:
        setup = unwrap(self._c.insights_hub.get_insights_hub_setup(team.location_id)) or {}
        return numbers_for(setup.get("connector_mappings") or [], team.connector_id)

    def _attach_line(self, cust: Customer, team: Team, line: str, people: Mapping[str, _Person],
                     exclude: Iterable[str] = ()) -> None:
        """A team line onto First Alert, Insights Hub and every holder of the team's lines."""
        assert team.connector_id
        if line not in self._fa_numbers(team):
            self._c.first_alert.add_monitored_numbers(team.location_id, team.connector_id, [line])
        if line not in self._ih_numbers(team):
            self._c.insights_hub.add_numbers(team.location_id, team.connector_id, [line])
        for h in self._holders(team, people, exclude):
            if line not in h.numbers(team.connector_id):
                self._map(cust, h.id, team.connector_id, [line], current=h.mappings, replace=False)

    def _release_line(self, cust: Customer, team: Team, line: str, people: Mapping[str, _Person],
                      leaving: str) -> bool:
        """Take a team line off its holders, First Alert and Insights Hub, unless another Base User at
        the team still holds it. Returns True when it was released."""
        if not team.connector_id:
            return False
        if line in self._owners(team, people, exclude=[leaving]).values():
            return False
        for h in self._holders(team, people, exclude=[leaving]):
            have = h.numbers(team.connector_id)
            if line in have:
                self._map(cust, h.id, team.connector_id, [n for n in have if n != line], current=h.mappings)
        if line in self._fa_numbers(team):
            self._c.first_alert.remove_monitored_numbers(team.location_id, team.connector_id, [line])
        if line in self._ih_numbers(team):
            self._c.insights_hub.remove_numbers(team.location_id, team.connector_id, [line])
        return True

    def _need_connector(self, team: Team) -> str:
        if not team.connector_id:
            raise InvalidRequestError(f"{team.name} has no connector: attach one with set_connector")
        return team.connector_id

    def _manager_setup(self, cust: Customer, uid: str, teams: List[Team], line: Optional[str],
                       company_reports: bool, created: bool, status: Optional[str], run: _Run) -> List[str]:
        """Management and each team: products, groups, alert email off, lines. Returns the lines held."""
        mgmt = cust.management
        assert mgmt is not None
        run.step = "products"
        for t in teams + [mgmt]:
            self._products_on(t.location_id, uid, PRODUCT_KEYS)
        run.step = "groups"
        for t in teams:
            self._join_groups(t.location_id, uid, [getattr(t.groups, f) for f in TEAM_GROUPS])
        if company_reports:
            self._join_groups(mgmt.location_id, uid, [mgmt.groups.weekly_reports])
        run.step = "alert_email"
        for t in teams:
            self._email_off(t.location_id, uid, created, status)
        run.step = "lines"
        people = self._index(cust)
        current = unwrap(self._c.users.get_user_number_mappings(cust.company_id, uid)) or []
        mappings = [dict(m) for m in current]
        if line:
            mappings = merge_mappings([m for m in mappings if m.get("connector_id") != mgmt.connector_id],
                                      self._need_connector(mgmt), add=_uniq(numbers_for(current, mgmt.connector_id) + [line]))
        for t in teams:
            if t.connector_id:
                lines = self._team_lines(t, people, exclude=[uid])
                mappings = merge_mappings(mappings, t.connector_id, add=lines)
        if not _same_mappings(mappings, current):
            self._set_mappings(cust, uid, mappings)
        return numbers_for(mappings)

    # ------------------------------------------------------------------ people: helpers

    def add_base_user(self, customer: CustomerRef, person: PersonSpec, *, team: TeamRef, line: str,
                      invite: bool = True) -> Member:
        """Add a Base User: created without an invitation, After Call on, First Alert on for the alerts
        assigned to them (they join no alert group, so they see no others), their line mapped on the
        team's connector and added to the team's First Alert and Insights Hub lines and to every Base
        Manager and integration user of the team, then the invitation (if ``invite``). If the line
        cannot be mapped, AccountError (cause ExtensionMappingError) is raised and no invitation is sent."""
        _check_customer_ref(customer)
        _check_person(person)
        _check_team_ref(team)
        line = _line(line)
        _check_invite(invite)
        if isinstance(customer, Customer):
            self._team(customer, team)
        self._require_admin()
        cust = self._resolve(customer)
        t = self._team(cust, team)
        self._need_connector(t)
        self._check_existing(cust, person.email, "base_user")
        result = Member(user_id="", email=person.email, license="base_user", teams=[t.location_id], lines=[line])
        run = self._run(result)
        try:
            run.step = "monitor_all"
            self._monitor_all_off(t.location_id)
            run.step = "user"
            uid, created, detail = self._ensure_user(cust, person, [t.location_id])
            result.user_id, result.created = uid, created
            run.step = "products"
            self._products_on(t.location_id, uid, BASE_USER_PRODUCTS)
            run.step = "alert_email"
            self._email_off(t.location_id, uid, created, detail.get("status"))
            run.step = "line"
            self._map(cust, uid, t.connector_id, [line])  # type: ignore[arg-type]
            run.step = "team_lines"
            self._attach_line(cust, t, line, self._index(cust), exclude=[uid])
            run.step = "invitation"
            result.invited = self._invite(cust, uid, invite)
            result.teams = self._current_teams(uid, result.teams)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return result

    def add_base_manager(self, customer: CustomerRef, person: PersonSpec, *, teams: Sequence[TeamRef],
                         line: Optional[str] = None, company_reports: bool = False, invite: bool = True) -> Member:
        """Add a Base Manager on each team and on Management: all three products; their own line at
        Management (if ``line``); every Base User line of each team; the three alert groups, Insights
        Hub Access and Insights Hub Weekly Reports of each team (and the company-wide weekly reports
        group with ``company_reports=True``); alert email off. The invitation is sent last."""
        _check_customer_ref(customer)
        _check_person(person)
        teams = _list(teams, "teams")
        if not teams:
            raise InvalidRequestError("teams: a list of one or more teams")
        for x in teams:
            _check_team_ref(x)
        own = _line(line) if line is not None else None
        _check_invite(invite)
        _check_bool(company_reports, "company_reports")
        if isinstance(customer, Customer):
            for x in teams:
                self._team(customer, x)
        self._require_admin()
        cust = self._resolve(customer)
        ts = _dedupe_teams([self._team(cust, x) for x in teams])
        if cust.management is None:
            raise InvalidRequestError("This customer has no Management location: run create_customer again")
        for t in ts:
            self._live(t, TEAM_GROUPS)
        if company_reports:
            self._live(cust.management, ["weekly_reports"])
        if own:
            self._need_connector(cust.management)
        self._check_existing(cust, person.email, "base_manager")
        result = Member(user_id="", email=person.email, license="base_manager", teams=[t.location_id for t in ts])
        run = self._run(result)
        try:
            run.step = "monitor_all"
            for t in ts:
                self._monitor_all_off(t.location_id)
            run.step = "user"
            uid, created, detail = self._ensure_user(cust, person, [t.location_id for t in ts] + [cust.management.location_id])
            result.user_id, result.created = uid, created
            result.lines = self._manager_setup(cust, uid, ts, own, company_reports, created, detail.get("status"), run)
            result.teams = self._current_teams(uid, result.teams)  # every team they run, not only these
            run.step = "invitation"
            result.invited = self._invite(cust, uid, invite)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return result

    def add_integration_user(self, customer: CustomerRef, person: PersonSpec, *, invite: bool = True) -> Member:
        """Add the customer's integration (data-reading) user across every team: password sign-in,
        tagged ``department: "integration"``, all three products, the alert groups and Insights Hub
        Access, alert email off, every team's lines. Later Base Users' lines are added to it. The
        company needs MFA off (``CustomerSpec.mfa_off``, deprecated) for it to sign in with a password.
        Conversation reads are available with the user's own key: the integration user creates its own
        API key on the web app's API Keys page, and ``Client(api_key=...)`` with that key reads what the
        user can (calls, transcripts, tasks, alerts, Insights). Its email and password still work for
        reads until 31 March 2027 (deprecated)."""
        _check_customer_ref(customer)
        _check_person(person)
        if person.auth_method != "password":
            raise InvalidRequestError("person.auth_method: an integration user signs in with a password, set 'password'")
        _check_invite(invite)
        self._require_admin()
        cust = self._resolve(customer)
        if not cust.teams:
            raise InvalidRequestError("This customer has no team")
        for t in cust.teams:
            self._live(t, ALERT_GROUPS + ("insights_hub_access",))
        self._check_existing(cust, person.email, "integration")
        result = Member(user_id="", email=person.email, license="integration",
                        teams=[t.location_id for t in cust.teams])
        run = self._run(result)
        try:
            run.step = "user"
            uid, created, detail = self._ensure_user(cust, person, [t.location_id for t in cust.teams])
            result.user_id, result.created = uid, created
            run.step = "tag"
            detail = unwrap(self._c.users.get_company_user(cust.company_id, uid)) or {}
            if not _is_integration(detail):
                self._c.users.update_company_user(cust.company_id, uid, {"department": INTEGRATION_DEPARTMENT})
            run.step = "products"
            for t in cust.teams:
                self._products_on(t.location_id, uid, PRODUCT_KEYS)
            run.step = "groups"
            for t in cust.teams:
                self._join_groups(t.location_id, uid, [getattr(t.groups, f) for f in ALERT_GROUPS + ("insights_hub_access",)])
            run.step = "alert_email"
            for t in cust.teams:
                self._email_off(t.location_id, uid, created, detail.get("status"))
            run.step = "lines"
            people = self._index(cust)
            current = people[uid].mappings if uid in people else []
            mappings = [dict(m) for m in current]
            for t in cust.teams:
                if t.connector_id:
                    mappings = merge_mappings(mappings, t.connector_id, add=self._team_lines(t, people, exclude=[uid]))
            if not _same_mappings(mappings, current):
                self._set_mappings(cust, uid, mappings)
            result.lines = numbers_for(mappings)
            run.step = "invitation"
            result.invited = self._invite(cust, uid, invite)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return result

    def change_license(self, customer: CustomerRef, user_id: str, to: str, *,
                       teams: Optional[Sequence[TeamRef]] = None, line: Optional[str] = None) -> Member:
        """Base User to Base Manager (``to="base_manager"``): their own line moves to Management and they
        get the products, team lines and groups of ``teams`` (default: their teams); teams they were on
        and that are not in ``teams`` are left.
        Base Manager to Base User (``to="base_user"``): groups, team lines, Insights Hub and
        Management are removed; they keep After Call, and First Alert for the alerts assigned to them; they keep one team (``teams[0]``, default their first) and their own
        line (``line``, default their Management line), which is added to that team's lists.

        Safe to run again, also after an AccountError: a person part-way through the change is
        recognised and the change continues. Until it completes, ``result.lines`` and ``result.teams``
        hold what the person had before. Open tasks: as for move_user."""
        _check_customer_ref(customer)
        _check_user_id(user_id)
        if to not in ("base_user", "base_manager"):
            raise InvalidRequestError('to: "base_user" or "base_manager"')
        if teams is not None:
            teams = _list(teams, "teams")
            if not teams:
                raise InvalidRequestError("teams: a list of one or more teams")
            for x in teams:
                _check_team_ref(x)
            if isinstance(customer, Customer):
                for x in teams:
                    self._team(customer, x)
        if line is not None:
            _line(line)
        self._require_admin()
        cust = self._resolve(customer)
        if cust.management is None:
            raise InvalidRequestError("This customer has no Management location: run create_customer again")
        p, people = self._person(cust, user_id)
        if p.license not in ("base_user", "base_manager", "other"):
            raise InvalidRequestError(f"User {user_id} is {p.license!r}; only Base Users and Base Managers change license")
        ts = _dedupe_teams([self._team(cust, x) for x in teams]) if teams else \
            [t for t in cust.teams if t.location_id in p.teams]
        if not ts:
            raise InvalidRequestError("teams: the person is on no team; pass teams")
        if to == "base_manager":
            for t in ts:
                self._live(t, TEAM_GROUPS)
        result = self._member(p)
        run = self._run(result)
        try:
            if to == "base_manager":
                self._to_manager(cust, p, people, ts, line, run, result)
            else:
                self._to_user(cust, p, people, ts[0], line, run, result)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return result

    def _to_manager(self, cust: Customer, p: _Person, people: Mapping[str, _Person], ts: List[Team],
                    line: Optional[str], run: _Run, result: Member) -> None:
        mgmt = cust.management
        assert mgmt is not None
        # The person's own line: on Management already, or a number on a team connector that no one else
        # owns there (their Base User line).
        stray: List[Tuple[Team, str]] = []
        for t in cust.teams:
            if t.connector_id:
                lines = self._team_lines(t, people, exclude=[p.id])
                stray += [(t, n) for n in p.numbers(t.connector_id) if n not in lines]
        mg_nums = p.numbers(mgmt.connector_id) if mgmt.connector_id else []
        own = _line(line) if line is not None else (mg_nums[0] if mg_nums else (stray[0][1] if stray else None))
        if own:
            self._need_connector(mgmt)
        keep_ids = {t.location_id for t in ts}
        former = [t for t in cust.teams if t.location_id in p.locs and t.location_id not in keep_ids]
        notes = self._emptied_groups(cust, people, p.id, [t.location_id for t in former])
        # Products and groups first: from here on the person reads back as a Base Manager.
        run.step = "locations"
        self._add_locations(cust, p.id, [t.location_id for t in ts] + [mgmt.location_id])
        run.step = "products"
        for t in ts + [mgmt]:
            self._products_on(t.location_id, p.id, PRODUCT_KEYS)
        run.step = "groups"
        for t in ts:
            self._join_groups(t.location_id, p.id, [getattr(t.groups, f) for f in TEAM_GROUPS])
        run.step = "alert_email"
        status = (unwrap(self._c.users.get_company_user(cust.company_id, p.id)) or {}).get("status")
        for t in ts:
            self._email_off(t.location_id, p.id, False, status)
        run.step = "monitor_all"
        for t in ts:
            self._monitor_all_off(t.location_id)
        run.step = "release_line"
        for t, n in stray:
            self._release_line(cust, t, n, people, leaving=p.id)
        run.step = "lines"  # one write: the own line moves to Management, the teams' lines are set
        mappings = merge_mappings([], mgmt.connector_id, add=[own]) if own else []  # type: ignore[arg-type]
        for t in ts:
            if t.connector_id:
                mappings = merge_mappings(mappings, t.connector_id, add=self._team_lines(t, people, exclude=[p.id]))
        if not _same_mappings(mappings, p.mappings):
            self._set_mappings(cust, p.id, mappings)
        run.step = "former_teams"
        for t in former:
            self._leave_groups(t.location_id, p.id)
        self._remove_locations(cust, p.id, [t.location_id for t in former])
        result.license, result.teams, result.lines = "base_manager", [t.location_id for t in ts], numbers_for(mappings)
        result.notes.extend(notes)

    def _to_user(self, cust: Customer, p: _Person, people: Mapping[str, _Person], keep: Team,
                 line: Optional[str], run: _Run, result: Member) -> None:
        mgmt = cust.management
        assert mgmt is not None
        self._need_connector(keep)
        mg_nums = p.numbers(mgmt.connector_id) if mgmt.connector_id else []
        lines = self._team_lines(keep, people, exclude=[p.id])
        mine = [n for n in p.numbers(keep.connector_id) if n not in lines]
        own = _line(line) if line is not None else (mg_nums[0] if mg_nums else (mine[0] if mine else None))
        if not own:
            raise InvalidRequestError("line: this manager has no own line at Management; pass line")
        notes = self._emptied_groups(cust, people, p.id, p.teams)
        others = [t.location_id for t in self._locations(cust) if t.location_id != keep.location_id and t.location_id in p.locs]
        run.step = "groups"
        for t in self._locations(cust):
            if t.location_id in p.locs:
                self._leave_groups(t.location_id, p.id)
        run.step = "products"
        self._products_off(keep.location_id, p.id, [INSIGHTS_HUB])
        self._products_on(keep.location_id, p.id, BASE_USER_PRODUCTS)
        run.step = "monitor_all"
        self._monitor_all_off(keep.location_id)
        run.step = "lines"  # one write: only their own line, on the team's connector
        target = merge_mappings([], keep.connector_id, add=[own])  # type: ignore[arg-type]
        if not _same_mappings(target, p.mappings):
            self._set_mappings(cust, p.id, target)
        run.step = "team_lines"
        self._attach_line(cust, keep, own, people, exclude=[p.id])
        run.step = "locations"
        self._add_locations(cust, p.id, [keep.location_id])
        self._remove_locations(cust, p.id, others)
        result.license, result.teams, result.lines = "base_user", [keep.location_id], [own]
        result.notes.extend(notes)

    def move_user(self, customer: CustomerRef, user_id: str, *, from_team: TeamRef, to_team: TeamRef) -> Member:
        """Move a Base User (membership and line) to another team, or swap one of a Base Manager's teams
        for another. Calls captured before the move stay with the old team (``Member.notes`` says so).
        Safe to run again, also after an AccountError: the move continues.

        If they still hold open tasks at a location they leave, the platform refuses the last step: AccountError
        whose cause is ConflictError (OPEN_TASKS_AT_REMOVED_LOCATIONS). Finish with client.users.update_company_user, sending the
        `location_ids` to keep and `open_task_handoffs` for the locations they leave."""
        _check_customer_ref(customer)
        _check_user_id(user_id)
        _check_team_ref(from_team)
        _check_team_ref(to_team)
        if (from_team.location_id if isinstance(from_team, Team) else from_team) == \
                (to_team.location_id if isinstance(to_team, Team) else to_team):
            raise InvalidRequestError("from_team and to_team are the same team")
        if isinstance(customer, Customer):
            if self._team(customer, from_team).location_id == self._team(customer, to_team).location_id:
                raise InvalidRequestError("from_team and to_team are the same team")
        self._require_admin()
        cust = self._resolve(customer)
        src, dst = self._team(cust, from_team), self._team(cust, to_team)
        if src.location_id == dst.location_id:
            raise InvalidRequestError("from_team and to_team are the same team")
        p, people = self._person(cust, user_id)
        note = f"Call history stays with {src.name}: calls captured before the move remain there."
        result = self._member(p, notes=[note])
        if src.location_id not in p.teams and dst.location_id in p.teams:
            return result  # already moved
        if src.location_id not in p.teams:
            raise InvalidRequestError(f"User {user_id} is not on {src.name}")
        if p.license == "integration":
            raise InvalidRequestError(f"User {user_id} is an integration user; it is on every team already")
        if p.license == "base_manager":
            self._live(dst, TEAM_GROUPS)
        run = self._run(result)
        try:
            if p.license == "base_manager":
                self._move_manager(cust, p, people, src, dst, run, result)
            else:  # a Base User, or one an earlier run left part-way ("other")
                self._need_connector(dst)
                nums = _uniq((p.numbers(src.connector_id) if src.connector_id else []) + p.numbers(dst.connector_id))
                if len(nums) != 1:
                    raise InvalidRequestError("A Base User holds exactly one line; fix it with change_line first")
                line = nums[0]
                run.step = "monitor_all"
                for t in (src, dst):
                    self._monitor_all_off(t.location_id)
                run.step = "release_line"
                self._release_line(cust, src, line, people, leaving=p.id)
                run.step = "locations"
                self._add_locations(cust, p.id, [dst.location_id])
                run.step = "products"
                self._products_on(dst.location_id, p.id, BASE_USER_PRODUCTS)
                run.step = "alert_email"
                status = (unwrap(self._c.users.get_company_user(cust.company_id, p.id)) or {}).get("status")
                self._email_off(dst.location_id, p.id, False, status)
                run.step = "line"
                target = merge_mappings([m for m in p.mappings if m.get("connector_id") != src.connector_id],
                                        dst.connector_id, add=[line])  # type: ignore[arg-type]
                if not _same_mappings(target, p.mappings):
                    self._set_mappings(cust, p.id, target)
                run.step = "team_lines"  # read again: the release above changed the holders' lines
                self._attach_line(cust, dst, line, self._index(cust), exclude=[p.id])
                run.step = "leave_team"
                self._remove_locations(cust, p.id, [src.location_id])
                result.teams, result.lines = [dst.location_id], [line]
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return result

    def _move_manager(self, cust: Customer, p: _Person, people: Mapping[str, _Person], src: Team, dst: Team,
                      run: _Run, result: Member) -> None:
        notes = self._emptied_groups(cust, people, p.id, [src.location_id])
        # Join the new team first, so the person always reads back as a Base Manager.
        run.step = "locations"
        self._add_locations(cust, p.id, [dst.location_id])
        run.step = "products"
        self._products_on(dst.location_id, p.id, PRODUCT_KEYS)
        run.step = "groups"
        self._join_groups(dst.location_id, p.id, [getattr(dst.groups, f) for f in TEAM_GROUPS])
        run.step = "alert_email"
        status = (unwrap(self._c.users.get_company_user(cust.company_id, p.id)) or {}).get("status")
        self._email_off(dst.location_id, p.id, False, status)
        run.step = "monitor_all"
        for t in (src, dst):
            self._monitor_all_off(t.location_id)
        run.step = "lines"
        mappings = [dict(m) for m in p.mappings if m.get("connector_id") != src.connector_id]
        if dst.connector_id:
            mappings = merge_mappings(mappings, dst.connector_id, add=self._team_lines(dst, people, exclude=[p.id]))
        if not _same_mappings(mappings, p.mappings):
            self._set_mappings(cust, p.id, mappings)
        run.step = "leave_team"
        if src.location_id in p.locs:
            self._leave_groups(src.location_id, p.id)
        self._remove_locations(cust, p.id, [src.location_id])
        result.teams = _uniq([x for x in p.teams if x != src.location_id] + [dst.location_id])
        result.lines = numbers_for(mappings)
        result.notes.extend(notes)

    def change_line(self, customer: CustomerRef, user_id: str, old: str, new: str) -> Member:
        """Change a person's own line from ``old`` to ``new``.

        A Base User: their mapping, and the team's First Alert and Insights Hub lists and holders, where
        ``old`` is released only when no other Base User of the team still holds it. A Base Manager:
        their own line at Management only; a team line belongs to the Base User who holds it, so
        ``old`` must be the manager's own line."""
        _check_customer_ref(customer)
        _check_user_id(user_id)
        old, new = _line(old, "old"), _line(new, "new")
        if old == new:
            raise InvalidRequestError("old, new: they are the same line")
        self._require_admin()
        cust = self._resolve(customer)
        p, people = self._person(cust, user_id)
        result = self._member(p)
        mgmt = cust.management
        if p.license == "integration":
            raise InvalidRequestError("An integration user holds every line; it has no line of its own")
        if p.license == "base_manager":
            mine = p.numbers(mgmt.connector_id) if mgmt and mgmt.connector_id else []
            if old not in mine and new not in mine:
                raise InvalidRequestError(f"{old} is not this manager's own line; a team line changes with "
                                          "the Base User who holds it")
            run = self._run(result)
            try:
                run.step = "line"
                if old in mine:
                    self._map(cust, p.id, mgmt.connector_id, _uniq([new if n == old else n for n in mine]),  # type: ignore[union-attr,arg-type]
                              current=p.mappings)
                    result.lines = [new if n == old else n for n in result.lines]
            except (IntelligenceCloudError, httpx.HTTPError) as exc:
                self._stop(run, exc)
            return result
        team = next((t for t in cust.teams if t.connector_id and t.location_id in p.teams
                     and (old in p.numbers(t.connector_id) or new in p.numbers(t.connector_id))), None)
        if team is None:
            raise InvalidRequestError(f"{old} is not one of this person's lines")
        cid = team.connector_id
        shared = old in self._owners(team, people, exclude=[p.id]).values()
        run = self._run(result)
        try:
            run.step = "monitor_all"
            self._monitor_all_off(team.location_id)
            run.step = "line"
            nums = p.numbers(cid)
            if old in nums:
                self._map(cust, p.id, cid, _uniq([new if n == old else n for n in nums]), current=p.mappings)  # type: ignore[arg-type]
                result.lines = _uniq([new if n == old else n for n in result.lines])

            def swap(have: List[str]) -> List[str]:
                out = list(have) if shared else [n for n in have if n != old]
                return out if new in out else out + [new]
            run.step = "team_lines"
            for h in self._holders(team, people, exclude=[p.id]):
                have = h.numbers(cid)
                if swap(have) != have:
                    self._map(cust, h.id, cid, swap(have), current=h.mappings)  # type: ignore[arg-type]
            for getter, setter in ((self._fa_numbers, self._c.first_alert.set_monitored_numbers),
                                   (self._ih_numbers, self._c.insights_hub.set_numbers)):
                have = getter(team)
                if swap(have) != have:
                    setter(team.location_id, cid, swap(have))
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return result

    def remove_user(self, customer: CustomerRef, user_id: str, *, keep_lines: bool = False) -> "RemovalSummary":
        """Take the person out of every group, release a Base User's line (unless ``keep_lines``, and only
        when no other Base User of the team holds it), clear their lines, then deactivate them. Removing
        a Base Manager or an integration user never takes a line off anyone else. ``notes`` names any
        team whose alert groups are left with no Base Manager (its alerts are not changed)."""
        _check_customer_ref(customer)
        _check_user_id(user_id)
        _check_bool(keep_lines, "keep_lines")
        self._require_admin()
        cust = self._resolve(customer)
        p, people = self._person(cust, user_id, include_inactive=True)
        if not p.active:
            p.mappings = unwrap(self._c.users.get_user_number_mappings(cust.company_id, p.id)) or []
            self._classify(cust, p)
        out: Dict[str, Any] = {"user_id": user_id, "license": p.license, "released_lines": [], "deactivated": False,
                               "notes": self._emptied_groups(cust, people, p.id, p.teams) if p.active else []}
        run = self._run(out, _to_removal)
        try:
            run.step = "groups"
            for t in self._locations(cust):
                if t.location_id in p.locs:
                    self._leave_groups(t.location_id, p.id)
            run.step = "release_lines"
            if p.license == "base_user" and not keep_lines:
                for t in cust.teams:
                    if t.location_id in p.teams and t.connector_id:
                        for n in p.numbers(t.connector_id):
                            if self._release_line(cust, t, n, people, leaving=p.id):
                                out["released_lines"].append(n)
            run.step = "lines"
            if p.mappings:
                self._set_mappings(cust, p.id, [])
            run.step = "deactivate"
            if p.active:
                try:
                    self._c.users.deactivate_company_user(cust.company_id, p.id)
                    out["deactivated"] = True
                except ConflictError:
                    pass  # already deactivated
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return _to_removal(out)

    def send_invitations(self, customer: CustomerRef, *, user_ids: Optional[Sequence[str]] = None) -> List[str]:
        """Email invitations to people who have not signed in. Without ``user_ids``: everyone who was
        never sent one, or whose invitation has expired. With ``user_ids``: re-send to those of them who
        have not signed in. Returns the ids invited."""
        _check_customer_ref(customer)
        if user_ids is not None:
            user_ids = _list(user_ids, "user_ids")
            for u in user_ids:
                _check_user_id(u)
        self._require_admin()
        cust = self._resolve(customer)
        now = datetime.now(timezone.utc)
        wanted = set(user_ids) if user_ids is not None else None
        sent: List[str] = []
        run = self._run(sent)
        try:
            for p in self._index(cust).values():
                if p.status != "invited":
                    continue
                if wanted is not None:
                    if p.id not in wanted:
                        continue
                elif p.invited_at and not _expired(p.invite_expires_at, now):
                    continue
                run.step = f"invite:{p.id}"
                self._c.users.resend_invitation(cust.company_id, p.id)
                sent.append(p.id)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return sent

    # ------------------------------------------------------------------ lines

    def sync_lines(self, customer: CustomerRef, *, dry_run: bool = False) -> "LineSyncReport":
        """Make the line lists match the people: every Base User's line is on their team's First Alert
        and Insights Hub lists and on its holders; Base Managers and integration users hold exactly
        their teams' lines on each team's connector; nothing else is listed. ``dry_run=True`` returns the
        changes without making them.

        Anyone with After Call on and exactly one line on a team's connector owns that line, also when
        they read back as "other" (listed under ``"other"``): their line is never released.

        Returns ``{"teams": {location_id: {"team", "lines", "other", "first_alert", "insights_hub",
        "holders"}}, "applied"}``."""
        _check_customer_ref(customer)
        _check_bool(dry_run, "dry_run")
        self._require_admin()
        cust = self._resolve(customer)
        people = self._index(cust)
        diff: Dict[str, Any] = {"teams": {}, "applied": False}
        plans = []
        for t in cust.teams:
            if not t.connector_id:
                continue
            owners = self._owners(t, people)
            lines = _uniq(owners.values())
            fa, ih = self._fa_numbers(t), self._ih_numbers(t)
            d: Dict[str, Any] = {
                "team": t.name, "lines": lines,
                # people who own a line here but read back as "other" (their line is kept; correct them)
                "other": [uid for uid in owners if people[uid].license == "other"],
                "first_alert": {"add": [n for n in lines if n not in fa], "remove": [n for n in fa if n not in lines]},
                "insights_hub": {"add": [n for n in lines if n not in ih], "remove": [n for n in ih if n not in lines]},
                "holders": {},
            }
            for h in self._holders(t, people):
                have = h.numbers(t.connector_id)
                add, remove = [n for n in lines if n not in have], [n for n in have if n not in lines]
                if add or remove:
                    d["holders"][h.id] = {"add": add, "remove": remove}
            diff["teams"][t.location_id] = d
            plans.append((t, lines, d))
        if dry_run:
            return _to_sync(diff)
        run = self._run(diff, _to_sync)
        try:
            for t, lines, d in plans:
                run.step = f"sync:{t.name}"
                self._monitor_all_off(t.location_id)
                for uid in d["holders"]:
                    self._map(cust, uid, t.connector_id, lines, current=people[uid].mappings)  # type: ignore[arg-type]
                if d["first_alert"]["add"] or d["first_alert"]["remove"]:
                    self._c.first_alert.set_monitored_numbers(t.location_id, t.connector_id, lines)
                if d["insights_hub"]["add"] or d["insights_hub"]["remove"]:
                    self._c.insights_hub.set_numbers(t.location_id, t.connector_id, lines)
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        diff["applied"] = True
        return _to_sync(diff)

    # ------------------------------------------------------------------ offboarding

    def offboard_customer(self, customer: CustomerRef, *, deactivate_company: bool = True) -> "OffboardSummary":
        """Stop everything for a customer who leaves, at every team and at Management, in this order:
        pause each After Call webhook (its address is kept; it can't be deleted), clear each First Alert
        webhook, stop each connector (ends the phone-system subscription), deactivate the integration
        users, then deactivate the company. Ask your Tresic contact about retention of the customer's data."""
        _check_customer_ref(customer)
        _check_bool(deactivate_company, "deactivate_company")
        self._require_admin()
        cust = self._resolve(customer)
        c = self._c
        out: Dict[str, Any] = {"webhooks_paused": [], "first_alert_webhooks_cleared": [],
                               "connectors_deactivated": [], "integration_users_deactivated": [],
                               "company_deactivated": False}
        run = self._run(out, _to_offboard)
        try:
            locs = self._locations(cust)
            run.step = "webhooks"
            for t in locs:
                # The After Call automation routes on purpose: they answer on every platform until their
                # removal (no sooner than 5 April 2027), and they pause the same webhook the new routes show.
                with quiet_deprecations():
                    hook = c.intelligence.get_after_call_webhook(t.location_id) or {}
                    if hook.get("webhook_url") and hook.get("enabled"):
                        c.intelligence.set_after_call_webhook(t.location_id, hook["webhook_url"], enabled=False)
                        out["webhooks_paused"].append(t.location_id)
                if c.intelligence.get_first_alert_webhook(t.location_id):
                    c.intelligence.set_first_alert_webhook(t.location_id, None)
                    out["first_alert_webhooks_cleared"].append(t.location_id)
            run.step = "connectors"
            for t in locs:
                for row in c.connectors.iter_location_connectors(t.location_id):
                    if row.get("status") in ("inactive", "deactivating"):
                        continue
                    try:
                        c.connectors.deactivate_connector(t.location_id, row["id"])
                    except ConflictError:
                        continue  # already inactive
                    out["connectors_deactivated"].append(row["id"])
            run.step = "integration_users"
            for p in self._index(cust).values():
                if p.license != "integration":
                    continue
                try:
                    c.users.deactivate_company_user(cust.company_id, p.id)
                except ConflictError:
                    continue
                out["integration_users_deactivated"].append(p.id)
            run.step = "company"
            if deactivate_company:
                company = unwrap(c.companies.get_company(cust.company_id)) or {}
                if company.get("is_active", True):
                    try:
                        c.companies.deactivate_company(cust.company_id)
                        out["company_deactivated"] = True
                    except ConflictError:
                        pass  # already inactive
        except (IntelligenceCloudError, httpx.HTTPError) as exc:
            self._stop(run, exc)
        return _to_offboard(out)


# ---------------------------------------------------------------------- result types


def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


class _ReadAsDict:
    """Read access by key, as the plain dicts of 0.2.x: ``result["switched_on"]``, ``"key" in result``,
    ``result.get(...)``. A result also equals a dict with the same content."""

    def __getitem__(self, key: str) -> Any:
        if key in self.keys():
            return getattr(self, key)
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return key in self.keys()

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key) if key in self.keys() else default

    def keys(self) -> List[str]:
        return [f.name for f in dataclasses.fields(self)]  # type: ignore[arg-type]

    def to_dict(self) -> Dict[str, Any]:
        """A plain-dict copy, nested results included."""
        return _plain(self)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Mapping) or type(other) is type(self):
            return _plain(self) == _plain(other)
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]


@dataclass(frozen=True, eq=False)
class NoManagerTeam(_ReadAsDict):
    location_id: str
    team: str
    missing: List[str]


@dataclass(frozen=True, eq=False)
class AlertActivation(_ReadAsDict):
    """What ``activate_alerts`` did: the rule ids it switched on, and the teams whose alert groups have no
    Base Manager (their alerts show in the app only)."""

    switched_on: List[str] = field(default_factory=list)
    no_manager: List[NoManagerTeam] = field(default_factory=list)


@dataclass(frozen=True, eq=False)
class LineDiff(_ReadAsDict):
    add: List[str] = field(default_factory=list)
    remove: List[str] = field(default_factory=list)


@dataclass(frozen=True, eq=False)
class TeamLines(_ReadAsDict):
    team: str
    lines: List[str]
    other: List[str]  # people who own a line here but read back as "other"
    first_alert: LineDiff
    insights_hub: LineDiff
    holders: Dict[str, LineDiff]  # user id -> changes to their lines on this team's connector


@dataclass(frozen=True, eq=False)
class LineSyncReport(_ReadAsDict):
    """What ``sync_lines`` found (and changed unless ``applied`` is False): per team, by location id."""

    teams: Dict[str, TeamLines] = field(default_factory=dict)
    applied: bool = False


@dataclass(frozen=True, eq=False)
class LicenseReport(_ReadAsDict):
    base_user: int
    base_manager: int
    integration: int
    other: int
    teams: int  # Management not counted
    members: Dict[str, List[Member]]  # by license


@dataclass(frozen=True, eq=False)
class RemovalSummary(_ReadAsDict):
    user_id: str
    license: str
    released_lines: List[str] = field(default_factory=list)
    deactivated: bool = False
    notes: List[str] = field(default_factory=list)


@dataclass(frozen=True, eq=False)
class OffboardSummary(_ReadAsDict):
    webhooks_paused: List[str] = field(default_factory=list)
    first_alert_webhooks_cleared: List[str] = field(default_factory=list)
    connectors_deactivated: List[str] = field(default_factory=list)
    integration_users_deactivated: List[str] = field(default_factory=list)
    company_deactivated: bool = False


def _to_activation(d: Mapping[str, Any]) -> AlertActivation:
    return AlertActivation(switched_on=list(d["switched_on"]),
                           no_manager=[NoManagerTeam(**x) for x in d["no_manager"]])


def _to_sync(d: Mapping[str, Any]) -> LineSyncReport:
    teams = {}
    for lid, t in d["teams"].items():
        teams[lid] = TeamLines(team=t["team"], lines=list(t["lines"]), other=list(t["other"]),
                               first_alert=LineDiff(**t["first_alert"]), insights_hub=LineDiff(**t["insights_hub"]),
                               holders={u: LineDiff(**h) for u, h in t["holders"].items()})
    return LineSyncReport(teams=teams, applied=bool(d["applied"]))


def _to_removal(d: Mapping[str, Any]) -> RemovalSummary:
    return RemovalSummary(**d)


def _to_offboard(d: Mapping[str, Any]) -> OffboardSummary:
    return OffboardSummary(**d)


def _raise_connector_failure(failures: Sequence[BaseException], result: Any) -> None:
    """Everything else is built; a connector that did not become active stops the helper here. Run it
    again (with a corrected key if the cause is an error) once the phone system is reachable."""
    if failures:
        raise AccountError("connectors", result, failures[0]) from failures[0]


def _same_mappings(a: Sequence[Mapping[str, Any]], b: Sequence[Mapping[str, Any]]) -> bool:
    def norm(ms: Sequence[Mapping[str, Any]]) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for m in ms:
            nums = list(m.get("monitored_numbers") or [])
            if nums:
                out.setdefault(m.get("connector_id") or "", []).extend(nums)
        return out
    return norm(a) == norm(b)


def _check_connector_local(cs: Optional[ConnectorSpec], required: bool = False) -> None:
    if cs is None:
        if required:
            raise InvalidRequestError("connector: required, a ConnectorSpec")
        return
    if not isinstance(cs, ConnectorSpec):
        raise InvalidRequestError("connector must be a ConnectorSpec")
    _str(cs.type, "connector.type")  # its value is checked by the API's own type list, not the spec
    _str(cs.name, "connector.name", required=False)
    if isinstance(cs.timeout, bool) or not isinstance(cs.timeout, (int, float)) or cs.timeout < 0:
        raise InvalidRequestError("connector.timeout: a number of seconds")
    for k in cs.config:
        if not isinstance(k, str):
            raise InvalidRequestError("connector.config: setting names must be strings")


def _check_customer_ref(customer: Any) -> None:
    if isinstance(customer, Customer):
        check_path_value(customer.company_id, "customer.company_id")
        return
    if not isinstance(customer, str):
        raise InvalidRequestError("customer: a Customer or a company id")
    check_path_value(customer, "customer")  # nothing trimmed


def _check_team_ref(team: Any, required: bool = True) -> None:
    if team is None and not required:
        return
    if isinstance(team, Team):
        return
    if not isinstance(team, str) or not team.strip():
        raise InvalidRequestError("team: a Team, its location id or its name")


def _check_person(person: Any) -> None:
    if not isinstance(person, PersonSpec):
        raise InvalidRequestError("person must be a PersonSpec")
    if "@" not in _str(person.email, "person.email"):
        raise InvalidRequestError("person.email: an email address")
    _str(person.first_name, "person.first_name")
    _str(person.last_name, "person.last_name")
    _str(person.phone_number, "person.phone_number", required=False)
    if person.auth_method not in ("password", "sso"):
        raise InvalidRequestError('person.auth_method: "password" or "sso"')


def _check_team_spec(team: Any) -> None:
    if not isinstance(team, TeamSpec):
        raise InvalidRequestError("team must be a TeamSpec")
    for f in ("name", "street", "city", "state", "country", "zipcode", "vertical"):
        _str(getattr(team, f), f"team.{f}")


def _check_bool(value: Any, name: str) -> None:
    if not isinstance(value, bool):
        raise InvalidRequestError(f"{name}: True or False")


def _check_invite(invite: Any) -> None:
    _check_bool(invite, "invite")


def _check_user_id(user_id: Any) -> None:
    check_path_value(user_id, "user_id")  # nothing trimmed


def _dedupe_teams(teams: List[Team]) -> List[Team]:
    seen, out = set(), []
    for t in teams:
        if t.location_id not in seen:
            seen.add(t.location_id)
            out.append(t)
    return out


def _expired(when: Optional[str], now: datetime) -> bool:
    if not when:
        return False
    try:
        return datetime.fromisoformat(when.replace("Z", "+00:00")) < now
    except ValueError:
        return False
