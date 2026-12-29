# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Guards for the declared output schemas and what ``tools/call`` sends (#2774, #4714).

MCP 2025-06-18 §Tools/Output Schema: a tool that lists an ``outputSchema``
**MUST** return ``structuredContent`` that conforms to it, or Claude's
frontend fails the call. MEHO lists no ``outputSchema`` in any session, so
it sends each result once, as JSON text.

Three guard families live here:

* **What is sent** — ``tools/list`` has no ``outputSchema`` and
  ``tools/call`` no ``structuredContent``, for a declaring tool too.
* **Schema well-formedness** — every declared ``outputSchema`` is a
  valid JSON Schema 2020-12 document whose root is ``type: object``.
* **Declaring-set pin** — the exact set of declaring tools is pinned so
  a new declaration cannot land without a per-tool payload-conformance
  scenario in ``tests/test_mcp_output_schema_conformance.py`` (the
  companion file that validates real handler results against the
  declared schemas).
"""

from __future__ import annotations

import json
from typing import Any

import jsonschema
import pytest

from meho_backplane.auth.operator import TenantRole
from meho_backplane.mcp import registry as mcp_registry
from meho_backplane.mcp.handlers import _tool_result_is_error
from meho_backplane.mcp.registry import ToolDefinition, _wire_safe_output_schema
from meho_backplane.operations.delivery_budget import (
    measure_delivered_wire_bytes,
    sent_wire_bytes,
)
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import (
    client_with_operator,  # noqa: F401 -- pytest-discovered fixture
    isolated_registry,  # noqa: F401 -- pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 -- pytest-discovered autouse fixture
)

#: Every tool on the registry that declares an ``outputSchema``. Pinned
#: exactly: adding a declaration without extending this set (AND adding a
#: payload-conformance scenario in
#: ``tests/test_mcp_output_schema_conformance.py``) fails
#: ``test_declaring_tool_set_is_pinned`` with instructions. The issue
#: (#2774) counted 12 on v0.27.0; five operation/JSONFlux tools declared
#: schemas between v0.27.0 and this pin.
EXPECTED_DECLARING_TOOLS: frozenset[str] = frozenset(
    {
        "call_operation",
        "check_operation_run",
        "meho_automation_list",
        "create_doc_collections",
        "delete_doc_collections",
        "update_doc_collections",
        "list_doc_collections",
        "list_operation_groups",
        "list_targets",
        "meho_audit_replay",
        "meho_topology_annotate",
        "meho_topology_bulk_import",
        "meho_topology_create_node",
        "meho_topology_delete_node",
        "meho_topology_unannotate",
        "meho_targets_register",
        "meho_targets_update",
        "preview_operation",
        "query_audit",
        "query_topology",
        "result_query",
        "search_memory",
        "search_operations",
    }
)


def _declaring_tools() -> dict[str, ToolDefinition]:
    """Every registered tool with a non-None ``outputSchema``, by name."""
    return {
        defn.name: defn
        for defn, _handler in mcp_registry._TOOLS.values()
        if defn.outputSchema is not None
    }


# ---------------------------------------------------------------------------
# Declaring-set pin + schema well-formedness
# ---------------------------------------------------------------------------


def test_declaring_tool_set_is_pinned() -> None:
    """The set of outputSchema-declaring tools matches the pinned roster.

    A new declaration is a new contract about the tool's answer. Landing
    one requires (a) extending :data:`EXPECTED_DECLARING_TOOLS` and (b)
    adding a payload-conformance scenario to
    ``tests/test_mcp_output_schema_conformance.py`` so the contract is
    machine-checked against a real handler result.
    """
    declaring = set(_declaring_tools())
    unexpected = declaring - EXPECTED_DECLARING_TOOLS
    missing = EXPECTED_DECLARING_TOOLS - declaring
    assert not unexpected, (
        f"new outputSchema declaration(s) {sorted(unexpected)}: add each to "
        "EXPECTED_DECLARING_TOOLS and add a payload-conformance scenario in "
        "tests/test_mcp_output_schema_conformance.py"
    )
    assert not missing, (
        f"tool(s) {sorted(missing)} dropped their outputSchema declaration: "
        "remove them from EXPECTED_DECLARING_TOOLS and from the conformance "
        "scenarios (dropping a declaration is spec-legal — see #2774)"
    )


def test_every_declared_output_schema_is_valid_2020_12() -> None:
    """Every declared ``outputSchema`` is a well-formed 2020-12 schema.

    ``jsonschema.validate`` in the conformance suite would raise
    ``SchemaError`` on a malformed document — which reads as a tool
    failure, not a schema bug. Check the schemas themselves.
    """
    for name, defn in sorted(_declaring_tools().items()):
        schema = defn.outputSchema
        assert schema is not None
        jsonschema.Draft202012Validator.check_schema(schema)
        # A tool answers with a JSON *object*. A non-object root could
        # never validate any result.
        assert schema.get("type") == "object", (
            f"{name}: outputSchema root must be type 'object', got {schema.get('type')!r}"
        )


def test_to_wire_writes_the_declared_output_schema() -> None:
    """``to_wire`` writes the declared ``outputSchema``, with no ``null`` in an ``enum``.

    That is the only change. ``tests/test_mcp_strict_output_schemas.py`` checks it.
    The generated MCP contract file is made from it.
    """
    for name, defn in sorted(_declaring_tools().items()):
        wire = defn.to_wire()
        assert wire.get("outputSchema") == _wire_safe_output_schema(defn.outputSchema), (
            f"{name}: to_wire() must write outputSchema, changed only for a null in an enum"
        )


# ---------------------------------------------------------------------------
# What the dispatcher sends
# ---------------------------------------------------------------------------


def _tools_call(
    client: Any,
    name: str,
    arguments: dict[str, Any],
    *,
    req_id: int = 1,
) -> Any:
    return post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


@pytest.mark.parametrize(
    "client_with_operator",
    [TenantRole.TENANT_ADMIN],
    indirect=True,
)
def test_declaring_tool_result_is_sent_once_as_text(
    client_with_operator: Any,  # noqa: F811 — pytest indirect fixture
) -> None:
    """A declaring tool's result is on the wire once, in the text block.

    ``meho_topology_create_node`` is the cheapest declaring tool (no
    seeding required — the node insert is the operation).
    """
    client, _op = client_with_operator
    response = _tools_call(
        client,
        "meho_topology_create_node",
        {"kind": "vault-role", "name": "structured-content-pin"},
    )
    assert response.status_code == 200
    body = response.json()
    assert "error" not in body, body
    result = body["result"]
    assert result["isError"] is False
    assert set(result) == {"content", "isError"}
    payload = json.loads(result["content"][0]["text"])

    # #3641: the real size count is exactly this block as it sits in the
    # response body. The ceilings count more, so their count is never smaller.
    text_block = _body_encode(result["content"][0]["text"])
    assert text_block in response.content
    assert sent_wire_bytes(payload) == len(text_block)
    assert measure_delivered_wire_bytes(payload) > len(text_block)


@pytest.mark.parametrize(
    "client_with_operator",
    [TenantRole.TENANT_ADMIN],
    indirect=True,
)
@pytest.mark.parametrize("url", ["/mcp", "/mcp?texts=short", "/mcp?results=structured"])
def test_no_session_lists_an_output_schema_or_gets_structured_content(
    client_with_operator: Any,  # noqa: F811 — pytest indirect fixture
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    """``tools/list`` and ``tools/call`` agree in every session (#4714).

    The listing has no ``outputSchema``, so the result has no
    ``structuredContent``: the client never sees a declared schema without
    a structured result. The text block has the whole JSON result. The old
    switch and the two old URL options change nothing, so a client that
    still sends one of them keeps working and still gets the full text.
    """
    monkeypatch.setenv("MCP_SHORT_TOOL_TEXTS", "false")
    get_settings.cache_clear()
    client, _op = client_with_operator
    listed = client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
    assert not [t["name"] for t in listed["result"]["tools"] if "outputSchema" in t]

    assert "outputSchema" in mcp_registry._TOOLS["list_targets"][0].to_wire()
    call = {"name": "list_targets", "arguments": {}}
    response = client.post(
        url, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call}
    )
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is False
    assert "structuredContent" not in result
    assert isinstance(json.loads(result["content"][0]["text"]), dict)


def _body_encode(value: Any) -> bytes:
    """Encode *value* as the JSON-RPC response body writes it."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize(
    ("tool_name", "status", "expected"),
    [
        ("call_operation", "ok", False),
        ("call_operation", "awaiting_approval", False),
        ("call_operation", "error", True),
        ("call_operation", "denied", True),
        ("call_operation", "rate_limited", True),
        ("check_operation_run", "ok", False),
        ("check_operation_run", "awaiting_approval", False),
        ("check_operation_run", "pending", False),
        ("check_operation_run", "running", False),
        ("check_operation_run", "error", True),
        ("check_operation_run", "denied", True),
        ("check_operation_run", "rate_limited", True),
        ("preview_operation", "ok", False),
        ("preview_operation", "unavailable", False),
        ("preview_operation", "error", True),
        ("meho_runbook_next", "error", False),
    ],
)
def test_is_error_follows_operation_result_status(
    tool_name: str, status: str, expected: bool
) -> None:
    """``isError`` is true only for a failed ``OperationResult`` envelope.

    MCP 2025-06-18 §Tools/Error Handling reports a caught business or API
    failure as ``isError: true``. A call that waits for approval is a
    successful hand-off, so it stays ``false``. A tool that does not return
    an ``OperationResult`` envelope keeps ``false`` even if its payload has
    a ``status`` key.
    """
    assert _tool_result_is_error(tool_name, {"status": status}) is expected
