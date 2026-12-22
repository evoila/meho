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
   - never select secret-named fields into the items path, node names,
     properties, static properties, edges, or identities;
   - never emit NAT/external IPs or shared TLS SANs as stitchable identities.
   Cross-target stitching must never stitch on IP address alone.
3. **Fail-closed ``discover_topology`` AST guard.** Topology discovery functions
   and helper modules must not swallow HTTP 403/404/501 responses — doing so
   causes ``refresh_target_topology`` to mark live nodes as removed. One default
   rule: an ``except`` block must raise on every path, and a 403/404/501 test
   outside an ``except`` block must raise on every path of that status. No
   error class is trusted on its own. A block that ends without a ``raise``
   needs a named allow entry (file, function, error class, reason), and each
   entry must match a real handler. The vendor's documented "none found"
   answer has its own check, tied to its file.
"""

from __future__ import annotations

import ast
import asyncio
import re
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock

import pytest

import meho_backplane.operations.typed_register as typed_register
from meho_backplane.broadcast.events import classify_op, is_secret_param_name
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import _eager_import_connectors, all_connectors_v2
from meho_backplane.op_classes import CREDENTIAL_OP_CLASSES
from meho_backplane.operations._left_out import collect_left_out_ops
from meho_backplane.settings import get_settings
from meho_backplane.topology import stitch
from meho_backplane.topology.declarative import (
    _TEMPLATE_TOKEN_RE,
    DeclarativeProjectionRule,
    EdgeProjectionSpec,
    IdentityProjectionSpec,
    NodeProjectionSpec,
    get_declarative_rules,
)
from meho_backplane.topology.identity import extract_node_identities
from meho_backplane.topology.refresh import _has_populator

#: The exact connector classes whose ``discover_topology`` shipped before
#: ``TOPOLOGY_ESTATE_GRAPH``; another class of the same product is not exempt.
_PRE_SWITCH_POPULATORS: frozenset[str] = frozenset(
    {
        "meho_backplane.connectors.bind9.connector.Bind9Connector",
        "meho_backplane.connectors.hetzner_robot.connector.HetznerRobotConnector",
        "meho_backplane.connectors.kubernetes.connector.KubernetesConnector",
        "meho_backplane.connectors.pfsense.connector.PfSenseConnector",
        "meho_backplane.connectors.windows_dns.connector.WindowsDnsConnector",
    }
)

#: Path segments that must never be emitted as stitchable topology identities.
_FORBIDDEN_IDENTITY_SEGMENTS: frozenset[str] = frozenset(
    {
        "external_ip",
        "external-ip",
        "external_ips",
        "external-ips",
        "node_external_ip",
        "node-external-ip",
        "nat_ip",
        "nat-ip",
        "nat_ips",
        "nat-ips",
        "nat_egress_ip",
        "wan_ip",
        "wan-ip",
        "wan_ips",
        "wan-ips",
        "tls_san",
        "tls-san",
    }
)

#: One made-up value of each identity kind (IP, MAC, FQDN, UUID, plain ID). A
#: property key that turns any of them into an identity is an identity path.
_IDENTITY_PROBES: tuple[str, ...] = (
    "192.0.2.10",
    "00:00:5e:00:53:01",
    "node.example.test",
    "123e4567-e89b-12d3-a456-426614174000",
    "vm-1",
)

#: HTTP status codes that must never be swallowed inside topology discovery.
_FORBIDDEN_SWALLOWED_STATUSES: frozenset[int] = frozenset({403, 404, 501})


class _NoneFoundCheck(NamedTuple):
    """The helper of one file that reads a vendor's documented "none found" answer."""

    file_suffix: str
    function: str


#: The allow entry of the fail-closed guard for a documented "none found"
#: answer: the Hetzner Robot helper that reads a 404 with a documented error
#: code that means "the account has none". In that file only, a status path
#: that a true call of this helper guards may end without a ``raise``; the
#: helper body is that check.
_DOCUMENTED_NONE_FOUND_CHECK = _NoneFoundCheck(
    "connectors/hetzner_robot/_topology.py", "_is_documented_empty"
)


class _AllowedHandler(NamedTuple):
    """One ``except`` block the fail-closed guard allows: file, function, error class."""

    file_suffix: str
    function: str
    error_class: str


#: ``except`` blocks that may end without a ``raise``, each with its reason.
#: An entry allows exactly one error class in one function of one file; it
#: matches by file, function and error class, not by line. No error class is
#: trusted on its own: every other ``except`` block in a discovery function
#: must raise on every path. Each entry must still match a real handler
#: (``test_every_allowed_handler_matches_a_real_handler``), so the list can
#: only stay true or shrink.
_ALLOWED_HANDLERS: dict[_AllowedHandler, str] = {
    _AllowedHandler("connectors/bind9/topology.py", "_read_zone", "dns.exception.DNSException"): (
        "a parse error of the DNS library for a zone file that is no text; "
        "no HTTP call is in this function"
    ),
    _AllowedHandler("connectors/_shared/dns_topology.py", "_normalise_record", "ValueError"): (
        "an address parse; no call to a system in the try"
    ),
    _AllowedHandler("connectors/pfsense/_topology.py", "_subnets", "ValueError"): (
        "an address parse; no call to a system in the try"
    ),
    _AllowedHandler("connectors/pfsense/_topology.py", "_subnet_for", "ValueError"): (
        "an address parse; no call to a system in the try"
    ),
    _AllowedHandler("connectors/kubernetes/_topology.py", "_estate_graph_enabled", "KeyError"): (
        "a read of MEHO's own settings; no call to a system in the try"
    ),
    _AllowedHandler("connectors/bind9/topology.py", "_read_zone", "UnicodeDecodeError"): (
        "a reply that is not UTF-8 is read again for its exit status; that read raises on "
        "an unknown failure or reports a named skip"
    ),
}


class _UnmatchedRule(NamedTuple):
    """One declarative rule, by product and op id prefix, that may match no registered op."""

    product: str
    op_id_prefix: str


#: Rules that may match no registered operation, each with its reason. An
#: entry allows exactly one (product, op id prefix) pair; every other check
#: of the rule still runs.
_ALLOWED_UNMATCHED_RULES: dict[_UnmatchedRule, str] = {
    _UnmatchedRule("kubernetes", "k8s.node.list"): (
        "legacy product name that older targets may still carry; the k8s operations are "
        "registered under product k8s"
    ),
}

_SEGMENT_SPLIT = re.compile(r"[.\[\]]+")
_CONNECTORS_ROOT = Path(__file__).resolve().parents[2] / "src" / "meho_backplane" / "connectors"


class _RegisteredOp(NamedTuple):
    """Minimal registered operation metadata captured without a database."""

    product: str
    op_id: str
    safety_level: str
    effect: str | None
    credential: str | None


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


def _collect_registered_ops(
    registrars: Iterable[Callable[..., Any]] | None = None,
) -> list[_RegisteredOp]:
    """Run every queued connector registrar through the real registry checks (no DB).

    An operation is recorded only where the registry writes its row, after
    every check, so one the registry refuses or leaves out never counts.
    *registrars* replaces the queue only in a test of the capture itself.
    """
    captured: list[_RegisteredOp] = []

    async def _record(_session: Any, **row: Any) -> None:
        captured.append(
            _RegisteredOp(
                product=str(row["product"]),
                op_id=str(row["op_id"]),
                safety_level=str(row["safety_level"]),
                effect=row["effect"],
                credential=row["credential"],
            )
        )

    _eager_import_connectors()

    async def _drain() -> None:
        queue = typed_register._TYPED_OP_REGISTRARS if registrars is None else registrars
        async with typed_register._bind_catalog_session(mock.sentinel.session):
            for registrar in list(queue):
                await registrar(embedding_service=None)

    with (
        mock.patch.object(typed_register, "_register_in_session", _record),
        collect_left_out_ops(),
    ):
        asyncio.run(_drain())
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
        if f"{cls.__module__}.{cls.__qualname__}" in _PRE_SWITCH_POPULATORS:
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
    return (
        op.safety_level == "safe"
        and op.effect != "change"
        and op.credential in (None, "none")
        and classify_op(op.op_id) not in CREDENTIAL_OP_CLASSES
    )


def _rule_matches_op(rule: DeclarativeProjectionRule, op: _RegisteredOp) -> bool:
    """Match product and op id as MEHO does at run time (``observe._matching_projectors``)."""
    product = rule.product.strip().lower()
    prefix = rule.op_id_prefix.strip().lower()
    op_id = op.op_id.strip().lower()
    return product in ("*", op.product.strip().lower()) and (
        not prefix or op_id == prefix or op_id.startswith(f"{prefix}.")
    )


def _identity_paths(node: NodeProjectionSpec) -> list[tuple[str, str]]:
    """Each identity path of *node*, with its label: the declared ones and the derived ones.

    A property is derived as an identity when ``extract_node_identities``
    turns a made-up value under its key into one. Both the source path and
    the destination property key are checked against forbidden identity segments.
    """
    paths = [(f"identity {ident.key_type!r}", ident.path) for ident in node.identities]
    for prop_key, prop_path in node.properties.items():
        if extract_node_identities(properties={prop_key: list(_IDENTITY_PROBES)}):
            paths.append((f"identity from property {prop_key!r}", prop_path))
            paths.append((f"identity property key {prop_key!r}", prop_key))
    return paths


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


def _check_secret_template(
    violations: list[str],
    rule: DeclarativeProjectionRule,
    label: str,
    template: str | None,
) -> None:
    """Check each ``{token}`` of a name template; a token is an item path."""
    if not template:
        return
    for match in _TEMPLATE_TOKEN_RE.finditer(template):
        token = match.group(1).strip()
        if token != "$target":
            _check_secret_path(violations, rule, label, token)


def _check_declarative_rules(
    rules: Iterable[DeclarativeProjectionRule],
    ops: Iterable[_RegisteredOp],
) -> list[str]:
    """Return violations across declarative topology rules."""
    op_list = list(ops)
    violations: list[str] = []
    for rule in rules:
        prefix = rule.op_id_prefix
        matching = [op for op in op_list if _rule_matches_op(rule, op)]
        safe_matches = [op for op in matching if _is_safe_non_credential_op(op)]
        unsafe_matches = [op for op in matching if not _is_safe_non_credential_op(op)]
        allowed = _UnmatchedRule(rule.product.strip().lower(), prefix.strip().lower())
        if not safe_matches and allowed not in _ALLOWED_UNMATCHED_RULES:
            violations.append(
                f"rule ({rule.product!r}, {prefix!r}) matches no registered safe, non-change, "
                "non-credential operation"
            )
        for bad in unsafe_matches:
            violations.append(
                f"rule ({rule.product!r}, {prefix!r}) prefix overlaps unsafe/credential "
                f"operation {bad.op_id!r}"
            )

        _check_secret_path(violations, rule, "items_path", rule.items_path)
        _check_secret_path(violations, rule, "map_key_field", rule.map_key_field)
        _check_secret_path(violations, rule, "name_path", rule.node.name_path)
        for np in rule.node.name_paths:
            _check_secret_path(violations, rule, "name_paths", np)
        _check_secret_template(violations, rule, "name_template", rule.node.name_template)
        _check_secret_path(violations, rule, "skip_if_truthy", rule.node.skip_if_truthy)
        for exc_path in rule.node.exclude_values:
            _check_secret_path(violations, rule, "exclude_values", exc_path)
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
            _check_secret_template(
                violations, rule, f"edge {edge.kind!r} template", edge.to_name_template
            )

        for ident in rule.node.identities:
            _check_secret_path(violations, rule, f"identity {ident.key_type!r}", ident.path)
        for label, path in _identity_paths(rule.node):
            for seg in _path_segments(path):
                if seg.lower() in _FORBIDDEN_IDENTITY_SEGMENTS:
                    violations.append(
                        f"rule ({rule.product!r}, {prefix!r}) emits forbidden identity segment "
                        f"{seg!r} in {label} (path={path!r})"
                    )
    return violations


def _forbidden_statuses_in(node: ast.AST) -> frozenset[int]:
    return frozenset(
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant)
        and isinstance(child.value, int)
        and not isinstance(child.value, bool)
        and child.value in _FORBIDDEN_SWALLOWED_STATUSES
    )


_Statuses = frozenset[int]


def _split_compare(test: ast.Compare, statuses: _Statuses) -> tuple[_Statuses, _Statuses] | None:
    """Split *statuses* by ``x == 404``, ``x != 404``, ``x in (...)`` or ``x not in (...)``."""
    if len(test.ops) != 1:
        return None
    named = _forbidden_statuses_in(test)
    if not named:
        return None
    op = test.ops[0]
    if isinstance(op, (ast.Eq, ast.In)):
        return statuses & named, statuses - named
    if isinstance(op, (ast.NotEq, ast.NotIn)):
        return statuses - named, statuses & named
    return None


def _is_none_found_file(filename: str) -> bool:
    return Path(filename).as_posix().endswith(_DOCUMENTED_NONE_FOUND_CHECK.file_suffix)


def _is_documented_none_found_call(test: ast.expr) -> bool:
    if not isinstance(test, ast.Call):
        return False
    func = test.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    return name == _DOCUMENTED_NONE_FOUND_CHECK.function


def _split_statuses(
    test: ast.expr, statuses: _Statuses, *, none_found: bool
) -> tuple[_Statuses, _Statuses]:
    """Return the statuses that take the true path and the false path of *test*.

    A test this function cannot read sends every status down both paths. In
    the file of the documented "none found" check (*none_found*), a true call
    of that check sends no status down its true path.
    """
    if none_found and _is_documented_none_found_call(test):
        return frozenset(), statuses
    if isinstance(test, ast.Compare):
        return _split_compare(test, statuses) or (statuses, statuses)
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        when_true, when_false = _split_statuses(test.operand, statuses, none_found=none_found)
        return when_false, when_true
    if isinstance(test, ast.BoolOp):
        parts = [_split_statuses(value, statuses, none_found=none_found) for value in test.values]
        trues = [part[0] for part in parts]
        falses = [part[1] for part in parts]
        if isinstance(test.op, ast.And):
            return frozenset.intersection(*trues), frozenset.union(*falses)
        return frozenset.union(*trues), frozenset.intersection(*falses)
    return statuses, statuses


class _StatusSwallowedError(Exception):
    """A refused status leaves the handler without a ``raise``."""


def _flow_statuses(stmts: list[ast.stmt], statuses: _Statuses, *, none_found: bool) -> _Statuses:
    """Follow *statuses* through *stmts*; return the ones that reach the end.

    Raises :exc:`_StatusSwallowedError` when a status reaches ``return``,
    ``continue`` or ``break``. A ``raise`` ends its path.
    """
    for stmt in stmts:
        if not statuses:
            break
        if isinstance(stmt, ast.Raise):
            return frozenset()
        if isinstance(stmt, ast.If):
            when_true, when_false = _split_statuses(stmt.test, statuses, none_found=none_found)
            statuses = _flow_statuses(stmt.body, when_true, none_found=none_found) | (
                _flow_statuses(stmt.orelse, when_false, none_found=none_found)
            )
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            statuses = _flow_statuses(stmt.body, statuses, none_found=none_found)
        elif any(
            isinstance(child, (ast.Return, ast.Continue, ast.Break)) for child in ast.walk(stmt)
        ):
            raise _StatusSwallowedError
    return statuses


def _swallows(stmts: list[ast.stmt], statuses: _Statuses, *, none_found: bool = False) -> bool:
    """True when a status in *statuses* reaches the end of *stmts* or a return."""
    try:
        return bool(_flow_statuses(stmts, statuses, none_found=none_found))
    except _StatusSwallowedError:
        return True


def _handler_swallows_http_status(handler: ast.ExceptHandler, *, none_found: bool) -> bool:
    """True when an ``except`` block may end without a ``raise``.

    No error class is trusted to catch no HTTP error or refused read: a bare
    ``except``, ``Exception``, ``ValueError`` (a wrong realm in the Keycloak
    discovery), ``RuntimeError`` and every subclass of it (a 401 in a
    connector's discovery), and every other class may hold one. So each
    403/404/501 is followed through the block, also past an ``if`` that
    raises, and every path must raise. A block that ends without a ``raise``
    needs a named entry in :data:`_ALLOWED_HANDLERS`. The guard fails when it
    cannot tell.
    """
    return _swallows(handler.body, _FORBIDDEN_SWALLOWED_STATUSES, none_found=none_found)


def _is_allowed_handler(filename: str, function: str, handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return False
    error_class = ast.unparse(handler.type)
    return any(
        Path(filename).as_posix().endswith(entry.file_suffix)
        and function == entry.function
        and error_class == entry.error_class
        for entry in _ALLOWED_HANDLERS
    )


_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _own_nodes(func: _Function) -> Iterator[ast.AST]:
    """Yield the nodes of *func*, without the bodies of the functions nested in it.

    A nested function is a function of its own: the guard reads it once, by
    itself.
    """
    stack: list[ast.AST] = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))


def _status_tests_outside_handlers(
    func: _Function,
) -> Iterator[tuple[ast.If, _Statuses, list[ast.stmt]]]:
    """Yield each 403/404/501 test outside an ``except`` block with the code after it.

    The code after it is the rest of the block that holds the test, from the
    test on. A function nested in *func* is left out; it is read by itself.
    """
    stack: list[ast.AST] = [func]
    while stack:
        node = stack.pop()
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for index, stmt in enumerate(block):
                if isinstance(stmt, ast.If):
                    named = _forbidden_statuses_in(stmt.test)
                    if named:
                        yield stmt, named, block[index:]
        for child in ast.iter_child_nodes(node):
            if not isinstance(
                child, (ast.ExceptHandler, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
            ):
                stack.append(child)


def _discovery_functions(tree: ast.Module, filename: str) -> Iterator[_Function]:
    """Yield each discovery function of *tree* once, also one nested in another.

    A discovery function is any function of a topology module, a
    ``discover_topology``, a ``discover_*topology*`` function, and every
    function nested in one of these.
    """
    is_topology_module = "topology" in Path(filename).name
    stack: list[tuple[ast.AST, bool]] = [(tree, False)]
    while stack:
        node, inside_discovery = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_discovery = (
                    inside_discovery
                    or is_topology_module
                    or child.name == "discover_topology"
                    or (child.name.startswith("discover_") and "topology" in child.name)
                )
                if is_discovery:
                    yield child
                stack.append((child, is_discovery))
            else:
                stack.append((child, inside_discovery))


def _find_fail_open_status_handlers(source: str, filename: str) -> list[str]:
    """AST guard: flag topology discovery functions swallowing HTTP 403/404/501."""
    tree = ast.parse(source, filename=filename)
    none_found = _is_none_found_file(filename)
    findings: list[str] = []
    for func in _discovery_functions(tree, filename):
        if none_found and func.name == _DOCUMENTED_NONE_FOUND_CHECK.function:
            continue
        for child in _own_nodes(func):
            if (
                isinstance(child, ast.ExceptHandler)
                and not _is_allowed_handler(filename, func.name, child)
                and _handler_swallows_http_status(child, none_found=none_found)
            ):
                findings.append(
                    f"{filename}:{child.lineno} in {func.name}(): an except block in a "
                    "discovery function that does not raise"
                )
        for test, statuses, rest in _status_tests_outside_handlers(func):
            if _swallows(rest, statuses, none_found=none_found):
                findings.append(
                    f"{filename}:{test.lineno} in {func.name}(): a 403/404/501 test "
                    "does not raise on every path"
                )
    return findings


def _real_discovery_files() -> Iterator[tuple[Path, str]]:
    """Yield each file the real-tree guard reads, with the name it reports."""
    for py_file in sorted(_CONNECTORS_ROOT.rglob("*.py")):
        if py_file.name == "connector.py" or "topology" in py_file.name:
            yield py_file, str(py_file.relative_to(_CONNECTORS_ROOT.parent.parent))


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

    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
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


def test_populator_switch_guard_exempts_implementations_not_products() -> None:
    """Negative test: a second k8s connector with its own reader and no switch mark fails."""

    class _SecondK8sConnector(Connector):
        product = "k8s"
        version = "1.x"
        impl_id = "k8s"

        async def discover_topology(self, target: Any) -> Any:
            del target
            raise NotImplementedError

    violations = _check_populator_switch_gating([_SecondK8sConnector])
    assert len(violations) == 1
    assert "_SecondK8sConnector (product='k8s')" in violations[0]


def test_declarative_topology_rules_are_safe_and_valid() -> None:
    """Registered declarative rules match safe reads and emit no secrets or NAT/SAN IDs."""
    ops = _collect_registered_ops()
    assert any(op.credential not in (None, "none") for op in ops), (
        "The capture must see the credential mark of the registered operations"
    )
    rules = get_declarative_rules()
    assert rules, "Expected registered declarative topology rules"
    violations = _check_declarative_rules(rules, ops)
    assert violations == [], "Declarative topology rule violations:\n" + "\n".join(violations)
    assert "ip" not in stitch._KEY_PRIORITY


def test_declarative_rule_guard_catches_rule_on_real_credential_read() -> None:
    """Negative test: a made-up rule on a registered credential read is rejected."""
    ops = _collect_registered_ops()
    kv_read = [op for op in ops if op.op_id == "vault.kv.read"]
    assert kv_read, "Expected vault.kv.read in the registered operations"
    assert all(op.credential == "read" for op in kv_read)
    rule = DeclarativeProjectionRule(
        product="vault",
        op_id_prefix="vault.kv.read",
        node=NodeProjectionSpec(kind="secret", name_path="path"),
    )
    violations = _check_declarative_rules([rule], ops)
    joined = "\n".join(violations)
    assert "matches no registered safe" in joined
    assert "overlaps unsafe/credential operation 'vault.kv.read'" in joined


async def _made_up_read(**_: Any) -> dict[str, Any]:
    """A module-level handler, so the real registry can resolve it."""
    return {}


def _made_up_registrar(op_id: str, **marks: Any) -> Callable[..., Any]:
    """A registrar of one made-up ``demo`` operation; *marks* override the defaults."""

    async def _registrar(*, embedding_service: Any = None) -> None:
        del embedding_service
        args: dict[str, Any] = {"handler": _made_up_read, "safety_level": "safe", "effect": "read"}
        await typed_register.register_typed_operation(
            product="demo",
            version="1.0",
            impl_id="demo-rest",
            op_id=op_id,
            summary="Read a made-up item.",
            description="Read a made-up item.",
            parameter_schema={"type": "object", "properties": {}},
            when_to_use=None,
            **(args | marks),
        )

    return _registrar


@pytest.mark.parametrize(
    ("op_id", "credential"),
    [
        # The registration marks the operation as a credential operation.
        ("demo.keys.fetch", "read"),
        ("demo.keys.fetch", "use"),
        # The registration has no mark; the class comes from the core list.
        ("vault.kv.read", None),
    ],
)
def test_declarative_rule_guard_catches_captured_credential_op(
    op_id: str, credential: str | None
) -> None:
    """Negative test: a credential operation is caught through the capture."""
    extra: dict[str, Any] = {} if credential is None else {"credential": credential}
    ops = _collect_registered_ops([_made_up_registrar(op_id, **extra)])
    assert ops == [_RegisteredOp("demo", op_id, "safe", "read", credential)]
    rule = DeclarativeProjectionRule(
        product="demo",
        op_id_prefix=op_id,
        node=NodeProjectionSpec(kind="vm", name_path="name"),
    )
    violations = _check_declarative_rules([rule], ops)
    joined = "\n".join(violations)
    assert "matches no registered safe" in joined
    assert f"overlaps unsafe/credential operation {op_id!r}" in joined


def test_declarative_rule_guard_counts_only_operations_the_registry_accepts() -> None:
    """Negative test: an operation the real registry refuses or leaves out never counts."""

    async def _closure(**_: Any) -> dict[str, Any]:
        return {}

    with pytest.raises(typed_register.HandlerRefError, match="not closures"):
        _collect_registered_ops([_made_up_registrar("demo.item.list", handler=_closure)])

    left_out = _made_up_registrar("demo.item.list", hard_to_undo="deletes")
    ops = _collect_registered_ops([left_out])
    assert ops == []
    rule = DeclarativeProjectionRule(
        product="demo",
        op_id_prefix="demo.item.list",
        node=NodeProjectionSpec(kind="vm", name_path="name"),
    )
    violations = _check_declarative_rules([rule], ops)
    assert len(violations) == 1
    assert "matches no registered safe" in violations[0]


def test_declarative_rule_guard_catches_bad_rules() -> None:
    """Negative test: guard rejects secrets, NAT/tls-san IDs, and unsafe/overlapping ops."""
    ops = [
        _RegisteredOp(
            "demo", "demo.write", safety_level="dangerous", effect="change", credential=None
        ),
        _RegisteredOp(
            "demo", "demo.secret.read", safety_level="safe", effect="read", credential="read"
        ),
        _RegisteredOp(
            "demo", "demo.item.list", safety_level="safe", effect="read", credential="none"
        ),
        _RegisteredOp(
            "demo", "demo.item.delete", safety_level="dangerous", effect="change", credential=None
        ),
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


@pytest.mark.parametrize(
    ("node", "label", "segment"),
    [
        (NodeProjectionSpec(kind="vm", name_template="{api_token}"), "name_template", "api_token"),
        (
            NodeProjectionSpec(kind="vm", name_template="{$target}/{ auth.password }"),
            "name_template",
            "password",
        ),
        (
            NodeProjectionSpec(
                kind="vm",
                name_path="name",
                edges=(
                    EdgeProjectionSpec(
                        kind="depends-on",
                        to_kind="service",
                        to_name_template="{zone}-{creds[*].client_secret}",
                    ),
                ),
            ),
            "edge 'depends-on' template",
            "client_secret",
        ),
        (
            NodeProjectionSpec(kind="vm", name_path="name", skip_if_truthy="spec.private_key"),
            "skip_if_truthy",
            "private_key",
        ),
    ],
)
def test_declarative_rule_guard_catches_secret_in_template_and_skip_path(
    node: NodeProjectionSpec, label: str, segment: str
) -> None:
    """Negative test: a secret-named field in a template or in skip_if_truthy is rejected."""
    ops = [
        _RegisteredOp("demo", "demo.item.list", safety_level="safe", effect="read", credential=None)
    ]
    rule = DeclarativeProjectionRule(product="demo", op_id_prefix="demo.item.list", node=node)
    violations = _check_declarative_rules([rule], ops)
    assert len(violations) == 1
    assert f"reads secret-named segment {segment!r} in {label} " in violations[0]


def test_declarative_rule_guard_catches_secret_items_path() -> None:
    """Negative test: a made-up rule that reads its items from a secret-named field is rejected."""
    ops = [
        _RegisteredOp(
            "demo", "demo.item.list", safety_level="safe", effect="read", credential="none"
        )
    ]
    rule = DeclarativeProjectionRule(
        product="demo",
        op_id_prefix="demo.item.list",
        items_path="client_secret",
        node=NodeProjectionSpec(kind="vm", name_path="name"),
    )
    violations = _check_declarative_rules([rule], ops)
    assert len(violations) == 1
    assert "reads secret-named segment 'client_secret' in items_path " in violations[0]


def test_declarative_rule_guard_catches_identity_derived_from_a_property() -> None:
    """Negative test: a property that MEHO turns into an identity follows the identity rules."""
    ops = [_RegisteredOp("rke2", "rke2.node.list", "safe", "read", "none")]
    rule = DeclarativeProjectionRule(
        product="rke2",
        op_id_prefix="rke2.node.list",
        node=NodeProjectionSpec(
            kind="host", name_path="name", properties={"fqdn": "content.tls-san[*]"}
        ),
    )
    violations = _check_declarative_rules([rule], ops)
    assert len(violations) == 1
    assert "segment 'tls-san' in identity from property 'fqdn'" in violations[0]

    plain = rule.model_copy(
        update={"node": rule.node.model_copy(update={"properties": {"note": "content.tls-san"}})}
    )
    assert _check_declarative_rules([plain], ops) == []

    ext_ip = rule.model_copy(
        update={
            "node": rule.node.model_copy(
                update={"properties": {"external_ip": "public_net.ipv4.ip"}}
            )
        }
    )
    ext_violations = _check_declarative_rules([ext_ip], ops)
    assert len(ext_violations) == 1
    assert "segment 'external_ip' in identity property key 'external_ip'" in ext_violations[0]


def test_declarative_rule_guard_matches_the_operation_with_its_product() -> None:
    """Negative test: a rule for one product does not count an operation of another product."""
    ops = [_RegisteredOp("k8s", "k8s.node.list", "safe", "read", "none")]
    node = NodeProjectionSpec(kind="host", name_path="metadata.name")
    rule = DeclarativeProjectionRule(product="proxmox", op_id_prefix="k8s.node.list", node=node)
    violations = _check_declarative_rules([rule], ops)
    assert len(violations) == 1
    assert "('proxmox', 'k8s.node.list') matches no registered safe" in violations[0]

    same_product = DeclarativeProjectionRule(product="K8s", op_id_prefix="k8s.node", node=node)
    assert _check_declarative_rules([same_product], ops) == []


def test_declarative_rule_guard_allows_only_the_named_unmatched_rule() -> None:
    """The legacy ``kubernetes`` entry covers its exact pair; a rule on another op still fails."""
    ops = [_RegisteredOp("k8s", "k8s.node.list", "safe", "read", "none")]
    node = NodeProjectionSpec(kind="host", name_path="metadata.name")
    named = DeclarativeProjectionRule(product="kubernetes", op_id_prefix="k8s.node.list", node=node)
    assert _check_declarative_rules([named], ops) == []

    other = DeclarativeProjectionRule(product="kubernetes", op_id_prefix="k8s.pod.list", node=node)
    violations = _check_declarative_rules([other], ops)
    assert len(violations) == 1
    assert "('kubernetes', 'k8s.pod.list') matches no registered safe" in violations[0]


def test_declarative_rule_guard_allows_plain_template_and_skip_path() -> None:
    """Positive test: templates and a skip path with plain field names pass."""
    ops = [
        _RegisteredOp(
            "demo", "demo.item.list", safety_level="safe", effect="read", credential="none"
        )
    ]
    rule = DeclarativeProjectionRule(
        product="demo",
        op_id_prefix="demo.item.list",
        node=NodeProjectionSpec(
            kind="vm",
            name_template="{$target}/{metadata.namespace}/{metadata.name}",
            skip_if_truthy="metadata.deletionTimestamp",
            edges=(
                EdgeProjectionSpec(
                    kind="runs-on", to_kind="host", to_name_template="{spec.nodeName}"
                ),
            ),
        ),
    )
    assert _check_declarative_rules([rule], ops) == []


def test_discover_topology_implementations_do_not_swallow_403_404_501() -> None:
    """AST guard: no in-tree topology discovery function swallows HTTP 403/404/501."""
    findings: list[str] = []
    for py_file, name in _real_discovery_files():
        findings.extend(_find_fail_open_status_handlers(py_file.read_text(encoding="utf-8"), name))
    assert findings == [], "Fail-open HTTP status swallowing in topology discovery:\n" + "\n".join(
        findings
    )


def _entry_matches(entry: _AllowedHandler, filename: str, function: str, handler: Any) -> bool:
    return (
        isinstance(handler, ast.ExceptHandler)
        and handler.type is not None
        and Path(filename).as_posix().endswith(entry.file_suffix)
        and function == entry.function
        and ast.unparse(handler.type) == entry.error_class
    )


def test_every_allowed_handler_matches_a_real_handler() -> None:
    """Each allow entry, and the "none found" check, still names a real handler of the tree.

    A stale entry fails, so the list can only stay true or shrink.
    """
    matched: set[_AllowedHandler] = set()
    none_found_defined = False
    for py_file, name in _real_discovery_files():
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=name)
        for func in _discovery_functions(tree, name):
            if _is_none_found_file(name) and func.name == _DOCUMENTED_NONE_FOUND_CHECK.function:
                none_found_defined = True
            for child in _own_nodes(func):
                matched.update(
                    entry
                    for entry in _ALLOWED_HANDLERS
                    if _entry_matches(entry, name, func.name, child)
                )
    stale = sorted(str(entry) for entry in set(_ALLOWED_HANDLERS) - matched)
    assert stale == [], f"allow entries that match no real handler: {stale}"
    assert none_found_defined, f"{_DOCUMENTED_NONE_FOUND_CHECK} names no real function"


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
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code != 404:
            raise
        return []
""",
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code not in (403, 404):
            raise
        return []
""",
        """
async def discover_demo_topology(get_list):
    try:
        items = await get_list("/v1/items")
    except HttpError as exc:
        if not exc.status_code == 501:
            raise
        items = []
    return items
""",
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code in (403, 404):
            if exc.status_code == 403:
                raise
            return []
        raise
""",
        # A refused read that MEHO's own discovery reads raise as RuntimeError.
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except RuntimeError:
        return []
""",
        # A subclass of RuntimeError is not trusted either.
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except NotImplementedError:
        return []
""",
        # ValueError is raised for a refused read too (a wrong realm).
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except ValueError:
        return []
""",
        # No class is trusted on its own, not even one that looks harmless.
        """
async def discover_demo_topology(records):
    for record in records:
        try:
            yield ipaddress.ip_address(record)
        except (ValueError, KeyError):
            continue
""",
        # A nested function is read once, by itself.
        """
async def discover_demo_topology(get_list):
    async def _read():
        try:
            return await get_list("/v1/items")
        except HttpError:
            return []
    return await _read()
""",
    ],
)
def test_fail_open_ast_guard_catches_swallowing_patterns(bad_source: str) -> None:
    """Negative test: the guard catches return, fallthrough, continue and the inverted test."""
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


@pytest.mark.parametrize(
    "good_source",
    [
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code != 404:
            raise
        raise LookupError("not found") from exc
""",
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if exc.status_code not in (403, 404):
            raise RuntimeError("read failed") from exc
        else:
            raise PermissionError("refused") from exc
""",
    ],
)
def test_fail_open_ast_guard_allows_inverted_test_that_raises(good_source: str) -> None:
    """Positive test: an inverted status test passes when both paths raise."""
    assert _find_fail_open_status_handlers(good_source, "demo/_topology.py") == []


@pytest.mark.parametrize(
    "bad_source",
    [
        # An HTTP error handler that names no status and returns an empty answer.
        """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError:
        return []
""",
        # A handler for every error that skips to the next item.
        """
async def discover_demo_topology(get_list):
    for realm in ("a", "b"):
        try:
            await get_list(realm)
        except Exception:
            continue
""",
        # A bare handler that leaves the loop.
        """
async def discover_demo_topology(get_list):
    items = []
    for realm in ("a", "b"):
        try:
            items.extend(await get_list(realm))
        except:
            break
    return items
""",
        # An HTTP error handler that falls through with an empty answer.
        """
async def discover_demo_topology(get_list):
    try:
        items = await get_list("/v1/items")
    except HttpError as exc:
        log.warning("read failed: %s", exc)
        items = []
    return items
""",
        # A status test outside an except block that returns an empty answer.
        """
async def discover_demo_topology(get_response):
    response = await get_response("/v1/items")
    if response.status_code == 404:
        return []
    return response.json()
""",
        # An inverted status test outside an except block; 404 reaches the return.
        """
async def discover_demo_topology(get_response):
    response = await get_response("/v1/items")
    if response.status_code != 404:
        response.raise_for_status()
    return response.json()
""",
    ],
)
def test_fail_open_ast_guard_catches_handler_and_status_test_without_a_named_status(
    bad_source: str,
) -> None:
    """Negative test: a handler that may catch an HTTP error, or a status test, must raise."""
    findings = _find_fail_open_status_handlers(bad_source, "demo/_topology.py")
    assert len(findings) == 1


@pytest.mark.parametrize("raised", ["", "(403, 404)"])
def test_fail_open_ast_guard_catches_every_http_error_handler_that_returns_empty(
    raised: str,
) -> None:
    """Negative test: a handler for every HTTP error must raise for each of 403, 404 and 501.

    It fails when it raises for none of them, or only for some.
    """
    check = (
        f"        if exc.response.status_code in {raised}:\n            raise\n" if raised else ""
    )
    source = (
        "async def discover_demo_topology(client):\n"
        "    try:\n"
        '        return (await client.get("/v1/items")).json()\n'
        "    except httpx.HTTPStatusError as exc:\n"
        f"{check}"
        "        return []\n"
    )
    findings = _find_fail_open_status_handlers(source, "demo/_topology.py")
    assert len(findings) == 1
    assert "an except block in a discovery function that does not raise" in findings[0]


_NONE_FOUND_FILE = "meho_backplane/" + _DOCUMENTED_NONE_FOUND_CHECK.file_suffix


@pytest.mark.parametrize(
    ("filename", "good_source"),
    [
        # The documented "none found" answer, in the file of its check.
        pytest.param(
            _NONE_FOUND_FILE,
            """
def _is_documented_empty(exc, code):
    if exc.response.status_code != 404:
        return False
    try:
        body = exc.response.json()
    except ValueError:
        return False
    return body.get("error", {}).get("code") == code

async def discover_demo_topology(get_list, empty_code):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if empty_code is not None and _is_documented_empty(exc, empty_code):
            return []
        raise
""",
            id="none-found",
        ),
        # A status test outside an except block that raises.
        pytest.param(
            "demo/_topology.py",
            """
async def discover_demo_topology(get_response):
    response = await get_response("/v1/items")
    if response.status_code in (403, 404, 501):
        raise LookupError("refused")
    return response.json()
""",
            id="status-test-raises",
        ),
    ],
)
def test_fail_open_ast_guard_allows_documented_none_found_and_raising_test(
    filename: str, good_source: str
) -> None:
    """Positive test: the "none found" check in its own file and a raising test pass."""
    assert _find_fail_open_status_handlers(good_source, filename) == []


def test_fail_open_ast_guard_takes_the_none_found_check_only_in_its_file() -> None:
    """The "none found" check names its file: the same code in another file is flagged."""
    source = """
def _is_documented_empty(exc, code):
    try:
        body = exc.response.json()
    except ValueError:
        return False
    return body.get("error", {}).get("code") == code

async def discover_demo_topology(get_list, empty_code):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if empty_code is not None and _is_documented_empty(exc, empty_code):
            return []
        raise
"""
    assert _find_fail_open_status_handlers(source, _NONE_FOUND_FILE) == []
    other_file = "meho_backplane/connectors/demo/_topology.py"
    findings = _find_fail_open_status_handlers(source, other_file)
    assert len(findings) == 2, findings


def test_fail_open_ast_guard_flags_documented_none_found_check_without_raise() -> None:
    """Negative test: the allow entry covers only the guarded path; the rest must raise."""
    bad_source = """
async def discover_demo_topology(get_list):
    try:
        return await get_list("/v1/items")
    except HttpError as exc:
        if _is_documented_empty(exc, "NOT_FOUND"):
            return []
        return []
"""
    findings = _find_fail_open_status_handlers(bad_source, _NONE_FOUND_FILE)
    assert len(findings) == 1


_ZONE_PARSE_HANDLER = """
async def {name}(text, origin):
    try:
        rows = parse_zonefile(text, origin=origin)
    except dns.exception.DNSException:
        return DnsZoneSkip(reason="not_text")
    return rows
"""


def test_fail_open_ast_guard_allows_only_the_named_zone_parse_handler() -> None:
    """The allow entry covers one error class in one function of one file, nothing wider."""
    allowed_file = "meho_backplane/connectors/bind9/topology.py"
    source = _ZONE_PARSE_HANDLER.format(name="_read_zone")
    assert _find_fail_open_status_handlers(source, allowed_file) == []

    other_function = _ZONE_PARSE_HANDLER.format(name="_read_other_zone")
    findings = _find_fail_open_status_handlers(other_function, allowed_file)
    assert len(findings) == 1
    assert "an except block in a discovery function that does not raise" in findings[0]

    other_file = _find_fail_open_status_handlers(
        source, "meho_backplane/connectors/demo/topology.py"
    )
    assert len(other_file) == 1

    wider_class = source.replace("dns.exception.DNSException", "Exception")
    assert len(_find_fail_open_status_handlers(wider_class, allowed_file)) == 1
