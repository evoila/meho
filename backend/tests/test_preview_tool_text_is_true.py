# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``preview_operation`` tool text is true for every built-in operation.

The tests read the tool text an agent gets (full and short). They then ask the
agent preview of every built-in typed or multi-step operation, and check the
answer against what the text says:

* a destructive operation previews;
* one that writes, makes, reads or uses a credential previews when it has its
  own safe preview;
* one that needs approval previews;
* one that needs no approval previews when it is not marked ``safe``. A write
  marked ``safe`` gets no preview.

A preview is an answer with ``status="ok"`` and a ``preview_hash``. An
operation the text promises a preview for is called with a valid input: the
params of ``tests/test_effect_sentences.py``, or else the first example of
the operation's own parameter schema. An operation with no valid input from
these two places is checked by its own test, which names each error it
accepts and why.

One more case: ``targets.register`` previews at its built-in risk level and
when an admin raises its risk level to ``destructive``.

The kinds come from where the preview decides: the credential classes of
``operations/_preview.py``.
"""

from __future__ import annotations

import importlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import respx

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.targets.high_risk_ops import (
    TARGETS_MARK_HIGH_RISK_OP_ID,
    TARGETS_UNMARK_HIGH_RISK_OP_ID,
)
from meho_backplane.connectors.targets.ops import TARGETS_REGISTER_OP_ID
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.mcp import registry as mcp_registry
from meho_backplane.mcp.registry import tool_for_settings
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations._preview import _SENSITIVE_CLASSES, has_preview_builder
from meho_backplane.operations._request_preview import _is_previewable, preview_dispatch
from meho_backplane.operations.ingest import ReviewService
from meho_backplane.operations.level_fit import is_built_in
from meho_backplane.operations.op_class_of import descriptor_op_class
from meho_backplane.operations.target_param import declared_target_param
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import caller_view
from tests._agent_grants import give_read_everything
from tests._targets_helpers import _insert_target
from tests.approval_table import register_all_descriptors
from tests.mcp_test_fixtures import build_operator
from tests.test_effect_sentences import _CASES as _EFFECT_CASES
from tests.test_effect_sentences import seed_topology_cases
from tests.test_operations_request_preview import _FakeTarget, _make_operator

_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007827")

#: The word the text uses for each credential class that gets no preview.
_CLASS_WORDS = {
    "credential_write": "writes",
    "credential_mint": "makes",
    "credential_read": "reads",
    "credential_use": "uses",
}
_CREDENTIAL_KIND = "writes, makes, reads or uses a credential"

#: What the full (hosted-run) and short (MCP) tool texts say: each sentence must be in it.
_TEXT_SAYS: dict[bool, tuple[str, ...]] = {
    False: (
        '`status="unavailable"` (no single literal HTTP request), except a write or an '
        'approval-gated one: it returns `status="ok"`',
        f"A typed/composite op that {_CREDENTIAL_KIND} (for example "
        '`keycloak.user.reset_password`) with its own safe preview returns `status="ok"`',
        'One with no safe preview of its own stays `status="unavailable"`, unless it is '
        "destructive.",
        'A typed op marked `safe` that needs no approval stays `status="unavailable"`, also '
        "when it writes.",
    ),
    True: (
        'A typed operation gives `status="unavailable"`, except a write or an approval-gated one:',
        'A write marked `safe` that needs no approval stays `status="unavailable"`.',
        f"A typed one that {_CREDENTIAL_KIND} and has its own safe preview shows a `preview_hash`",
        "Without one, a destructive one shows the redacted params and a `preview_hash`; any "
        'other stays `status="unavailable"`.',
    ),
}

#: The operations whose first schema example is not a valid input: it fails the
#: schema check (a placeholder value) or the check that runs ahead of the wait
#: for approval (it needs a realm or an object that only a real target has).
_EXAMPLE_IS_NOT_A_VALID_INPUT = frozenset(
    {
        "azure.role.assignment.create",
        "azure.role.assignment.delete",
        "gh.composite.branch_commit_files",
        "gh.composite.issue_comment",
        "gh.composite.issue_create",
        "k8s.dlvm.create",
        "k8s.pais.configure",
        "k8s.pais.model_endpoint.set",
        "keycloak.role_mapping.client.remove",
        "keycloak.user.credential.delete",
        "keycloak.user.disable",
        "keycloak.user.required_actions.update",
        "keycloak.user.update",
        "pfsense.openvpn.csc.sync",
        "pfsense.openvpn.rule.sync",
        "pfsense.openvpn.user.create",
        "pfsense.openvpn.user.delete",
        "policy.apply",
    }
)

#: A valid input of ``targets.register``: its three required params.
_REGISTER_PARAMS = {"name": "t-new", "product": "vcenter", "host": "t-new.test"}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    reset_dispatcher_caches()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()
    reset_dispatcher_caches()


@pytest.fixture(autouse=True)
async def _agents_have_a_grant(_settings_env: None) -> None:
    """The agents of these tests have a grant: an agent with no grant is refused."""
    await give_read_everything(_TENANT, "agent:preview")


def _tool_text() -> str:
    # The import registers the tool.
    importlib.import_module("meho_backplane.mcp.tools.operations")
    definition = mcp_registry._TOOLS["preview_operation"][0]
    text = tool_for_settings(definition, build_operator()).to_wire()["description"]
    assert isinstance(text, str)
    return text


def _text_says_it_previews(row: EndpointDescriptor) -> bool:
    """Whether the text promises a preview for *row*."""
    if row.safety_level == "destructive":
        return True
    if descriptor_op_class(row) in _SENSITIVE_CLASSES:
        return has_preview_builder(row.op_id)
    if row.requires_approval:
        return True
    return row.safety_level != "safe"


def _valid_params(row: EndpointDescriptor) -> dict[str, Any] | None:
    """A valid input of *row*: the effect sentence params, or its first schema example."""
    if row.op_id in _EFFECT_CASES:
        return dict(_EFFECT_CASES[row.op_id][0])
    if row.op_id in _EXAMPLE_IS_NOT_A_VALID_INPUT:
        return None
    examples = (row.parameter_schema or {}).get("examples")
    if isinstance(examples, list) and examples and isinstance(examples[0], dict):
        return dict(examples[0])
    return None


def _agent() -> Operator:
    return _make_operator(
        sub="agent:preview", principal_kind=PrincipalKind.AGENT, client_id="agent:preview"
    ).model_copy(update={"tenant_id": _TENANT})


async def _preview(row: EndpointDescriptor, params: dict[str, Any]) -> dict[str, Any]:
    """The agent preview of *row* with *params*, in the agent's view of the targets.

    An operation that names its target in a param (#8039) gets a stored
    target of the tenant in that param and no target of its own, as an
    agent sends it: such an operation finds its target only in the
    tenant's stored rows.
    """
    target: Any = _FakeTarget(product=row.product, version=row.version, name="t1", host="t1.test")
    declared = declared_target_param(row.op_id)
    if declared is not None:
        name = f"t-{uuid.uuid4().hex[:8]}"
        stored = await _insert_target(
            tenant_id=_TENANT, name=name, product="vcenter", host=f"{name}.test"
        )
        params = {**params, declared.param: str(stored.id) if declared.ids_only else name}
        target = None
    operator = _agent()
    with respx.mock(assert_all_called=False) as router, caller_view(operator):
        answer = await preview_dispatch(
            operator=operator,
            connector_id=connector_id_of(row),
            op_id=row.op_id,
            target=target,
            params=params,
        )
    assert router.calls.call_count == 0, row.op_id
    return answer


async def _rows_in_force() -> list[EndpointDescriptor]:
    """Every built-in typed or multi-step operation, as the tenant sees it."""
    stored = [
        d
        for d in await register_all_descriptors()
        if d.tenant_id is None and d.source_kind != "ingested" and is_built_in(d.handler_ref or "")
    ]
    get_settings.cache_clear()
    reset_dispatcher_caches()
    rows = []
    for stored_row in sorted(stored, key=lambda r: (connector_id_of(r), r.op_id)):
        row = await lookup_descriptor(
            tenant_id=_TENANT,
            product=stored_row.product,
            version=stored_row.version,
            impl_id=stored_row.impl_id,
            op_id=stored_row.op_id,
        )
        assert row is not None, stored_row.op_id
        rows.append(row)
    return rows


def _full_tool_text() -> str:
    importlib.import_module("meho_backplane.mcp.tools.operations")
    text = mcp_registry._TOOLS["preview_operation"][0].description
    assert isinstance(text, str)
    return text


async def _rows_and_texts(_monkeypatch: pytest.MonkeyPatch) -> list[EndpointDescriptor]:
    """Check the full and short texts and return every built-in operation."""
    texts = {False: _full_tool_text(), True: _tool_text()}
    for short, text in texts.items():
        for sentence in _TEXT_SAYS[short]:
            assert sentence in text, (short, sentence)
    return await _rows_in_force()


def test_the_text_names_every_credential_class_without_a_preview() -> None:
    assert set(_CLASS_WORDS) == set(_SENSITIVE_CLASSES)
    for word in _CLASS_WORDS.values():
        assert word in _CREDENTIAL_KIND.replace(",", "").split(), word


@pytest.mark.asyncio
async def test_an_operation_the_text_promises_a_preview_for_previews_its_valid_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = await _rows_and_texts(monkeypatch)
    # A topology write is checked against the stored graph before it waits.
    await seed_topology_cases(_TENANT)
    checked = []
    for row in rows:
        params = _valid_params(row)
        if params is None or not _text_says_it_previews(row):
            continue
        answer = await _preview(row, params)
        assert answer["status"] == "ok", (row.op_id, answer.get("error"))
        assert answer.get("preview_hash"), row.op_id
        checked.append(row.op_id)
    assert set(_EFFECT_CASES) <= set(checked)
    # Two that name their target in a param: each previews a stored target.
    assert {TARGETS_MARK_HIGH_RISK_OP_ID, TARGETS_UNMARK_HIGH_RISK_OP_ID} <= set(checked)
    assert len(checked) >= 100


#: The errors an answer may carry in place of a preview when the test has no
#: valid input, and why each is no proof against the text.
_ERRORS_WITHOUT_A_VALID_INPUT = {
    # The params check runs after the preview decision: an operation with no
    # preview answers ``unavailable`` whatever its params.
    "invalid_params": "the params check runs after the preview decision",
    # The check that runs ahead of the wait for approval answers first; the
    # test reads the preview decision itself for these.
    "refused_before_approval": "the check ahead of the wait answers first",
}


@pytest.mark.asyncio
async def test_an_operation_with_no_valid_input_here_previews_or_names_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview, or an error of ``_ERRORS_WITHOUT_A_VALID_INPUT``; nothing else."""
    rows = await _rows_and_texts(monkeypatch)
    errors: dict[str, int] = {}
    for row in rows:
        if _valid_params(row) is not None or not _text_says_it_previews(row):
            continue
        examples = (row.parameter_schema or {}).get("examples")
        params = dict(examples[0]) if row.op_id in _EXAMPLE_IS_NOT_A_VALID_INPUT else {}
        answer = await _preview(row, params)
        if answer["status"] == "ok":
            assert row.op_id not in _EXAMPLE_IS_NOT_A_VALID_INPUT, row.op_id
            assert answer.get("preview_hash"), row.op_id
            continue
        assert answer["status"] == "error", (row.op_id, answer["status"])
        code = answer["extras"]["error_code"]
        assert code in _ERRORS_WITHOUT_A_VALID_INPUT, (row.op_id, code)
        if code == "refused_before_approval":
            assert _is_previewable(row), row.op_id
        errors[code] = errors.get(code, 0) + 1
    assert errors.get("invalid_params", 0) > 0


@pytest.mark.asyncio
async def test_an_operation_the_text_promises_no_preview_for_answers_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = await _rows_and_texts(monkeypatch)
    checked: set[str] = set()
    for row in rows:
        if _text_says_it_previews(row):
            continue
        answer = await _preview(row, _valid_params(row) or {})
        assert answer["status"] == "unavailable", row.op_id
        assert "preview_hash" not in answer, row.op_id
        checked.add(row.op_id)
    assert checked


@pytest.mark.asyncio
async def test_targets_register_previews_at_built_in_and_raised_risk_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "false")
    rows = {row.op_id: row for row in await _rows_in_force()}
    built_in = rows[TARGETS_REGISTER_OP_ID]
    assert built_in.safety_level != "destructive"
    built_in_answer = await _preview(built_in, dict(_REGISTER_PARAMS))
    assert built_in_answer["status"] == "ok", built_in_answer.get("error")
    assert built_in_answer.get("preview_hash")

    admin = Operator(
        sub="admin:preview",
        name=None,
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
    )
    await ReviewService(admin).edit_op(
        connector_id_of(built_in),
        TARGETS_REGISTER_OP_ID,
        tenant_id=_TENANT,
        safety_level="destructive",
        reason="raise the risk level",
    )
    reset_dispatcher_caches()
    raised = await lookup_descriptor(
        tenant_id=_TENANT,
        product=built_in.product,
        version=built_in.version,
        impl_id=built_in.impl_id,
        op_id=TARGETS_REGISTER_OP_ID,
    )
    assert raised is not None
    assert raised.safety_level == "destructive"
    answer = await _preview(raised, dict(_REGISTER_PARAMS))
    assert answer["status"] == "ok", answer.get("error")
    assert answer.get("preview_hash")
