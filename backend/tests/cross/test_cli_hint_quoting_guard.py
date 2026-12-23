# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Contract tests for the shared CLI command hint quoting helper.

Every remediation hint that puts a stored value (target name, secret path,
agent id, connector id) into a ``meho`` CLI command must route through
:mod:`meho_backplane.operations._cli_hint`:

* Values in the safe character set (ASCII letters, digits, ``-``, ``_``,
  ``.``, ``/``, never starting with ``-``; plus an explicit
  ``agent:<safe-name>`` form when ``allow_agent_prefix=True``) are quoted
  with :func:`shlex.quote`.
* Values outside the safe set (and non-``str`` inputs) fail closed: control
  characters, newlines, and ANSI escapes are escaped visibly on a single
  line and no ready-to-paste command is printed.

The AST guard scans every module in ``backend/src/meho_backplane`` for
f-strings, ``.format(...)``, ``%``-formatting, and ``+`` concatenation that
embed dynamic values into a ``meho `` command, allowing only an explicit
per-function allowlist (with stale-entry detection and negative self-tests).
"""

from __future__ import annotations

import ast
import re
import shlex
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.auth.permissions import _no_grant_refusal
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
    TargetSecretUnconfiguredError,
)
from meho_backplane.connectors.resolver import stale_openbao_probe_hint
from meho_backplane.connectors.targets.ops import _probe_next_step
from meho_backplane.operations._cli_hint import (
    escape_hint_value,
    format_meho_command,
    format_meho_command_bare,
    is_safe_hint_value,
    shell_safe_arg,
    value_on_own_line,
)
from meho_backplane.operations._errors.connector_auth import (
    _restage_find_ref,
    _restage_other_store,
    _restage_vault_put,
)
from meho_backplane.operations._errors.vault_access import result_connector_vault_forbidden
from meho_backplane.operations._errors_target_secret import (
    result_target_no_login,
    result_target_secret_not_found,
)
from meho_backplane.operations._preview_steps import _how_to_change_grant
from meho_backplane.operations.ingest.exceptions import LegacyTenantConnectorCopyError
from meho_backplane.operations.ingest.list_connectors import _legacy_tenant_copy_hint

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "meho_backplane"

_UNSAFE_VALUES = (
    "db;id",
    "$(whoami)",
    "-rf",
    "a b",
    "it's",
    "bad\nline",
    "x\n`meho targets delete -- prod`",
    "esc\x1b[2K",
    "nul\x00byte",
    "tab\there",
    "café",
    "\uff4deho",
)

# Per-(module, enclosing_function) allowlist for non-stored-value commands
# (server-minted UUIDs, built-in catalog constants, or _cli_hint itself).
# Stale entries fail the guard test.
_ALLOWED_MEHO_COMMAND_SITES: dict[tuple[str, str], str] = {
    ("operations/_cli_hint.py", "format_meho_command_bare"): "the shared quoting helper itself",
    ("operations/_errors/connector_auth.py", "_restage_find_ref"): (
        "uses _shell_arg and _own_line from _cli_hint"
    ),
    ("operations/_errors/connector_auth.py", "_restage_vault_put"): (
        "uses _shell_arg and _own_line from _cli_hint"
    ),
    ("operations/_errors/connector_auth.py", "_restage_other_store"): (
        "uses _shell_arg and _own_line from _cli_hint"
    ),
    ("api/v1/_wait_for_approval.py", "dispatch_rest_write"): (
        "interpolates server-minted approval request UUID"
    ),
    ("checks/park_notify.py", "_body"): "interpolates server-minted sensor UUID",
    ("checks/sensor_run.py", "request_sensor_run"): "interpolates server-minted sensor UUID",
    ("core/vault_init.py", "set_up"): "English prose naming Keycloak realm meho, not a CLI command",
    ("mcp/tools/_call_operation_async.py", "_unknown_run_for"): (
        "interpolates server-minted approval request UUID"
    ),
    ("mcp/tools/sensors.py", "_results_handler"): "interpolates server-minted sensor UUID",
    ("operations/requester_run_text.py", "rest_cli_step"): (
        "interpolates server-minted approval UUID"
    ),
    ("operations/requester_run_text.py", "mcp_step"): ("interpolates server-minted approval UUID"),
    ("operations/requester_run_text.py", "approved_step"): (
        "interpolates server-minted approval UUID"
    ),
    ("operations/ingest/list_connectors.py", "_next_step_for_registered"): (
        "interpolates built-in catalog/registry product and version"
    ),
    ("ui/routes/audit/stored_session.py", "stored_session_context"): (
        "interpolates stored session id for UI drawer copy box"
    ),
}

_MEHO_DYNAMIC_RE = re.compile(r"\bmeho [^\n`]*\{\.\.\.\}")


def _agent_operator(name: str) -> Operator:
    return Operator(
        sub=name,
        email="agent@example.test",
        roles=frozenset({"operator"}),
        raw_jwt="stub-token",
        tenant_id=uuid.uuid4(),
        tenant_role="operator",
        principal_kind=PrincipalKind.AGENT,
        client_id=name if name.startswith("agent:") else None,
    )


def _string_template_from_expr(node: ast.AST) -> str | None:
    """Flatten a dynamic string expression (f-string, .format, %, +) with ``{...}`` markers."""
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        has_dynamic = False
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                has_dynamic = True
                parts.append("{...}")
        return "".join(parts) if has_dynamic else None

    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
        and isinstance(node.func.value, ast.Constant)
        and isinstance(node.func.value.value, str)
    ):
        return re.sub(r"\{[^{}]*\}", "{...}", node.func.value.value)

    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Mod)
        and isinstance(node.left, ast.Constant)
        and isinstance(node.left.value, str)
    ):
        return re.sub(r"%(?:\([^)]+\))?[sdri]", "{...}", node.left.value)

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        pieces: list[str] = []
        has_dynamic = False

        def _collect(expr: ast.AST) -> bool:
            nonlocal has_dynamic
            if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
                return _collect(expr.left) and _collect(expr.right)
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                pieces.append(expr.value)
                return True
            has_dynamic = True
            pieces.append("{...}")
            return True

        _collect(node)
        if has_dynamic and any(p != "{...}" for p in pieces):
            return "".join(pieces)

    return None


def _scan_module_for_meho_commands(source: str, rel: str) -> list[tuple[str, int, str]]:
    """Return ``(enclosing_func_name, lineno, template)`` hits in *source*."""
    tree = ast.parse(source, filename=rel)
    hits: list[tuple[str, int, str]] = []

    def _visit(node: ast.AST, func_name: str, inside_add: bool = False) -> None:
        next_func = func_name
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            next_func = node.name

        is_add = isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
        if not (is_add and inside_add):
            template = _string_template_from_expr(node)
            if template is not None and _MEHO_DYNAMIC_RE.search(template):
                hits.append((next_func, getattr(node, "lineno", 0), template))

        for child in ast.iter_child_nodes(node):
            _visit(child, next_func, inside_add=is_add)

    _visit(tree, "<module>")
    return hits


def test_safe_and_unsafe_hint_values() -> None:
    for safe in ("vrli-lab", "prod_db.01", "tenants/abc/db-1"):
        assert is_safe_hint_value(safe)
        assert shell_safe_arg(safe) == shlex.quote(safe)

    assert not is_safe_hint_value("agent:demo")
    assert is_safe_hint_value("agent:demo", allow_agent_prefix=True)
    assert is_safe_hint_value("agent:demo_1.a/b-c", allow_agent_prefix=True)

    # Colon edge cases: only ``agent:<safe-name>`` is accepted.
    for bad_colon in (":", "agent:", "agent:-rf", "a:b:c", "user:x", "x:agent:y", "agent:a:b"):
        assert not is_safe_hint_value(bad_colon)
        assert not is_safe_hint_value(bad_colon, allow_agent_prefix=True)
        assert shell_safe_arg(bad_colon, allow_agent_prefix=True) is None

    for unsafe in ("", *_UNSAFE_VALUES):
        assert not is_safe_hint_value(unsafe)
        assert not is_safe_hint_value(unsafe, allow_agent_prefix=True)
        assert shell_safe_arg(unsafe) is None

    # Non-string inputs fail closed rather than raising AttributeError.
    for non_str in (None, 123, uuid.uuid4(), ["a"]):
        assert not is_safe_hint_value(non_str)
        assert shell_safe_arg(non_str) is None
        own, cmd = format_meho_command("targets probe", value_label="target name", value=non_str)
        assert cmd is None
        assert "no ready-to-paste command is shown" in own


def test_escape_hint_value_escapes_control_chars_and_prevents_line_injection() -> None:
    injected = "x\n`meho targets delete -- prod`"
    escaped = escape_hint_value(injected)
    assert "\n" not in escaped
    assert escaped == "x\\n`meho targets delete -- prod`"

    ansi = "esc\x1b[2K\x00\t\r"
    escaped_ansi = escape_hint_value(ansi)
    assert "\x1b" not in escaped_ansi
    assert "\x00" not in escaped_ansi
    assert "\t" not in escaped_ansi
    assert "\r" not in escaped_ansi
    assert escaped_ansi == "esc\\x1b[2K\\x00\\t\\r"

    own = value_on_own_line("target name", injected)
    assert "\n`meho targets delete" not in own
    assert f"\n{escaped}\n" in own


def test_format_meho_command_and_bare() -> None:
    own, cmd = format_meho_command(
        "targets probe", value_label="target name", value="prod-01", positional_sep=True
    )
    assert own == ""
    assert cmd == "`meho targets probe -- prod-01`"

    own_bare, bare = format_meho_command_bare(
        "connector delete", value_label="connector id", value="vrli-rest-9.0"
    )
    assert own_bare == ""
    assert bare == "meho connector delete vrli-rest-9.0"

    own_bad, cmd_bad = format_meho_command(
        "targets probe", value_label="target name", value="db;id", positional_sep=True
    )
    assert cmd_bad is None
    assert "\ndb;id\n" in own_bad


@pytest.mark.parametrize("bad", _UNSAFE_VALUES)
def test_no_grant_refusal_hides_command_and_escapes_control_chars(bad: str) -> None:
    agent_name = bad if bad.startswith("-") else f"agent:{bad}"
    res = _no_grant_refusal(operator=_agent_operator(agent_name), op_id="demo.op")
    assert res is not None
    _verdict, reason = res
    assert "`meho agent grant create" not in reason
    assert "no ready-to-paste command is shown" in reason
    shown = escape_hint_value(agent_name)
    assert f"\n{shown}\n" in reason
    assert "\x1b" not in reason
    assert "\x00" not in reason
    assert "\n`meho targets delete" not in reason


def test_no_grant_refusal_keeps_command_for_safe_agent() -> None:
    res = _no_grant_refusal(operator=_agent_operator("agent:demo"), op_id="demo.op")
    assert res is not None
    _verdict, reason = res
    assert (
        "`meho agent grant create --principal agent:demo --op <pattern> --verdict <verdict>`"
        in reason
    )


@pytest.mark.parametrize("bad", _UNSAFE_VALUES)
def test_preview_step_grant_hint_hides_command_for_unsafe_agent(bad: str) -> None:
    agent_name = bad if bad.startswith("-") else f"agent:{bad}"
    text = _how_to_change_grant(agent_name)
    assert "`meho agent grant list" not in text
    assert "no ready-to-paste command is shown" in text
    assert f"\n{escape_hint_value(agent_name)}\n" in text
    assert "\x1b" not in text


def test_preview_step_grant_hint_keeps_command_for_safe_agent() -> None:
    text = _how_to_change_grant("agent:demo")
    assert "`meho agent grant list --principal agent:demo`" in text


@pytest.mark.parametrize("bad", _UNSAFE_VALUES)
def test_vault_access_hints_hide_command_and_escape_target_name(bad: str) -> None:
    tenant_id = uuid.uuid4()
    derived_ref = f"tenants/{tenant_id}/{bad}"
    shown = escape_hint_value(bad)
    target_derived = SimpleNamespace(
        name=bad,
        secret_ref=derived_ref,
        tenant_id=tenant_id,
        extras={},
    )
    res_derived = result_connector_vault_forbidden(
        "demo.op",
        TargetSecretForbiddenError(target_name=bad, secret_ref=derived_ref),
        target_derived,
        1.0,
        expected_secret_ref=derived_ref,
    )
    assert res_derived.error is not None
    assert "`meho targets update" not in res_derived.error
    assert "no ready-to-paste command is shown" in res_derived.error
    assert f"\n{shown}\n" in res_derived.error
    assert "\x1b" not in res_derived.error
    assert "\n Do NOT" not in res_derived.error

    target_own = SimpleNamespace(
        name=bad,
        secret_ref="custom/secret/path",
        tenant_id=tenant_id,
        extras={},
    )
    res_own = result_connector_vault_forbidden(
        "demo.op",
        TargetSecretForbiddenError(target_name=bad, secret_ref="custom/secret/path"),
        target_own,
        1.0,
        expected_secret_ref=derived_ref,
    )
    assert res_own.error is not None
    assert "`meho targets update" not in res_own.error
    assert "no ready-to-paste command is shown" in res_own.error
    assert f"\n{shown}\n" in res_own.error
    assert "\x1b" not in res_own.error
    assert "\n Do NOT" not in res_own.error


@pytest.mark.parametrize("bad", _UNSAFE_VALUES)
def test_target_secret_not_found_hides_command_for_unsafe_target_name(bad: str) -> None:
    exc = TargetSecretNotFoundError(
        target_name=bad,
        secret_ref="custom/ref",
    )
    res = result_target_secret_not_found(
        "demo.op",
        exc,
        duration_ms=1.0,
        tenant_id=uuid.uuid4(),
    )
    assert res.error is not None
    assert "`meho targets update" not in res.error
    assert "no ready-to-paste command is shown" in res.error
    assert f"\n{escape_hint_value(bad)}\n" in res.error
    assert "\x1b" not in res.error


@pytest.mark.parametrize("bad", _UNSAFE_VALUES)
def test_target_no_login_hides_command_for_unsafe_target_name(bad: str) -> None:
    exc = TargetSecretUnconfiguredError(target_name=bad)
    res = result_target_no_login("demo.op", exc, duration_ms=1.0)
    assert res.error is not None
    assert "`meho targets update" not in res.error
    assert "no ready-to-paste command is shown" in res.error
    assert f"\n{escape_hint_value(bad)}\n" in res.error
    assert "\x1b" not in res.error
    assert "\x00" not in res.error


def test_target_no_login_keeps_command_for_safe_target_name() -> None:
    exc = TargetSecretUnconfiguredError(target_name="kc-prod")
    res = result_target_no_login("demo.op", exc, duration_ms=1.0)
    assert res.error is not None
    assert "`meho targets update kc-prod --secret-ref <path>`" in res.error
    assert "no ready-to-paste command is shown" not in res.error


@pytest.mark.parametrize("bad", _UNSAFE_VALUES)
def test_legacy_connector_exception_and_next_step_hide_command_for_unsafe_id(bad: str) -> None:
    exc = LegacyTenantConnectorCopyError(
        connector_id=bad,
        legacy_product="oldprod",
        product="newprod",
        tenant_id=uuid.uuid4(),
    )
    assert "`meho connector delete" not in exc.message
    assert "no ready-to-paste command is shown" in exc.message
    assert f"\n{escape_hint_value(bad)}\n" in exc.message
    assert "\n See docs" not in exc.message

    # Build a parseable ``<impl>-<version>`` id that always produces a NextStep.
    unsafe_id = "-vrli-rest-1.0" if bad == "-rf" else f"vrli-{bad}-1.0"
    step = _legacy_tenant_copy_hint(
        unsafe_id,
        product="oldprod",
        tenant_uuid=uuid.uuid4(),
    )
    assert step is not None
    assert not step.verb.startswith("meho connector delete")
    assert "no ready-to-paste command is shown" in step.rationale
    assert f"\n{escape_hint_value(unsafe_id)}\n" in step.rationale


def test_legacy_connector_next_step_marks_truncation_for_very_long_unsafe_id() -> None:
    long_id = "vrli-" + ("a;b" * 200) + "-1.0"
    step = _legacy_tenant_copy_hint(
        long_id,
        product="oldprod",
        tenant_uuid=uuid.uuid4(),
    )
    assert step is not None
    assert len(step.rationale) <= 512
    assert step.rationale.endswith("... (truncated)\n")


@pytest.mark.parametrize("bad", _UNSAFE_VALUES)
def test_connector_auth_and_probe_hints_hide_command_for_unsafe_values(bad: str) -> None:
    shown = escape_hint_value(bad)
    find_ref = _restage_find_ref(bad)
    assert "`meho targets describe <target>`" in find_ref
    assert "`meho targets update <target> --secret-ref <ref>`" in find_ref
    assert "no ready-to-paste command is shown" in find_ref
    assert f"\n{shown}\n" in find_ref

    own_line, put_cmd = _restage_vault_put(bad)
    assert "<path>" in put_cmd
    assert "no ready-to-paste command is shown" in own_line
    assert f"\n{shown}\n" in own_line

    gsm = _restage_other_store("gsm", "proj/sec/versions/1", bad)
    assert "`meho targets update <target> --secret-ref <ref>`" in gsm
    assert "no ready-to-paste command is shown" in gsm
    assert f"\n{shown}\n" in gsm

    target = SimpleNamespace(
        product="vault",
        name=bad,
        version="2.7.1",
        fingerprint={"product": "vault"},
    )
    bao_hint = stale_openbao_probe_hint(target)
    assert bao_hint is not None
    assert "`meho targets probe" not in bao_hint
    assert "no ready-to-paste command is shown" in bao_hint
    assert f"\n{shown}\n" in bao_hint

    probe_hint = _probe_next_step(bad)
    assert "`meho targets probe" not in probe_hint
    assert "no ready-to-paste command is shown" in probe_hint
    assert f"\n{shown}\n" in probe_hint


def test_ast_guard_catches_planted_violations() -> None:
    """Negative self-test: the AST guard catches f-strings, .format, %, +, and mid-string hints."""
    snippets = [
        'def f(x):\n    return f"Run `meho targets probe -- {x}`"\n',
        'def f(x):\n    return "Run `meho targets probe -- {}`".format(x)\n',
        'def f(x):\n    return "Run meho targets probe -- %s" % x\n',
        'def f(x):\n    return "Run: meho connector delete " + x\n',
        'def f(x):\n    return f"Run: meho targets probe {x}"\n',
    ]
    for snippet in snippets:
        hits = _scan_module_for_meho_commands(snippet, "planted.py")
        assert hits, f"AST guard missed planted snippet: {snippet!r}"


def test_every_meho_command_hint_uses_cli_hint_helper() -> None:
    """AST guard: no dynamic ``meho `` command string may bypass ``_cli_hint``."""
    violations: list[str] = []
    seen_allowed: set[tuple[str, str]] = set()
    for path in sorted(_SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(_SRC_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        if "meho " not in source:
            continue
        for func_name, lineno, template in _scan_module_for_meho_commands(source, rel):
            key = (rel, func_name)
            if key in _ALLOWED_MEHO_COMMAND_SITES:
                seen_allowed.add(key)
                continue
            violations.append(f"{rel}:{lineno} ({func_name}): {template!r}")

    assert not violations, (
        "Every hint that interpolates a stored value into a `meho ...` command "
        "must build it through meho_backplane.operations._cli_hint:\n" + "\n".join(violations)
    )

    stale = sorted(set(_ALLOWED_MEHO_COMMAND_SITES) - seen_allowed)
    assert not stale, "Remove stale entries from _ALLOWED_MEHO_COMMAND_SITES:\n" + "\n".join(
        f"{mod}::{fn}" for mod, fn in stale
    )
