"""The tool registry: what a tool is, which budget it draws on, and the fields it may return.

A tool module (``content``, ``aggregate``, later ``analysis``) defines :class:`ToolSpec` objects and lists
them in ``TOOLS``. The server takes the registry as it is; the guardrails (device and health checks, budgets,
projection, untrusted marking, error hygiene) are applied by the server to every tool, so a new module adds
tools without touching them.

**Budget classes.** ``content`` tools return call text and spend call-content items (``cost`` per item, the
tool reports how many items it returned). Before a content tool runs, ``most(args) * cost`` is reserved; the
unused part is refunded afterwards. ``aggregate`` tools return no call text and spend one request.

**Fields.** ``fields`` is the explicit list of what a result may hold, nested: ``{"name": SCALAR,
"calls": [{...}], "stats": {...}}``. :func:`project` keeps only those keys and only JSON scalars where a
scalar is listed; anything else, including a field the API adds later, is dropped.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

CONTENT = "content"
AGGREGATE = "aggregate"
ANALYSIS = "analysis"

SCALAR = "scalar"
TOOL_MODULES = ("setup", "content", "aggregate", "analysis")  # in listing order


@dataclass(frozen=True)
class Allowance:
    """What a tool may use in this request: a content tool at most ``items`` items (each worth ``cost``); an
    analysis tool what ``budget`` holds for each of its budgets (as reserved)."""

    items: int
    budget: Dict[str, int] = field(default_factory=dict)
    meter: Dict[str, int] = field(default_factory=dict)  # what the tool has read so far (charged even on failure)


@dataclass(frozen=True)
class Output:
    data: Dict[str, Any]
    items: int = 0            # content items returned (content tools)
    content: bool = True      # carries call text: marked untrusted
    used: Dict[str, int] = field(default_factory=dict)  # analysis tools: what each budget actually spent


Run = Callable[[Any, Dict[str, Any], Allowance], Output]


def one(args: Dict[str, Any]) -> int:
    return 1


def limit_or(default: int) -> Callable[[Dict[str, Any]], int]:
    """The most items a list tool can return for these arguments: its ``limit``, or ``default``."""
    def most(args: Dict[str, Any]) -> int:
        value = args.get("limit", default)
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default
    return most


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    params: Dict[str, Dict[str, Any]]  # JSON Schema properties
    run: Run
    fields: Dict[str, Any]
    kind: str = CONTENT
    cost: int = 1                      # content items per returned item (a transcript costs 10)
    strict: bool = True                # False: registered only when strict mode is off
    required: Tuple[str, ...] = ()
    one_of: Tuple[Tuple[str, ...], ...] = field(default=())  # groups of mutually exclusive params
    most: Callable[[Dict[str, Any]], int] = one  # the most items one call can return (reserved before it runs)
    # analysis tools: {budget kind: (most, need)} reserved before the tool runs, refunded by what ``used`` says
    charges: Optional[Callable[[Dict[str, Any], Any], Dict[str, Tuple[int, int]]]] = None

    def input_schema(self) -> Dict[str, Any]:
        schema: Dict[str, Any] = {"type": "object", "properties": self.params, "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        return schema


def all_tools() -> List[ToolSpec]:
    out: List[ToolSpec] = []
    for mod in TOOL_MODULES:
        out.extend(importlib.import_module(f"{__package__}.{mod}").TOOLS)
    names = [t.name for t in out]
    if len(names) != len(set(names)):
        raise RuntimeError("two tools share a name")
    return out


def tools_for(strict: bool) -> List[ToolSpec]:
    """The tools registered in this mode. Strict mode leaves out every tool marked ``strict=False``."""
    return [t for t in all_tools() if t.strict or not strict]


def project(value: Any, spec: Any) -> Any:
    """``value`` reduced to ``spec`` (see the module text). Fails closed: unknown keys and non-scalar values
    where a scalar is listed are dropped."""
    if spec == SCALAR:
        if value is None or isinstance(value, (str, bool, int, float)):
            return value
        return None
    if isinstance(spec, list):
        if not isinstance(value, (list, tuple)):
            return []
        return [project(v, spec[0]) for v in value]
    if isinstance(spec, Mapping):
        if not isinstance(value, Mapping):
            return None
        return {k: project(value[k], s) for k, s in spec.items() if k in value}
    return None


def fields_of(spec: Any, prefix: str = "") -> List[str]:
    """Every field path a spec allows, for documentation and tests."""
    out: List[str] = []
    if isinstance(spec, list):
        return fields_of(spec[0], prefix + "[]")
    if isinstance(spec, Mapping):
        for k, s in spec.items():
            path = f"{prefix}.{k}" if prefix else k
            out.append(path)
            out.extend(fields_of(s, path))
    return out


def by_name(tools: List[ToolSpec]) -> Dict[str, ToolSpec]:
    return {t.name: t for t in tools}


def find(name: str, strict: bool) -> Optional[ToolSpec]:
    return by_name(tools_for(strict)).get(name)
