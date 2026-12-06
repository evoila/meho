# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Cross-cutting mechanical guards for topology populators and declarative rules.

Three invariants enforced automatically on every PR:

1. **Feature-switch isolation on new populators.** Any connector overriding
   ``discover_topology`` outside the pre-switch legacy set must declare
   ``topology_requires_estate_graph_switch = True``, so refreshing targets while
   ``TOPOLOGY_ESTATE_GRAPH=false`` writes no new nodes or edges.
2. **Declarative topology rule safety.** Every registered
   :class:`~meho_backplane.topology.declarative.DeclarativeProjectionRule` must:
   - match at least one real registered safe, non-change, non-credential operation,
     and overlap no write or credential operation;
   - never select secret-named fields into node names, properties, static
     properties, edges, or identities;
   - never emit NAT/external IPs or shared TLS SANs as stitchable identities.
   Cross-target stitching must never stitch on IP address alone.
3. **Fail-closed ``discover_topology`` AST guard.** Topology discovery functions
   and helper modules must not swallow HTTP 403/404/501 responses in an
   ``except`` handler — doing so causes ``refresh_target_topology`` to mark live
   nodes as removed.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import re
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import meho_backplane.operations.typed_register as typed_register
from meho_backplane.broadcast.events import is_secret_param_name
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import _eager_import_connectors, all_connectors_v2
from meho_backplane.op_classes import CREDENTIAL_OP_CLASSES, declared_op_class
from meho_backplane.settings import get_settings
from meho_backplane.topology import stitch
from meho_backplane.topology.declarative import (
    DeclarativeProjectionRule,
    EdgeProjectionSpec,
    IdentityProjectionSpec,
    NodeProjectionSpec,
    get_declarative_rules,
)
from meho_backplane.topology.refresh import _has_populator

#: Connectors whose ``discover_topology`` shipped before ``TOPOLOGY_ESTATE_GRAPH``.
_PRE_SWITCH_POPULATORS: frozenset[str] = frozenset(
    {
        "bind9",
        "hetzner",
        "k8s",
        "pfsense",
        "windns",
    }
)

#: Path segments that must never be emitted as stitchable topology identities.
_FORBIDDEN_IDENTITY_SEGMENTS: frozenset[str] = frozenset(
    {
        "external_ip",
        "external-ip",
        "nat_ip",
        "nat-ip",
        "nat_egress_ip",
        "wan_ip",
        "wan-ip",
        "tls_san",
        "tls-san",
    }
)

#: HTTP status codes that must never be swallowed inside topology discovery.
_FORBIDDEN_SWALLOWED_STATUSES: frozenset[int] = frozenset({403, 404, 501})

_SEGMENT_SPLIT = re.compile(r"[.\[\]]+")
_CONNECTORS_ROOT = Path(__file__).resolve().parents[2] / "src" / "meho_backplane" / "connectors"


class _RegisteredOp(NamedTuple):
    """Minimal registered operation metadata captured without a database."""

    op_id: str
    safety_level: str
    effect: str | None
    op_class: str | None


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin required Settings env vars with TOPOLOGY_ESTATE_GRAPH off by default."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("TOPOLOGY_ESTATE_GRAPH", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _capture_shim(real: Callable[..., Any], captured: list[_RegisteredOp]) -> Callable[..., Any]:
    signature = inspect.signature(real)

    async def _capture(*args: Any, **kwargs: Any) -> None:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        a = bound.arguments
        captured.append(
            _RegisteredOp(
                op_id=str(a["op_id"]),
                safety_level=str(a.get("safety_level") or "safe"),
                effect=(str(a["effect"]) if a.get("effect") is not None else None),
                op_class=(str(a["op_class"]) if a.get("op_class") is not None else None),
            )
        )

    return _capture


def _collect_registered_ops() -> list[_RegisteredOp]:
    """Run every queued connector registrar against capture shims (no DB)."""
    captured: list[_RegisteredOp] = []
    real_typed = typed_register.register_typed_operation
    real_composite = typed_register.register_composite_operation
    typed_shim = _capture_shim(real_typed, captured)
    composite_shim = _capture_shim(real_composite, captured)

    _eager_import_connectors()
    patched: list[tuple[Any, str, Any]] = []
    for module in list(sys.modules.values()):
        if module is None:
            continue
        mod_dict = getattr(module, "__dict__", None)
        if not isinstance(mod_dict, dict):
            continue
        for name, current in list(mod_dict.items()):
            if current is real_typed:
                setattr(module, name, typed_shim)
                patched.append((module, name, real_typed))
            elif current is real_composite:
                setattr(module, name, composite_shim)
                patched.append((module, name, real_composite))

    async def _drain() -> None:
        for registrar in typed_register._TYPED_OP_REGISTRARS:
            await registrar(embedding_service=None)

    try:
        asyncio.run(_drain())
    finally:
        for module, name, original in patched:
            setattr(module, name, original)
    return captured


def _check_populator_switch_gating(connector_classes: Iterable[type[Connector]]) -> list[str]:
    """Return violations for new discover_topology populators missing switch gating."""
    violations: list[str] = []
    seen: set[type[Connector]] = set()
    for cls in connector_classes:
        if cls in seen:
            continue
        seen.add(cls)
        if getattr(cls, "discover_topology", None) is Connector.discover_topology:
            continue
        product = str(getattr(cls, "product", "") or "")
        if product in _PRE_SWITCH_POPULATORS:
            continue
        if not getattr(cls, "topology_requires_estate_graph_switch", False):
            violations.append(
                f"{cls.__name__} (product={product!r}) overrides discover_topology without "
                "topology_requires_estate_graph_switch = True"
            )
    return violations


def _path_segments(path: str) -> list[str]:
    return [seg for seg in _SEGMENT_SPLIT.split(path) if seg and seg != "*"]


def _is_safe_non_credential_op(op: _RegisteredOp) -> bool:
    op_class = op.op_class or declared_op_class(op.op_id) or ""
    return (
        op.safety_level == "safe"
        and op.effect != "change"
        and op_class not in CREDENTIAL_OP_CLASSES
    )


def _check_secret_path(
    violations: list[str],
    rule: DeclarativeProjectionRule,
    label: str,
    path: str | None,
) -> None:
    if not path:
        return
    for seg in _path_segments(path):
        if is_secret_param_name(seg):
            violations.append(
                f"rule ({rule.product!r}, {rule.op_id_prefix!r}) reads secret-named "
                f"segment {seg!r} in {label} ({path!r})"
            )


def _check_declarative_rules(
    rules: Iterable[DeclarativeProjectionRule],
    ops: Iterable[_RegisteredOp],
) -> list[str]:
    """Return violations across declarative topology rules."""
    op_list = list(ops)
    violations: list[str] = []
    for rule in rules:
        prefix = rule.op_id_prefix
        matching = [op for op in op_list if op.op_id == prefix or op.op_id.startswith(f"{prefix}.")]
        safe_matches = [op for op in matching if _is_safe_non_credential_op(op)]
        unsafe_matches = [op for op in matching if not _is_safe_non_credential_op(op)]
        if not safe_matches:
            violations.append(
                f"rule ({rule.product!r}, {prefix!r}) matches no registered safe, non-change, "
                "non-credential operation"
            )
        for bad in unsafe_matches:
            violations.append(
                f"rule ({rule.product!r}, {prefix!r}) prefix overlaps unsafe/credential "
                f"operation {bad.op_id!r}"
            )

        _check_secret_path(violations, rule, "name_path", rule.node.name_path)
        for static_key in rule.node.static_properties:
            if is_secret_param_name(str(static_key)):
                violations.append(
                    f"rule ({rule.product!r}, {prefix!r}) sets secret-named static "
                    f"property {static_key!r}"
                )
        for prop_key, prop_path in rule.node.properties.items():
            if is_secret_param_name(prop_key):
                violations.append(
                    f"rule ({rule.product!r}, {prefix!r}) projects secret-named "
                    f"property {prop_key!r}"
                )
            _check_secret_path(violations, rule, f"property {prop_key!r}", prop_path)

        for edge in rule.node.edges:
            _check_secret_path(violations, rule, f"edge {edge.kind!r}", edge.to_name_path)

        for ident in rule.node.identities:
            _check_secret_path(violations, rule, f"identity {ident.key_type!r}", ident.path)
            for seg in _path_segments(ident.path):
                if seg.lower() in _FORBIDDEN_IDENTITY_SEGMENTS:
                    violations.append(
                        f"rule ({rule.product!r}, {prefix!r}) emits forbidden identity segment "
                        f"{seg!r} (path={ident.path!r})"
                    )
    return violations


def _expr_contains_forbidden_status(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Constant)
        and isinstance(child.value, int)
        and not isinstance(child.value, bool)
        and child.value in _FORBIDDEN_SWALLOWED_STATUSES
        for child in ast.walk(node)
    )


def _body_always_raises(stmts: list[ast.stmt]) -> bool:
    """True when a statement list unconditionally terminates via ``raise``."""
    if not stmts:
        return False
    last = stmts[-1]
    if isinstance(last, ast.Raise):
        return True
    if isinstance(last, ast.If) and last.orelse:
        return _body_always_raises(last.body) and _body_always_raises(last.orelse)
    return False


def _is_empty_or_falsy_return(val: ast.expr | None) -> bool:
    if val is None:
        return True
    if isinstance(val, ast.Constant) and val.value in (None, False, 0, ""):
        return True
    if isinstance(val, (ast.List, ast.Tuple, ast.Set)) and not val.elts:
        return True
    if isinstance(val, ast.Dict) and not val.keys:
        return True
    return isinstance(val, ast.Call) and (
        (isinstance(val.func, ast.Name) and val.func.id == "TopologyHints")
        or (isinstance(val.func, ast.Attribute) and val.func.attr == "TopologyHints")
    )


def _branch_swallows(stmts: list[ast.stmt]) -> bool:
    """True when a branch handling 403/404/501 does not unconditionally raise."""
    if _body_always_raises(stmts):
        return False
    for stmt in stmts:
        for child in ast.walk(stmt):
            if isinstance(child, (ast.Continue, ast.Pass, ast.Break)):
                return True
            if isinstance(child, ast.Return) and _is_empty_or_falsy_return(child.value):
                return True
    # Any non-raising fallthrough (e.g. `items = []` without `raise`) swallows the error.
    return True


def _handler_swallows_http_status(handler: ast.ExceptHandler) -> bool:
    """True when an ``except`` block handles 403/404/501 without re-raising."""
    if not _expr_contains_forbidden_status(handler):
        return False

    checked_guarded_branch = False
    for node in ast.walk(handler):
        if isinstance(node, ast.If) and _expr_contains_forbidden_status(node.test):
            checked_guarded_branch = True
            if _branch_swallows(node.body):
                return True
    if checked_guarded_branch:
        return False
    return _branch_swallows(handler.body)


def _find_fail_open_status_handlers(source: str, filename: str) -> list[str]:
    """AST guard: flag topology discovery functions swallowing HTTP 403/404/501."""
    tree = ast.parse(source, filename=filename)
    is_topology_module = "topology" in Path(filename).name
    findings: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        is_discovery_fn = (
            is_topology_module
            or node.name == "discover_topology"
            or (node.name.startswith("discover_") and "topology" in node.name)
        )
        if not is_discovery_fn:
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.ExceptHandler) and _handler_swallows_http_status(child):
                findings.append(
                    f"{filename}:{child.lineno} in {node.name}(): swallows HTTP 403/404/501 "
                    "instead of failing closed"
                )
    return findings


def test_new_topology_populators_require_estate_graph_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every non-legacy discover_topology populator must be gated behind TOPOLOGY_ESTATE_GRAPH."""
    _eager_import_connectors()
    classes = list(all_connectors_v2().values())
    violations = _check_populator_switch_gating(classes)
    assert violations == [], "Ungated topology populators:\n" + "\n".join(violations)

    gated = [
        cls
        for cls in set(classes)
        if getattr(cls, "discover_topology", None) is not Connector.discover_topology
        and getattr(cls, "topology_requires_estate_graph_switch", False)
    ]
    assert gated, "Expected at least one switch-gated topology populator (e.g. keycloak, proxmox)"

    for cls in gated:
        assert _has_populator(cls) is False, f"{cls.__name__} must stay inactive with switch off"

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    for cls in gated:
        assert _has_populator(cls) is True, f"{cls.__name__} must activate with switch on"


def test_populator_switch_guard_catches_ungated_connector() -> None:
    """Negative test: the switch guard catches a new connector that forgets the switch."""

    class _UngatedFakeConnector(Connector):
        product = "fake-new-product"
        version = "1.0"
        impl_id = "fake-rest"

        async def discover_topology(self, target: Any) -> Any:  # pragma: no cover
            del target
            raise NotImplementedError

    violations = _check_populator_switch_gating([_UngatedFakeConnector])
    assert len(violations) == 1
    assert "_UngatedFakeConnector" in violations[0]


def test_declarative_topology_rules_are_safe_and_valid() -> None:
    """Registered declarative rules match safe reads and emit no secrets or NAT/SAN IDs."""
    ops = _collect_registered_ops()
    rules = get_declarative_rules()
    assert rules, "Expected registered declarative topology rules"
    violations = _check_declarative_rules(rules, ops)
    assert violations == [], "Declarative topology rule violations:\n" + "\n".join(violations)
    assert "ip" not in stitch._KEY_PRIORITY


def test_declarative_rule_guard_catches_bad_rules() -> None:
    """Negative test: guard rejects secrets, NAT/tls-san IDs, and unsafe/overlapping ops."""
    ops = [
        _RegisteredOp("demo.write", safety_level="dangerous", effect="change", op_class=None),
        _RegisteredOp(
            "demo.secret.read", safety_level="safe", effect="read", op_class="credential_read"
        ),
        _RegisteredOp("demo.item.list", safety_level="safe", effect="read", op_class=None),
        _RegisteredOp("demo.item.delete", safety_level="dangerous", effect="change", op_class=None),
    ]
    bad_rules = [
        DeclarativeProjectionRule(
            product="demo",
            op_id_prefix="demo.write",
            node=NodeProjectionSpec(kind="vm", name_path="name"),
        ),
        DeclarativeProjectionRule(
            product="demo",
            op_id_prefix="demo.secret.read",
            node=NodeProjectionSpec(kind="vm", name_path="name"),
        ),
        DeclarativeProjectionRule(
            product="demo",
            op_id_prefix="demo.item",
            node=NodeProjectionSpec(kind="vm", name_path="secret_value"),
        ),
        DeclarativeProjectionRule(
            product="demo",
            op_id_prefix="demo.item.list",
            node=NodeProjectionSpec(
                kind="vm",
                name_path="name",
                properties={"api_token": "auth.password"},
                static_properties={"client_secret": "x"},
                edges=(
                    EdgeProjectionSpec(
                        kind="depends-on",
                        to_kind="service",
                        to_name_path="creds.access_token",
                    ),
                ),
                identities=(
                    IdentityProjectionSpec(key_type="ip", path="external_ip"),
                    IdentityProjectionSpec(key_type="fqdn", path="content.tls-san[*]"),
                ),
            ),
        ),
    ]
    violations = _check_declarative_rules(bad_rules, ops)
    joined = "\n".join(violations)
    assert "demo.write" in joined
    assert "demo.secret.read" in joined
    assert "demo.item.delete" in joined
    assert "secret_value" in joined
    assert "client_secret" in joined
    assert "access_token" in joined
    assert "api_token" in joined
    assert "password" in joined
    assert "external_ip" in joined
    assert "tls-san" in joined


def test_discover_topology_implementations_do_not_swallow_403_404_501() -> None:
    """AST guard: no in-tree topology discovery function swallows HTTP 403/404/501."""
    findings: list[str] = []
    for py_file in sorted(_CONNECTORS_ROOT.rglob("*.py")):
        if py_file.name == "connector.py" or "topology" in py_file.name:
            findings.extend(
                _find_fail_open_status_handlers(
                    py_file.read_text(encoding="utf-8"),
                    str(py_file.relative_to(_CONNECTORS_ROOT.parent.parent)),
                )
            )
    assert findings == [], "Fail-open HTTP status swallowing in topology discovery:\n" + "\n".join(
        findings
    )


@pytest.mark.parametrize(
    "bad_source",
    [
        """
async def _helper_fetch(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code in (403, 404):
            return []
        raise
""",
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code == 501:
            return {}
        raise
""",
        """
async def discover_demo_topology(get_list):
    items = []
    try:
        items = await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code == 403:
            items = []
        else:
            raise
    return items
""",
        """
async def discover_demo_topology(get_list):
    for realm in ("a", "b"):
        try:
            await get_list(realm)
        except HttpError as exc:
            if exc.status_code in (403, 404):
                continue
            raise
""",
    ],
)
def test_fail_open_ast_guard_catches_swallowing_patterns(bad_source: str) -> None:
    """Negative test: AST guard catches return [], return {}, fallthrough, and continue."""
    findings = _find_fail_open_status_handlers(bad_source, "demo/_topology.py")
    assert len(findings) == 1


def test_fail_open_ast_guard_allows_reraising_403() -> None:
    """Positive test: an except block that re-raises on 403 is not falsely flagged."""
    good_source = """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code == 403:
            raise PermissionError("forbidden") from exc
        if exc.status_code == 429:
            pass
        raise
"""
    findings = _find_fail_open_status_handlers(good_source, "demo/_topology.py")
    assert findings == []
