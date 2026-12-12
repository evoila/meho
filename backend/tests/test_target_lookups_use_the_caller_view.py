# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every target lookup of the ``targets.*`` operations uses the view of the caller.

An operation of ``connectors/targets/`` names its target in its params, by
id or by name. It must find that target through ``seen_by_caller``
(``operations/secondary_target_policy.py``): the connector list of a hosted
agent and the MCP profile of the session count, and in the run of an
approved request the profile of the session that asked.

This test reads the source. It finds every call that loads a target by id
or name, and every query on the target table, in ``connectors/targets/``
and in ``operations/secondary_target_policy.py``. Each one is inside a
``seen_by_caller(...)`` call, or it is on the reviewed list below with the
reason why it needs no caller view. A new call that is on neither fails.
"""

from __future__ import annotations

import ast
from pathlib import Path

import meho_backplane
import meho_backplane.connectors.targets as targets_connector
from meho_backplane.operations import secondary_target_policy

_SOURCE = Path(meho_backplane.__file__).resolve().parent
_READ = (
    *sorted(Path(targets_connector.__file__).resolve().parent.glob("*.py")),
    Path(secondary_target_policy.__file__).resolve(),
)

#: The functions that load a target row by id or by name (name, alias or id).
_RESOLVERS = frozenset(
    {
        "resolve_target",
        "resolve_target_by_id",
        "resolve_target_by_name",
        "resolve_route_target",
    }
)
#: The names of the target table's model in these modules.
_TARGET_MODELS = frozenset({"Target", "TargetORM"})
_CALLER_VIEW = "seen_by_caller"

#: ``<file>::<function>::<call>`` -> why this lookup needs no caller view.
#: Add a line only for a read that shows nothing of a target row to the
#: caller. A lookup of the target an operation works on goes inside
#: ``seen_by_caller``.
_NEEDS_NO_CALLER_VIEW: dict[str, str] = {
    "connectors/targets/ops.py::_name_taken::select": (
        "targets.register: only whether the name is taken. A name is unique in the "
        "tenant, so a register with a taken name fails whoever can see that target. "
        "The answer holds no field of the row."
    ),
    "connectors/targets/register_secret_ref.py::machine_secret_ref_refusal::select": (
        "targets.register: reads only the stored credential paths of the tenant, to "
        "refuse a path that belongs to another target. The answer names only the "
        "path the caller sent."
    ),
}


def _name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else None


def _reads_the_target_table(call: ast.Call) -> bool:
    """True for ``select(Target...)`` and ``session.get(Target, ...)``."""
    if _name(call.func) not in {"select", "get"}:
        return False
    return any(
        isinstance(node, ast.Name) and node.id in _TARGET_MODELS
        for arg in call.args
        for node in ast.walk(arg)
    )


class _Lookups(ast.NodeVisitor):
    """Collect each target lookup of one module with its function and its view."""

    def __init__(self) -> None:
        self.found: list[tuple[str, str, bool, int]] = []
        self._functions: list[str] = []
        self._in_caller_view = 0

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Call(self, node: ast.Call) -> None:
        called = _name(node.func)
        if called in _RESOLVERS or _reads_the_target_table(node):
            function = self._functions[-1] if self._functions else "<module>"
            self.found.append((function, str(called), self._in_caller_view > 0, node.lineno))
        depth = 1 if called == _CALLER_VIEW else 0
        self._in_caller_view += depth
        self.generic_visit(node)
        self._in_caller_view -= depth


def _lookups() -> list[tuple[str, bool, int]]:
    """Every lookup as ``(<file>::<function>::<call>, inside seen_by_caller, line)``."""
    found = []
    for path in _READ:
        visitor = _Lookups()
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        where = path.relative_to(_SOURCE).as_posix()
        found += [
            (f"{where}::{function}::{called}", inside, line)
            for function, called, inside, line in visitor.found
        ]
    return found


def test_every_target_lookup_uses_the_caller_view_or_is_reviewed() -> None:
    lookups = _lookups()
    outside = {key: line for key, inside, line in lookups if not inside}

    not_reviewed = sorted(
        f"{key} (line {line})" for key, line in outside.items() if key not in _NEEDS_NO_CALLER_VIEW
    )
    assert not_reviewed == [], (
        f"a target lookup outside seen_by_caller that is not on the reviewed list: {not_reviewed}"
    )
    stale = set(_NEEDS_NO_CALLER_VIEW) - set(outside)
    assert stale == set(), f"the reviewed list names a lookup that is gone: {sorted(stale)}"


def test_the_operations_that_name_their_target_look_it_up_in_the_caller_view() -> None:
    """The lookups the check must find; an empty result would pass the check for nothing."""
    inside = {key for key, in_view, _ in _lookups() if in_view}

    assert inside == {
        "connectors/targets/high_risk_ops.py::_find::resolve_target_by_id",
        "connectors/targets/ops.py::targets_remove::resolve_target_by_id",
        "connectors/targets/ops.py::build_targets_remove_preview::resolve_target_by_id",
        "connectors/targets/update.py::targets_update::resolve_target_by_id",
        "connectors/targets/update.py::build_targets_update_preview::resolve_target_by_id",
        "connectors/targets/update.py::targets_update_card_warnings::resolve_target_by_id",
        "connectors/targets/probe.py::_seen_target::resolve_route_target",
    }


def test_the_check_finds_a_lookup_outside_the_caller_view() -> None:
    """The check on a made-up module: one lookup inside the view, three outside."""
    visitor = _Lookups()
    visitor.visit(
        ast.parse(
            "async def handler(session, operator, tenant_id, target_id):\n"
            "    seen = await seen_by_caller(\n"
            "        operator, await resolve_target_by_id(session, tenant_id, target_id)\n"
            "    )\n"
            "    row = await resolve_target_by_id(session, tenant_id, target_id)\n"
            "    other = await session.get(TargetORM, target_id)\n"
            "    names = await session.scalars(select(Target.name))\n"
            "    return await seen_by_caller(operator, row)\n"
        )
    )

    assert [(called, inside) for _, called, inside, _ in visitor.found] == [
        ("resolve_target_by_id", True),
        ("resolve_target_by_id", False),
        ("get", False),
        ("select", False),
    ]
