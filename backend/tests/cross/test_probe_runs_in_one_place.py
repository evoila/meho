# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Guard: every probe of a target runs through one function.

The REST probe, the ``targets.probe`` operation, the console's "Test
connection" and the console's "Re-probe" all call
:func:`~meho_backplane.api.v1.targets.probe_and_store_fingerprint`. Only that
function calls the product probe
(:func:`~meho_backplane.connectors._shared.fingerprint.fingerprint_or_unreachable`).
So a check added to it runs on every way. This test scans ``backend/src``
and fails when any other code calls the product probe.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src"

_PROBE = "fingerprint_or_unreachable"

#: The one module, and the one function in it, allowed to call the product probe.
_ALLOWED_MODULE = Path("meho_backplane/api/v1/targets.py")
_ALLOWED_FUNCTION = "probe_and_store_fingerprint"


def find_probe_calls(source: str) -> list[tuple[int, str | None]]:
    """Return ``(line, enclosing function)`` for each call of the product probe in *source*.

    A call by name (``fingerprint_or_unreachable(...)``), a call by the name
    an import binds (``from ... import fingerprint_or_unreachable as probe``,
    then ``probe(...)``) and a call on a module
    (``fingerprint.fingerprint_or_unreachable(...)``) all count.
    """
    tree = ast.parse(source)
    names = {_PROBE}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(a.asname or a.name for a in node.names if a.name == _PROBE)
    found: list[tuple[int, str | None]] = []

    def visit(node: ast.AST, function: str | None) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            function = getattr(node, "name", function)
        if isinstance(node, ast.Call):
            func = node.func
            by_name = isinstance(func, ast.Name) and func.id in names
            on_module = isinstance(func, ast.Attribute) and func.attr == _PROBE
            if by_name or on_module:
                found.append((node.lineno, function))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return found


def test_only_the_shared_function_calls_the_product_probe() -> None:
    calls: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        relative = path.relative_to(_SRC)
        for line, function in find_probe_calls(path.read_text()):
            calls.append(f"{relative}:{line} in {function}")
    allowed = [c for c in calls if c.startswith(f"{_ALLOWED_MODULE}:")]
    assert len(allowed) == 1, calls
    assert allowed[0].endswith(f" in {_ALLOWED_FUNCTION}"), calls
    assert calls == allowed, (
        f"call {_ALLOWED_FUNCTION} instead of {_PROBE}, so every probe runs the same checks: "
        f"{calls}"
    )


@pytest.mark.parametrize(
    ("snippet", "line"),
    [
        ("async def reprobe(c, t, o):\n    return await fingerprint_or_unreachable(c, t, o)\n", 2),
        (
            "from meho_backplane.connectors._shared import fingerprint\n"
            "async def reprobe(c, t, o):\n"
            "    return await fingerprint.fingerprint_or_unreachable(c, t, o)\n",
            3,
        ),
        (
            "from meho_backplane.connectors._shared.fingerprint import (\n"
            "    fingerprint_or_unreachable as probe,\n"
            ")\n"
            "async def reprobe(c, t, o):\n"
            "    return await probe(c, t, o)\n",
            5,
        ),
    ],
    ids=["by-name", "on-module", "by-alias"],
)
def test_guard_finds_a_second_call_place(snippet: str, line: int) -> None:
    assert find_probe_calls(snippet) == [(line, "reprobe")]


def test_guard_skips_a_function_of_another_name() -> None:
    source = "async def f(c, t):\n    return await c.fingerprint(t)\n"
    assert find_probe_calls(source) == []
