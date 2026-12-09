# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Rule 10 of the operation contract check: which connector marked a ``safe`` write.

A connector marks a write that is ``safe`` on purpose with
:func:`meho_backplane.op_classes.declare_safe_writes`. That registry keeps the
operation ids, not the connector that marked them. Two connectors can register
the same operation id. So the check takes the mark of a row only from the
row's own connector: the package that holds the row's handler. The mark of
another connector with the same id does not count.

The check reads the ``declare_safe_writes`` calls from the source of the loaded
modules of that package. The ids of a call are texts, named constants of the
module, or a tuple, list or set of those. A call in another form fails with a
message that names the module.

Used by ``test_operation_contracts.py``; tested with fake connector packages in
``test_operation_contract_rules.py``.
"""

from __future__ import annotations

import ast
import inspect
import sys
from collections.abc import Iterator, Mapping
from typing import Final

from meho_backplane.op_classes import is_safe_write

_DECLARE: Final[str] = "declare_safe_writes"
_BACKPLANE: Final[str] = "meho_backplane"


def connector_package(handler_ref: str) -> str:
    """The package of the connector that holds the handler *handler_ref*.

    ``meho_backplane.connectors.github`` for every handler below it. For a
    connector outside the backplane, its top-level package.
    """
    parts = handler_ref.split(".")
    return ".".join(parts[:3]) if parts[0] == _BACKPLANE else parts[0]


def _declare_calls(source: str) -> Iterator[ast.Call]:
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name == _DECLARE:
            yield node


def _ids(node: ast.expr, names: Mapping[str, object], module: str) -> set[str]:
    value: object = None
    if isinstance(node, ast.Constant):
        value = node.value
    elif isinstance(node, ast.Name):
        value = names.get(node.id)
    elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return set().union(*(_ids(item, names, module) for item in node.elts))
    if isinstance(value, str):
        return {value}
    if isinstance(value, (tuple, list, set, frozenset)) and all(
        isinstance(item, str) for item in value
    ):
        return set(value)
    raise AssertionError(
        f"{module}: the contract check cannot read the ids of a {_DECLARE} call; "
        "write them as texts or as named constants of the module"
    )


def safe_writes_declared_in(package: str) -> frozenset[str]:
    """The operation ids that the loaded modules of *package* pass to ``declare_safe_writes``."""
    found: set[str] = set()
    for name, module in list(sys.modules.items()):
        if name != package and not name.startswith(f"{package}."):
            continue
        try:
            source = inspect.getsource(module)
        except (OSError, TypeError):
            continue
        if _DECLARE not in source:
            continue
        for call in _declare_calls(source):
            for arg in call.args:
                found |= _ids(arg, vars(module), name)
    return frozenset(found)


def declared_by_own_connector(op_id: str, handler_ref: str | None) -> bool:
    """True when the connector that holds the handler marked *op_id* as a ``safe`` write."""
    if not handler_ref or not is_safe_write(op_id):
        return False
    return op_id in safe_writes_declared_in(connector_package(handler_ref))
