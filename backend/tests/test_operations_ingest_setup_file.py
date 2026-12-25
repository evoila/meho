# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Import a setup file next to the API file: ``setup_file`` of the connector import.

One tenant sets up an imported connector and exports it. A second tenant, which
stands for the other install, imports the same API file with that setup file.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scripts.compare_setup_files import compare
from sqlalchemy import func, select

from meho_backplane.api.v1.connectors_ingest import router as connectors_router
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AuditEventClass,
    AuditLog,
    EndpointDescriptor,
    OperationGroup,
    OperationPolicyOverride,
    OperationSetupProposal,
    SpecProvenance,
)
from meho_backplane.mcp.tools.connector_ingest import _build_ingest_request
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.declared_attributes import DeclaredAttributes
from meho_backplane.operations.ingest.payload import ConnectorReviewOp, ConnectorReviewPayload
from meho_backplane.operations.ingest.pipeline import (
    IngestionPipelineResult,
    IngestionPipelineService,
)
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.operations.ingest.setup_file_format import (
    SetupFileOutcome,
    SetupFileRefusedError,
    parse_setup_file,
)
from meho_backplane.operations.ingest.setup_file_import import OP_IMPORT_SETUP_FILE
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)

_PRODUCT = "setupfixture"
_VERSION = "1.0"
_IMPL_ID = "setupfixture-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"
_SOURCE = uuid.UUID("00000000-0000-0000-0000-000000007900")
_HERE = uuid.UUID("00000000-0000-0000-0000-000000007901")
_LIST = "GET:/items"
_ADD = "POST:/items"
_DROP = "DELETE:/items/{id}"
_KEY = make_rsa_keypair("kid-setup-import")
_MADE_UP_SECRET = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"

_API_FILE = """
openapi: 3.0.3
info: {title: Items, version: "1.0"}
paths:
  /items:
    get:
      operationId: listItems
      summary: List items
      responses: {"200": {description: The items.}}
    post:
      operationId: addItem
      summary: Add an item
      responses: {"201": {description: The new item.}}
  /items/{id}:
    delete:
      operationId: dropItem
      summary: Delete an item
      parameters:
        - {name: id, in: path, required: true, schema: {type: string}}
      responses: {"204": {description: Deleted.}}
"""

_NO_FACTS = {
    "changes_rights": False,
    "caller_address": False,
    "cannot_be_undone": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
    "deletes": False,
}


class _GroupingLlm:
    def __init__(self) -> None:
        self._answers = [
            json.dumps(
                [{"group_key": "items", "name": "Items", "when_to_use": "Use for the items."}]
            ),
            json.dumps({_LIST: "items", _ADD: "items", _DROP: "items"}),
        ]

    async def generate_json(self, **_: Any) -> str:
        return self._answers.pop(0)


def _no_llm() -> Any:
    raise AssertionError("an import with a setup file must not use a language model")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_jwks_cache()
    clear_registry()
    yield
    clear_registry()
    clear_jwks_cache()
    get_settings.cache_clear()


def _person(tenant_id: uuid.UUID, role: TenantRole = TenantRole.TENANT_ADMIN) -> Operator:
    return Operator(
        sub=f"person-{tenant_id.hex[-4:]}",
        name="Importing Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=role,
    )


async def _import(
    tenant_id: uuid.UUID,
    *,
    setup_file: str | None = None,
    api_file: str = _API_FILE,
    llm: Callable[[], Any] = _no_llm,
    dry_run: bool = False,
) -> IngestionPipelineResult:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    embedding.dimension = 384
    return await IngestionPipelineService(
        _person(tenant_id),
        sessionmaker=get_sessionmaker(),
        embedding_service=embedding,
        llm_client_factory=llm,
    ).ingest(
        product=_PRODUCT,
        version=_VERSION,
        impl_id=_IMPL_ID,
        specs=[SpecSource(uri="items.yaml", content=api_file)],
        tenant_id=tenant_id,
        setup_file=setup_file,
        dry_run=dry_run,
    )


async def _exported() -> dict[str, Any]:
    """Set up the connector in the source tenant and return its setup file."""
    await _import(_SOURCE, llm=_GroupingLlm)
    review = ReviewService(_person(_SOURCE))
    await review.confirm_group_attributes(_CONNECTOR_ID, "items", tenant_id=_SOURCE, answers=None)
    async with get_sessionmaker()() as session:
        rows = {
            row.op_id: row for row in (await session.execute(select(EndpointDescriptor))).scalars()
        }
        rows[_LIST].is_enabled = True
        rows[_LIST].custom_description = "Lists every item."
        rows[_LIST].llm_instructions = {"when_to_call": "To find an item."}
        session.add(_override(_SOURCE, _ADD, safety_level="dangerous"))
        session.add(_override(_SOURCE, _DROP, requires_approval=False, reason="not in the file"))
        await session.commit()
    text = await review.get_setup_file(_CONNECTOR_ID, _SOURCE, with_agent_instructions=True)
    exported: dict[str, Any] = json.loads(text)
    return exported


def _override(tenant_id: uuid.UUID, op_id: str, **values: Any) -> OperationPolicyOverride:
    return OperationPolicyOverride(
        tenant_id=tenant_id,
        product=_PRODUCT,
        version=_VERSION,
        impl_id=_IMPL_ID,
        op_id=op_id,
        set_by_sub="person-7900",
        **values,
    )


def _handmade() -> dict[str, Any]:
    """A small valid setup file for :data:`_API_FILE`, without an export."""
    return {
        "format": "meho-connector-setup",
        "format_version": 1,
        "connector": {
            "connector_id": _CONNECTOR_ID,
            "product": _PRODUCT,
            "version": _VERSION,
            "auth_scheme": "basic",
        },
        "api_files": [{"sha256": hashlib.sha256(_API_FILE.encode()).hexdigest()}],
        "groups": [
            {
                "key": "items",
                "name": "Items",
                "when_to_use": "Use for the items.",
                "category": "inventory",
                "labels": {"team": "storage"},
                "confirmed": {"at": "2026-11-29T10:00:00+00:00", "by": "person"},
            }
        ],
        "operations": [
            {
                "method": "GET",
                "path": "/items",
                "parameter_schema_sha256": "0" * 64,
                "group": "items",
                "is_enabled": True,
                "custom_description": None,
                "category": None,
                "labels": {},
                "risk_level": None,
                "always_needs_approval": False,
                "deletes_at_import": False,
                "attributes": {"effect": "read", "credential": None, **_NO_FACTS},
            }
        ],
        "notes": [],
        "left_out": ["llm_instructions: needs the Admin role"],
    }


async def _rows(tenant_id: uuid.UUID) -> dict[str, EndpointDescriptor]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(EndpointDescriptor).where(EndpointDescriptor.tenant_id == tenant_id)
        )
        return {row.op_id: row for row in found.scalars()}


async def _groups(tenant_id: uuid.UUID) -> list[OperationGroup]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(OperationGroup).where(OperationGroup.tenant_id == tenant_id)
        )
        return list(found.scalars())


async def _count(model: Any, *where: Any) -> int:
    async with get_sessionmaker()() as session:
        return int(await session.scalar(select(func.count()).select_from(model).where(*where)) or 0)


async def _nothing_stored() -> None:
    """The refused import left nothing behind in the importing tenant."""
    for model in (EndpointDescriptor, OperationGroup, OperationPolicyOverride, SpecProvenance):
        assert await _count(model, model.tenant_id == _HERE) == 0
    assert await _count(OperationSetupProposal) == 0
    assert await _count(AuditLog, AuditLog.path == OP_IMPORT_SETUP_FILE) == 0


def _outcome(result: IngestionPipelineResult) -> SetupFileOutcome:
    assert result.ingestion.setup_file is not None
    return result.ingestion.setup_file


async def _review(
    tenant_id: uuid.UUID, role: TenantRole = TenantRole.TENANT_ADMIN
) -> ConnectorReviewPayload:
    return await ReviewService(_person(tenant_id, role)).get_review_payload(
        _CONNECTOR_ID, tenant_id
    )


def _by_op_id(payload: ConnectorReviewPayload) -> dict[str, ConnectorReviewOp]:
    grouped = [op for group in payload.groups for op in group.ops]
    return {op.op_id: op for op in [*grouped, *payload.ungrouped_ops]}


# ---------------------------------------------------------------------------
# A matching file
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_answers_arrive_as_proposals_and_every_operation_is_off() -> None:
    exported = await _exported()
    text = json.dumps(exported)

    result = await _import(_HERE, setup_file=text)

    assert result.grouping is None
    outcome = _outcome(result)
    assert outcome.sha256 == hashlib.sha256(text.encode()).hexdigest()
    assert (outcome.groups_created, outcome.proposals_stored) == (1, 3)
    assert outcome.without_proposal == []

    rows = await _rows(_HERE)
    assert set(rows) == {_LIST, _ADD, _DROP}
    for row in rows.values():
        assert row.is_enabled is False
        assert row.effect is None
        assert row.deletes is None
        assert row.custom_description is None
        assert row.llm_instructions is None
    [group] = await _groups(_HERE)
    assert (group.group_key, group.name, group.when_to_use) == (
        "items",
        "Items",
        "Use for the items.",
    )
    assert group.review_status == "staged"
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None
    assert {row.group_id for row in rows.values()} == {group.id}


@pytest.mark.asyncio
async def test_a_person_sets_up_the_second_install_until_both_exports_are_the_same() -> None:
    """The way of ``docs-site/guides/move-a-connector.md``, from one tenant to the other."""
    source = json.dumps(await _exported())
    await _import(_HERE, setup_file=source)
    review = ReviewService(_person(_HERE))

    async def _differences() -> list[str]:
        here = await review.get_setup_file(_CONNECTOR_ID, _HERE, with_agent_instructions=True)
        return compare(parse_setup_file(source), parse_setup_file(here.decode()))

    before = await _differences()
    assert 'group items, confirmed by: first "person", second null' in before
    assert "operation GET /items, is_enabled: first true, second false" in before
    assert 'operation GET /items, effect: first "read", second null' in before

    shown = _by_op_id(await _review(_HERE))
    proposals = {op_id: op.proposal for op_id, op in shown.items() if op.proposal is not None}
    assert set(proposals) == {_LIST, _ADD, _DROP}
    await review.confirm_group_attributes(
        _CONNECTOR_ID,
        "items",
        tenant_id=_HERE,
        answers={
            op_id: DeclaredAttributes.model_validate(proposal.attributes)
            for op_id, proposal in proposals.items()
        },
    )
    assert not any(row.is_enabled for row in (await _rows(_HERE)).values())
    await review.edit_op(
        _CONNECTOR_ID,
        _LIST,
        tenant_id=_HERE,
        custom_description=proposals[_LIST].custom_description,
        is_enabled=proposals[_LIST].enabled_at_source,
    )

    # A person cannot store the text for agents yet, and approval that was
    # turned off at the source is never taken over.
    assert await _differences() == [
        "operation DELETE /items/{id}, approval_turned_off_at_source: "
        "first true, second not in the file",
        "operation GET /items, llm_instructions: "
        'first {"when_to_call": "To find an item."}, second null',
    ]


@pytest.mark.asyncio
async def test_the_review_shows_the_proposal_next_to_the_unchanged_operation() -> None:
    exported = await _exported()
    await _import(_HERE, setup_file=json.dumps(exported))

    shown = _by_op_id(await _review(_HERE))

    proposal = shown[_LIST].proposal
    assert proposal is not None
    assert proposal.source.startswith("file:")
    assert proposal.enabled_at_source is True
    assert proposal.attributes["effect"] == "read"
    assert proposal.custom_description == "Lists every item."
    assert proposal.llm_instructions == {"when_to_call": "To find an item."}
    assert proposal.confirmed_at_source == exported["groups"][0]["confirmed"]["at"]
    assert shown[_LIST].custom_description is None
    drop = shown[_DROP].proposal
    assert drop is not None
    assert drop.attributes["deletes"] is True
    assert drop.enabled_at_source is False


@pytest.mark.asyncio
async def test_an_operator_does_not_see_the_proposed_agent_instructions() -> None:
    await _import(_HERE, setup_file=json.dumps(await _exported()))

    shown = _by_op_id(await _review(_HERE, TenantRole.OPERATOR))

    proposal = shown[_LIST].proposal
    assert proposal is not None
    assert proposal.custom_description == "Lists every item."
    assert proposal.llm_instructions is None


@pytest.mark.asyncio
async def test_the_source_tenant_and_its_review_do_not_change() -> None:
    exported = await _exported()
    await _import(_HERE, setup_file=json.dumps(exported))

    shown = _by_op_id(await _review(_SOURCE))

    assert all(op.proposal is None for op in shown.values())
    assert (await _rows(_SOURCE))[_LIST].is_enabled is True
    [group] = await _groups(_SOURCE)
    assert group.attributes_confirmed_by == "person-7900"


@pytest.mark.asyncio
async def test_a_stricter_level_holds_at_once_and_approval_off_is_never_applied() -> None:
    result = await _import(_HERE, setup_file=json.dumps(await _exported()))

    outcome = _outcome(result)
    assert [(op.op_id, op.safety_level) for op in outcome.raised_ops] == [(_ADD, "dangerous")]
    assert outcome.approval_off_not_applied == ["DELETE /items/{id}"]
    async with get_sessionmaker()() as session:
        overrides = (
            (
                await session.execute(
                    select(OperationPolicyOverride).where(
                        OperationPolicyOverride.tenant_id == _HERE
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [(o.op_id, o.safety_level, o.requires_approval) for o in overrides] == [
        (_ADD, "dangerous", None)
    ]
    assert _by_op_id(await _review(_HERE))[_DROP].requires_approval is True


@pytest.mark.asyncio
async def test_a_stricter_override_that_is_already_here_stays() -> None:
    exported = await _exported()
    async with get_sessionmaker()() as session:
        session.add(_override(_HERE, _ADD, safety_level="destructive"))
        await session.commit()

    result = await _import(_HERE, setup_file=json.dumps(exported))

    assert _outcome(result).raised_ops == []
    assert _by_op_id(await _review(_HERE))[_ADD].safety_level == "destructive"


@pytest.mark.asyncio
async def test_one_audit_row_names_the_checksum_of_the_setup_file() -> None:
    text = json.dumps(await _exported())
    await _import(_HERE, setup_file=text)

    async with get_sessionmaker()() as session:
        audit = (
            await session.execute(select(AuditLog).where(AuditLog.path == OP_IMPORT_SETUP_FILE))
        ).scalar_one()
    assert audit.event_class == AuditEventClass.CONFIG_CHANGE
    assert audit.operator_sub == "person-7901"
    assert audit.payload["setup_file_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert audit.payload["target_tenant_id"] == str(_HERE)
    assert audit.payload["raised_ops"] == [{"op_id": _ADD, "safety_level": "dangerous"}]
    assert "Lists every item." not in json.dumps(audit.payload)


@pytest.mark.asyncio
async def test_a_dry_run_gives_the_same_answer_and_stores_nothing() -> None:
    text = json.dumps(await _exported())

    planned = _outcome(await _import(_HERE, setup_file=text, dry_run=True))

    await _nothing_stored()
    assert planned == _outcome(await _import(_HERE, setup_file=text))


# ---------------------------------------------------------------------------
# Operations that do not match
# ---------------------------------------------------------------------------


def _other_parameters(op: dict[str, Any]) -> None:
    op["parameter_schema_sha256"] = "0" * 64


def _other_delete_decision(op: dict[str, Any]) -> None:
    op["deletes_at_import"] = True


def _other_credential_class(op: dict[str, Any]) -> None:
    op["attributes"]["credential"] = "read"


def _other_path(op: dict[str, Any]) -> None:
    op["path"] = "/other"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "named"),
    [
        (_other_parameters, ["GET /items"]),
        (_other_delete_decision, ["GET /items"]),
        (_other_credential_class, ["GET /items"]),
        (_other_path, ["GET /items", "GET /other"]),
    ],
)
async def test_an_operation_that_differs_gets_no_proposal_and_is_named(
    change: Callable[[dict[str, Any]], None], named: list[str]
) -> None:
    exported = await _exported()
    [read] = [op for op in exported["operations"] if op["method"] == "GET"]
    change(read)

    outcome = _outcome(await _import(_HERE, setup_file=json.dumps(exported)))

    assert [skipped.operation for skipped in outcome.without_proposal] == named
    assert all(skipped.reason for skipped in outcome.without_proposal)
    assert outcome.proposals_stored == 2
    row = (await _rows(_HERE))[_LIST]
    assert row.group_id is None
    assert row.is_enabled is False
    assert _by_op_id(await _review(_HERE))[_LIST].proposal is None


@pytest.mark.asyncio
async def test_a_later_import_that_changes_an_operation_deletes_its_proposal() -> None:
    await _import(_HERE, setup_file=json.dumps(await _exported()))
    changed = _API_FILE.replace("{name: id, in: path", "{name: id, description: The id, in: path")
    assert changed != _API_FILE

    await _import(_HERE, api_file=changed, llm=lambda: _NoGroupsNeeded())

    shown = _by_op_id(await _review(_HERE))
    assert shown[_DROP].proposal is None
    assert shown[_LIST].proposal is not None


class _NoGroupsNeeded:
    async def generate_json(self, **_: Any) -> str:
        return "{}"


# ---------------------------------------------------------------------------
# A refused import stores nothing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_setup_file_of_another_api_file_is_refused_and_stores_nothing() -> None:
    text = json.dumps(await _exported())

    with pytest.raises(SetupFileRefusedError, match="made from another API file") as refused:
        await _import(_HERE, setup_file=text, api_file=_API_FILE + "\n# one more line\n")

    assert refused.value.code == "setup_file_other_api_file"
    await _nothing_stored()


@pytest.mark.asyncio
async def test_a_setup_file_that_names_one_more_api_file_is_refused() -> None:
    file = _handmade()
    file["api_files"].append({"sha256": "b" * 64})

    with pytest.raises(SetupFileRefusedError, match="made from another API file"):
        await _import(_HERE, setup_file=json.dumps(file))

    await _nothing_stored()


@pytest.mark.asyncio
async def test_a_connector_that_exists_here_is_refused_and_does_not_change() -> None:
    text = json.dumps(await _exported())
    before = await _rows(_SOURCE)

    with pytest.raises(SetupFileRefusedError, match="already has operations") as refused:
        await _import(_SOURCE, setup_file=text)

    assert refused.value.code == "setup_file_connector_exists"
    after = await _rows(_SOURCE)
    assert after[_LIST].is_enabled is True
    assert {k: r.updated_at for k, r in after.items()} == {
        k: r.updated_at for k, r in before.items()
    }
    [group] = await _groups(_SOURCE)
    assert group.attributes_confirmed_by == "person-7900"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["product", "version"])
async def test_a_setup_file_of_another_product_or_version_is_refused(field: str) -> None:
    file = _handmade()
    file["connector"][field] = "other"

    with pytest.raises(SetupFileRefusedError) as refused:
        await _import(_HERE, setup_file=json.dumps(file))

    assert refused.value.code == "setup_file_other_connector"
    await _nothing_stored()


# ---------------------------------------------------------------------------
# Reading the file
# ---------------------------------------------------------------------------


def _set(path: tuple[Any, ...], value: Any) -> Callable[[dict[str, Any]], None]:
    def change(file: dict[str, Any]) -> None:
        part: Any = file
        for key in path[:-1]:
            part = part[key]
        part[path[-1]] = value

    return change


def _twice(part: str) -> Callable[[dict[str, Any]], None]:
    def change(file: dict[str, Any]) -> None:
        file[part].append(copy.deepcopy(file[part][0]))

    return change


def test_the_handmade_file_is_read() -> None:
    parsed = parse_setup_file(json.dumps(_handmade()))
    assert parsed.content.operations[0].llm_instructions is None


@pytest.mark.parametrize(
    "change",
    [
        _set(("format",), "something-else"),
        _set(("api_files",), []),
        _set(("api_files", 0, "sha256"), "A" * 64),
        _set(("operations",), []),
        _set(("operations",), None),
        _set(("operations", 0, "is_enabled"), "true"),
        _set(("operations", 0, "method"), ""),
        _set(("operations", 0, "group"), "not_listed"),
        _set(("operations", 0, "risk_level"), "low"),
        _set(("operations", 0, "attributes", "deletes"), 0),
        _set(("operations", 0, "llm_instructions"), "text"),
        _set(("operations", 0, "llm_instructions"), {"limit": float("nan")}),
        _set(("operations", 0, "custom_description"), "a\x00b"),
        _set(("operations", 0, "custom_description"), "\ud800"),
        _set(("groups", 0, "key"), "a/b"),
        _set(("groups", 0, "name"), ""),
        _set(("groups", 0, "confirmed", "at"), "yesterday"),
        _set(("unknown",), 1),
        _twice("groups"),
        _twice("operations"),
    ],
)
def test_a_file_that_breaks_the_format_is_refused(change: Callable[[dict[str, Any]], None]) -> None:
    file = _handmade()
    change(file)
    with pytest.raises(SetupFileRefusedError) as refused:
        parse_setup_file(json.dumps(file))
    assert refused.value.code == "setup_file_invalid"


@pytest.mark.parametrize("text", ["", "null", "[]", "{", "setup", "[" * 200_000])
def test_text_that_is_no_setup_file_is_refused(text: str) -> None:
    with pytest.raises(SetupFileRefusedError) as refused:
        parse_setup_file(text)
    assert refused.value.code == "setup_file_invalid"


@pytest.mark.parametrize("version", [2, 0, None, "1", True, 1.0])
def test_another_format_version_is_refused(version: object) -> None:
    with pytest.raises(SetupFileRefusedError) as refused:
        parse_setup_file(json.dumps({**_handmade(), "format_version": version}))
    assert refused.value.code == "setup_file_version_unsupported"


@pytest.mark.parametrize(
    "change",
    [
        _set(("operations", 0, "custom_description"), f"Use {_MADE_UP_SECRET} here."),
        _set(("operations", 0, "llm_instructions"), {"password": _MADE_UP_SECRET}),
        _set(("operations", 0, "attributes", _MADE_UP_SECRET), True),
        _set((_MADE_UP_SECRET,), 1),
        _set(("groups", 0, "labels"), {_MADE_UP_SECRET: 1}),
    ],
)
def test_a_secret_in_the_file_is_refused_and_not_repeated(
    change: Callable[[dict[str, Any]], None],
) -> None:
    file = _handmade()
    change(file)
    with pytest.raises(SetupFileRefusedError) as refused:
        parse_setup_file(json.dumps(file))
    assert _MADE_UP_SECRET not in json.dumps(refused.value.detail())


# ---------------------------------------------------------------------------
# REST and MCP
# ---------------------------------------------------------------------------


def _post(setup_file: object, *, role: str = "tenant_admin", background: bool = True) -> Any:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(connectors_router)
    token = mint_token(_KEY, sub="person-rest", tenant_id=str(_HERE), tenant_role=role)
    with respx.mock as router:
        mock_discovery_and_jwks(router, public_jwks(_KEY))
        return TestClient(app).post(
            "/api/v1/connectors/ingest",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "product": _PRODUCT,
                "version": _VERSION,
                "impl_id": _IMPL_ID,
                "tenant_id": str(_HERE),
                "specs": [{"uri": "items.yaml", "content": _API_FILE}],
                "setup_file": setup_file,
                "async": background,
            },
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [True, False])
async def test_rest_refuses_a_bad_file_at_once_also_for_a_background_import(
    background: bool,
) -> None:
    response = _post(json.dumps({**_handmade(), "format_version": 2}), background=background)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["detail"] == "setup_file_version_unsupported"
    await _nothing_stored()


@pytest.mark.asyncio
async def test_rest_answers_422_for_another_api_file() -> None:
    file = _handmade()
    file["api_files"] = [{"sha256": "c" * 64}]
    response = _post(json.dumps(file), background=False)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["detail"] == "setup_file_other_api_file"
    assert "made from another API file" in detail["message"]
    await _nothing_stored()


@pytest.mark.parametrize("setup_file", ["", 1, {"format": "meho-connector-setup"}])
def test_rest_refuses_a_setup_file_that_is_no_text(setup_file: object) -> None:
    assert _post(setup_file).status_code == 422


def test_rest_refuses_an_operator() -> None:
    assert _post(json.dumps(_handmade()), role="operator").status_code == 403


def test_the_mcp_tool_takes_no_setup_file() -> None:
    from meho_backplane.mcp.registry import get_tool

    tool = get_tool("meho_connector_ingest")
    assert tool is not None
    schema = tool[0].inputSchema
    assert schema["additionalProperties"] is False
    assert "setup_file" not in schema["properties"]
    request = _build_ingest_request(
        {
            "product": _PRODUCT,
            "version": _VERSION,
            "impl_id": _IMPL_ID,
            "specs": [{"uri": "items.yaml", "content": _API_FILE}],
            "setup_file": "{}",
        }
    )
    assert request.setup_file is None
