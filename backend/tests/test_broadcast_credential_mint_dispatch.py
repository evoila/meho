# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""G6 ``credential_mint`` classifier integration test (G3.5-T9 / #621, #147).

Proves the load-bearing PII guarantee for ``harbor.robot.create``: the
stored audit row records the fact that a robot account was minted, never
the minted secret credential. MEHO writes the secret to the Vault place
in ``vault_target`` (an in-process Vault fake here), and the
:class:`~meho_backplane.connectors.schemas.OperationResult` returned to
the caller names that place, not the secret. A dispatch publishes no Broadcast
event (#3758), so the audit row is the record to check.

Four-eyes gating (#147)
-----------------------

``harbor.robot.create`` mints a credential in its response, so it is now
registered ``requires_approval=True`` (#147): the non-agent policy gate
(:func:`~meho_backplane.operations._validate._non_agent_verdict`) keys the
verdict solely on ``requires_approval``, so a human ``tenant_admin``
dispatching it **parks** at ``awaiting_approval`` instead of executing —
closing the credential-mint arm of the four-eyes bypass #128. The
no-secret contract therefore can no longer be proven by a single lone
dispatch (the op never executes). Every assertion here now
drives the op through the real **approve → resume** flow:

1. dispatch as a lone operator → assert ``awaiting_approval`` +
   ``extras["approval_request_id"]``;
2. approve as a **second** operator via
   ``POST /api/v1/approvals/{id}/decide`` (the self-approval guard
   rejects the requester — real four-eyes);
3. the ``/decide`` route re-hydrates the stored target and re-dispatches
   with ``_approved=True`` (the approval is not asked for again);
4. assert ``dispatch_status == "ok"`` **and** the secret-free audit row
   of the executed (post-approval) op.

Mirrors the approve→resume harness in
:mod:`tests.test_secret_move_approval` (HTTP ``/decide`` with a minted
operator JWT) and :mod:`tests.test_approval_queue` (real DB ``Target``
re-hydration).

Mechanism (unchanged from #621)
-------------------------------

* :func:`~meho_backplane.broadcast.events.classify_op` returns
  ``"credential_mint"`` for ``harbor.robot.create``, and the dispatch
  audit row records that class.
* The Harbor HTTP client is intercepted by respx so the real handler runs
  against a mock endpoint; the test does not need a live Harbor instance.
* The connector's Vault-backed credentials loader is replaced with a stub,
  and the Vault write of the new secret goes to the in-process fake.

Why assert by exclusion on the *whole* row payload: a regression that
placed the secret under a new key would pass a key-by-key assertion.

Runs unconditionally: no Valkey socket is needed, so — like
:mod:`tests.test_broadcast_credential_write_dispatch` — there is no
``BROADCAST_REDIS_URL`` skip guard. The prior guard (#621) skipped the
whole suite locally, so the contract was only ever exercised in CI; the
approve→resume rework closes that gap by executing the op
deterministically in the sandbox (AC2 of #147).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.harbor import HarborConnector
from meho_backplane.connectors.harbor.ops import register_harbor_robot_operations
from meho_backplane.connectors.harbor.session import HarborTargetLike
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.main import app
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import get_or_create_connector_instance
from meho_backplane.operations.meta_tools import call_operation, preview_operation
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import ISSUER as _ISSUER
from ._oidc_jwt_helpers import make_rsa_keypair, mint_token, mock_discovery_and_jwks, public_jwks
from ._vault_fakes import install_fake_client

# ---------------------------------------------------------------------------
# Sentinel secret material
# ---------------------------------------------------------------------------

#: Distinctive robot-credential token — unusual enough that any appearance
#: in a stored audit row is an unambiguous secret-material leak.
_SENTINEL_SECRET = "sntlrobotcred0zzz"

#: Every substring that MUST NOT appear anywhere in a ``credential_mint``
#: audit row. The secret is the only forbidden sentinel here — the row
#: is *permitted* to carry ``op_id``, ``target_name``, and
#: ``result_status`` (the allowed aggregate per decision #3).
_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = (_SENTINEL_SECRET,)

#: Tenant every principal in this module belongs to.
_TENANT_ID = UUID("00000000-0000-0000-0000-0000000000c9")

#: The Vault place the new robot secret is written to.
_VAULT_PATH = f"tenants/{_TENANT_ID}/ci/harbor"

#: Stable id for the persisted Harbor target the resume path re-hydrates.
_TARGET_ID = UUID("00000000-0000-0000-0000-00000000ba01")
_TARGET_NAME = "harbor-test-prod"
_TARGET_HOST = "harbor.test.invalid"

#: Harbor v2 robot endpoints the handler calls, against ``_base_url`` =
#: ``https://<host>`` (port 443 omitted). ``robot_create`` POSTs to
#: ``/api/v2.0/robots``; ``robot_delete`` reads ``/api/v2.0/robots/{id}`` to
#: check the robot's project, then DELETEs it.
_ROBOTS_URL = f"https://{_TARGET_HOST}/api/v2.0/robots"
_ROBOT_7_URL = f"https://{_TARGET_HOST}/api/v2.0/robots/7"


def _mock_robot_7_read(mock: respx.MockRouter) -> None:
    """Harbor answers the read before the delete: robot 7 is a robot of ``proj``."""
    mock.get(_ROBOT_7_URL).mock(
        return_value=respx.MockResponse(
            200,
            json={
                "id": 7,
                "name": "robot$proj+ci",
                "level": "project",
                "permissions": [{"kind": "project", "namespace": "proj", "access": []}],
            },
        )
    )


# ---------------------------------------------------------------------------
# Stub credentials loader
# ---------------------------------------------------------------------------


async def _stub_credentials_loader(
    _target: HarborTargetLike, _operator: Operator
) -> dict[str, str]:
    """Return hard-coded admin credentials — no Vault call.

    The 2-arg signature matches the
    :class:`~meho_backplane.connectors.harbor.session.HarborCredentialsLoader`
    G3.10-T1 (#945) introduced.
    """
    return {"username": "admin", "password": "test-password"}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("KEYCLOAK_JWKS_CACHE_TTL_SECONDS", "300")
    monkeypatch.setenv("KEYCLOAK_JWT_LEEWAY_SECONDS", "30")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    get_settings.cache_clear()
    clear_jwks_cache()
    yield
    get_settings.cache_clear()
    clear_jwks_cache()


@pytest.fixture(autouse=True)
def fake_vault(monkeypatch: pytest.MonkeyPatch, _required_settings_env: None) -> Any:
    """The Vault fake that takes the write of the new robot secret."""
    fake = install_fake_client(monkeypatch, secret={"username": "svc", "password": "svc-pass"})
    fake.sys.default_capabilities = ["create", "read", "update", "patch"]
    return fake


@pytest.fixture(autouse=True)
def _reset_module_state() -> Iterator[None]:
    """Reset dispatcher caches + patch the Harbor connector's credentials loader.

    The full connector registry is populated once per worker by conftest's
    session-scoped ``_force_import_connector_modules`` and snapshot/restored
    per-test by ``_isolate_global_registries`` — so this fixture does NOT
    clear + re-register a single connector. Clearing the registry down to
    Harbor would break the ``TestClient(app)`` lifespan: the app's
    connector-spec catalog validation fails when the other connector
    classes are absent from the registry.

    Patch the *cached* connector instance's credentials loader so no Vault
    address is reached, both for the direct requester dispatch and for the
    server-side re-dispatch the ``/decide`` route runs on the same cached
    instance. ``_isolate_global_registries`` restores the instance cache
    after the test, so the patch cannot bleed into another connector test.
    """
    reset_dispatcher_caches()
    instance = get_or_create_connector_instance(HarborConnector)
    instance._credentials_loader = _stub_credentials_loader  # type: ignore[attr-defined]
    yield
    reset_dispatcher_caches()


@pytest.fixture
async def _persisted_harbor_target() -> AsyncIterator[UUID]:
    """Persist a real Harbor ``Target`` the resume path re-hydrates by id.

    The ``/decide`` re-dispatch loads the target from the DB
    (:func:`~meho_backplane.targets.resolver.resolve_target_by_id`) — it
    does not carry the request-time object — so a durable row must exist
    or the resume fails closed. ``version`` resolves the connector;
    ``host`` / ``port`` / ``auth_model`` / ``name`` drive the HTTP client
    and audit ``target_name``.
    """
    async with get_sessionmaker()() as session:
        session.add(
            TargetORM(
                id=_TARGET_ID,
                tenant_id=_TENANT_ID,
                name=_TARGET_NAME,
                product="harbor",
                version="2.11.0",
                host=_TARGET_HOST,
                port=443,
                aliases=[],
                secret_ref=f"harbor/{_TARGET_NAME}",
                auth_model="shared_service_account",
            )
        )
        await session.commit()
    yield _TARGET_ID


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    """Deterministic embedding stub so ``register_typed_operation`` skips ONNX."""
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


class _HarborDispatchTarget:
    """Request-time target stub the *requester* dispatches against.

    The dispatcher reads ``product`` / ``fingerprint.version`` /
    ``preferred_impl_id`` (connector resolution), ``tenant_id`` / ``id``
    (pooled-HTTP-client cache key + audit row), and ``name`` (audit
    ``target_name``). ``tenant_id`` / ``id`` match the persisted row so
    the parked ``ApprovalRequest.target_id`` re-hydrates the real
    :class:`Target` on resume.
    """

    def __init__(self) -> None:
        self.product = "harbor"
        self.fingerprint = {"version": "2.11.0"}
        self.preferred_impl_id: str | None = None
        self.tenant_id: UUID = _TENANT_ID
        self.id: UUID = _TARGET_ID
        self.name = _TARGET_NAME
        self.host = _TARGET_HOST
        self.port: int | None = 443
        self.secret_ref = f"harbor/{_TARGET_NAME}"
        self.auth_model: str | None = "shared_service_account"


def _make_operator(sub: str = "op-credential-mint-requester") -> Operator:
    """A human (USER) operator — parks a ``requires_approval`` op, never denied."""
    return Operator(
        sub=sub,
        name="Credential Mint Test Operator",
        email=None,
        raw_jwt="header.payload.signature",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _assert_credential_mint_row_has_no_secret(row: AuditLog, op_id: str) -> None:
    """Assert *row* is the executed ``credential_mint`` audit row without the secret.

    The row's payload carries the class and the result status. The
    whole serialised payload and the raw copy (``raw_payload``) must
    contain none of the forbidden secret-shaped sentinels.
    """
    assert row.payload["op_id"] == op_id
    assert row.payload["op_class"] == "credential_mint"
    assert row.payload["result_status"] == "ok"

    assert row.raw_payload is not None, "the raw copy keeps the non-secret fields"
    serialised = json.dumps([row.payload, row.raw_payload], default=str)
    for forbidden in _FORBIDDEN_SUBSTRINGS:
        assert forbidden not in serialised, (
            f"credential_mint leak: {forbidden!r} reached the audit row "
            f"for {op_id} — payload: {serialised}"
        )


def _no_secret_in_any_row(rows: list[AuditLog]) -> None:
    """Assert the sentinel secret appears in none of *rows*."""
    for row in rows:
        assert _SENTINEL_SECRET not in json.dumps([row.payload, row.raw_payload], default=str)


def _mock_robot_create(mock: respx.MockRouter) -> None:
    """Route ``POST /api/v2.0/robots`` to a minted-secret response."""
    mock.post(_ROBOTS_URL).mock(
        return_value=respx.MockResponse(
            201,
            json={
                "id": 7,
                "name": "robot$proj+bot",
                "secret": _SENTINEL_SECRET,
                "expiration_time": -1,
            },
        )
    )


async def _park_robot_create(
    stub_embedding_service: AsyncMock,
    *,
    requester: Operator,
) -> UUID:
    """Register the ops, dispatch ``harbor.robot.create`` as *requester*, park.

    Returns the pending ``approval_request_id``. Asserts the dispatch
    parked (``awaiting_approval``) rather than executing — the #147 gate.
    """
    await register_harbor_robot_operations(embedding_service=stub_embedding_service)
    parked = await dispatch(
        operator=requester,
        connector_id="harbor-rest-2.x",
        op_id="harbor.robot.create",
        target=_HarborDispatchTarget(),
        params={
            "name": "bot",
            "project": "proj",
            "duration": -1,
            "vault_target": f"vault:{_VAULT_PATH}#secret",
        },
    )
    assert parked.status == "awaiting_approval", parked.error
    assert parked.extras["approval_request_id"]
    return UUID(parked.extras["approval_request_id"])


async def _park_robot_delete(
    stub_embedding_service: AsyncMock,
    *,
    requester: Operator,
) -> UUID:
    """Register the ops, drive the governed destructive flow for ``robot.delete``.

    ``harbor.robot.delete`` is ``safety_level=destructive`` +
    ``requires_approval=True`` (#3288), so a bare dispatch is refused
    ``preview_binding_required`` — the caller must present a ``preview_hash``
    from a prior ``preview_operation`` and the park needs a blast-radius block.
    This drives the meta-tool path (target resolved by name against the
    persisted row, so the parked ``ApprovalRequest`` re-hydrates on resume):
    ``preview_operation`` → bound hash → ``call_operation`` parks. Returns the
    pending ``approval_request_id``.
    """
    await register_harbor_robot_operations(embedding_service=stub_embedding_service)
    args = {
        "connector_id": "harbor-rest-2.x",
        "op_id": "harbor.robot.delete",
        "target": _TARGET_NAME,
        "params": {"project": "proj", "id": 7},
    }
    preview = await preview_operation(requester, args)
    assert preview["status"] == "ok", preview
    parked = await call_operation(requester, {**args, "preview_hash": preview["preview_hash"]})
    assert parked["status"] == "awaiting_approval", parked
    return UUID(parked["extras"]["approval_request_id"])


def _approve_via_decide(
    request_id: UUID,
    mock: respx.MockRouter,
    *,
    approver_sub: str,
) -> dict[str, Any]:
    """Approve *request_id* over HTTP ``/decide`` as a distinct operator.

    Mocks OIDC discovery + JWKS on *mock* (the same respx router already
    intercepting the Harbor HTTP call), mints a token for *approver_sub*
    (≠ the requester — the self-approval guard rejects the requester), and
    posts the decision. The route re-hydrates the stored target and
    re-dispatches with ``_approved=True``; returns the decision-response
    body so callers assert ``dispatch_status``.
    """
    # Re-callable within one test: a fresh keypair is minted each call (same
    # kid), so clear the in-process JWKS cache first — otherwise a second
    # /decide verifies its token against the first call's cached key and fails
    # jws_signature_mismatch.
    clear_jwks_cache()
    key = make_rsa_keypair("kid-decider")
    mock_discovery_and_jwks(mock, public_jwks(key))
    # An admin, so the approver may approve another person's destructive
    # change too (#3328).
    token = mint_token(
        key,
        fresh_sign_in=True,
        sub=approver_sub,
        tenant_role=TenantRole.TENANT_ADMIN.value,
        tenant_id=str(_TENANT_ID),
    )
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/approvals/{request_id}/decide",
            headers={"Authorization": f"Bearer {token}"},
            json={"decision": "approved"},
        )
    assert response.status_code == 200, response.text
    return response.json()


async def _fetch_audit_rows(op_id: str) -> list[AuditLog]:
    """Return audit rows for *op_id*, oldest first.

    ``op_id`` / ``result_status`` live inside the JSON ``payload`` column
    (not as top-level ``AuditLog`` columns), so filter in Python after a
    tenant-scoped load — SQLite JSON-path predicates are not portable.
    """
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(AuditLog).where(AuditLog.tenant_id == _TENANT_ID).order_by(AuditLog.occurred_at)
        )
        rows = list(result.scalars().all())
    return [r for r in rows if isinstance(r.payload, dict) and r.payload.get("op_id") == op_id]


# ---------------------------------------------------------------------------
# (AC1) Human dispatch parks + audit row records the needs-approval verdict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_robot_create_parks_and_audits_needs_approval(
    stub_embedding_service: AsyncMock,
    _persisted_harbor_target: UUID,
) -> None:
    """Dispatching ``harbor.robot.create`` as a human parks — not executes (#147).

    AC1: the op returns ``awaiting_approval`` (four-eyes gate) with an
    ``approval_request_id``, and the parked "request" audit row carries
    ``policy_decision = "needs-approval"`` (the column landed in #130 /
    migration 0051). No audit row carries the (never-minted) secret.
    """
    requester = _make_operator()
    request_id = await _park_robot_create(stub_embedding_service, requester=requester)

    # The parked "request" audit row honestly records the gate verdict.
    rows = await _fetch_audit_rows("harbor.robot.create")
    request_rows = [r for r in rows if r.payload.get("result_status") == "request"]
    assert len(request_rows) == 1
    assert request_rows[0].policy_decision == "needs-approval"

    # The op never executed, so no secret can have reached any audit row.
    _no_secret_in_any_row(rows)

    assert request_id  # a pending row exists to decide


# ---------------------------------------------------------------------------
# (AC2) credential_mint audit-row contract through approve → resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_robot_create_secret_not_in_audit_row(
    stub_embedding_service: AsyncMock,
    _persisted_harbor_target: UUID,
    fake_vault: Any,
) -> None:
    """``harbor.robot.create`` is audited as ``credential_mint`` without the secret.

    DoD (AC3 of #621, AC2 of #147) — the check runs against the
    **executed** op. The requester parks the mint; a second operator
    approves via ``/decide``; the re-dispatch mints the credential and
    writes its audit row: the minted secret never appears in the stored
    row nor in the answer, while the Vault write carries it (proves the
    exclusion is real, not vacuous).
    """
    requester = _make_operator(sub="op-requester")

    with respx.mock() as mock:
        _mock_robot_create(mock)
        request_id = await _park_robot_create(stub_embedding_service, requester=requester)
        # Parking must not have recorded the (never-minted) secret.
        _no_secret_in_any_row(await _fetch_audit_rows("harbor.robot.create"))

        body = _approve_via_decide(request_id, mock, approver_sub="op-approver")

    assert body["dispatch_status"] == "ok", body
    # The answer names the Vault place, not the secret. The secret reached
    # the Vault write, so the audit-row exclusion below is a real one.
    assert body["dispatch_result"]["status"] == "stored"
    assert body["dispatch_result"]["stored_to"]["path"] == _VAULT_PATH
    assert _SENTINEL_SECRET not in json.dumps(body)
    assert fake_vault.secrets.kv.v2.patch_calls[-1]["secret"] == {"secret": _SENTINEL_SECRET}

    mint_rows = await _fetch_audit_rows("harbor.robot.create")
    # Exactly one *executed* credential_mint row (the resume run).
    executed = [r for r in mint_rows if r.payload.get("result_status") == "ok"]
    assert len(executed) == 1
    _assert_credential_mint_row_has_no_secret(executed[0], "harbor.robot.create")


# ---------------------------------------------------------------------------
# (AC2) harbor.robot.delete is a plain write — governed, executes on resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_robot_delete_is_audited_as_write(
    stub_embedding_service: AsyncMock,
    _persisted_harbor_target: UUID,
) -> None:
    """``harbor.robot.delete`` is audited with class ``write``.

    Contrast test: ``harbor.robot.delete`` classifies ``write``, not
    ``credential_mint``. The divergent class is solely due to
    :func:`classify_op`.

    Since #3288 the op is ``safety_level=destructive`` + ``requires_approval``,
    so the write no longer executes on a lone dispatch — it runs on the
    approve→resume path (preview-bound park → second-operator approval →
    audited resume). The class is asserted against the **executed**
    (post-approval) op, exactly as the credential_mint side is.
    """
    requester = _make_operator(sub="op-requester")

    with respx.mock() as mock:
        _mock_robot_7_read(mock)
        mock.delete(_ROBOT_7_URL).mock(return_value=respx.MockResponse(200))
        request_id = await _park_robot_delete(stub_embedding_service, requester=requester)
        # Parking must not have written an executed row (nothing ran yet).
        parked = await _fetch_audit_rows("harbor.robot.delete")
        assert not any(r.payload.get("result_status") == "ok" for r in parked)

        body = _approve_via_decide(request_id, mock, approver_sub="op-approver")

    assert body["dispatch_status"] == "ok", body

    delete_rows = [
        r
        for r in await _fetch_audit_rows("harbor.robot.delete")
        if r.payload.get("result_status") == "ok"
    ]
    assert len(delete_rows) == 1
    row = delete_rows[0]
    assert row.payload["op_class"] == "write"
    assert row.payload["op_class"] != "credential_mint"


@pytest.mark.asyncio
async def test_credential_mint_and_write_diverge_on_same_dispatch_path(
    stub_embedding_service: AsyncMock,
    _persisted_harbor_target: UUID,
) -> None:
    """Create is ``credential_mint``; delete is ``write`` — both post-approval.

    Both ops flow through the identical dispatch + audit + approve→resume
    infrastructure against the same target. The only variable is the op-id:
    create classifies ``credential_mint``, delete classifies ``write``.
    Since #3288 both are approval-gated (create ``credential_mint``/#147,
    delete ``destructive``/#3288), so the divergent class on the executed
    ops proves :func:`classify_op` drives the behaviour, not the handler,
    target, or gate.
    """
    requester = _make_operator(sub="op-requester")
    await register_harbor_robot_operations(embedding_service=stub_embedding_service)

    with respx.mock() as mock:
        _mock_robot_create(mock)
        _mock_robot_7_read(mock)
        mock.delete(_ROBOT_7_URL).mock(return_value=respx.MockResponse(200))

        # Governed destructive write: preview-bound park, then execute on approval.
        delete_request_id = await _park_robot_delete(stub_embedding_service, requester=requester)
        delete_body = _approve_via_decide(delete_request_id, mock, approver_sub="op-approver")
        assert delete_body["dispatch_status"] == "ok", delete_body

        # Gated credential-mint parks, then executes on second-operator approval.
        create_request_id = await _park_robot_create(stub_embedding_service, requester=requester)
        create_body = _approve_via_decide(create_request_id, mock, approver_sub="op-approver")
        assert create_body["dispatch_status"] == "ok", create_body

    create_row = next(
        r
        for r in await _fetch_audit_rows("harbor.robot.create")
        if r.payload.get("result_status") == "ok"
    )
    delete_row = next(
        r
        for r in await _fetch_audit_rows("harbor.robot.delete")
        if r.payload.get("result_status") == "ok"
    )

    # Same path, different class — classifier-driven by construction.
    assert create_row.payload["op_class"] == "credential_mint"
    assert delete_row.payload["op_class"] == "write"
    _assert_credential_mint_row_has_no_secret(create_row, "harbor.robot.create")


# ---------------------------------------------------------------------------
# (AC3) No credential-mint op may silently ship requires_approval=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_harbor_credential_mint_op_bypasses_approval(
    stub_embedding_service: AsyncMock,
) -> None:
    """Every harbor-registered ``credential_mint`` op is four-eyes-gated (#147).

    The non-agent policy gate (``_non_agent_verdict``) keys only on
    ``requires_approval``, so a ``credential_mint`` op (privilege issuance)
    left ``requires_approval=False`` lets a human ``tenant_admin`` mint a
    credential with no four-eyes step — the bypass #147 closes. This is the
    harbor analogue of bind9's ``test_no_dangerous_op_bypasses_approval``
    (#129): it runs the real registrar and asserts the invariant against
    the persisted descriptors, so a future harbor mint op can't
    reintroduce the gap.
    """
    from meho_backplane.broadcast.events import classify_op
    from meho_backplane.db.models import EndpointDescriptor

    await register_harbor_robot_operations(embedding_service=stub_embedding_service)

    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(EndpointDescriptor).where(EndpointDescriptor.product == "harbor")
        )
        descriptors = list(result.scalars().all())

    assert descriptors, "expected harbor descriptors to be registered"

    # harbor.robot.create classifies credential_mint and MUST be gated.
    mint_ops = [d for d in descriptors if classify_op(d.op_id) == "credential_mint"]
    assert any(d.op_id == "harbor.robot.create" for d in mint_ops), (
        "harbor.robot.create must classify credential_mint — the guard "
        "asserts on that class; a mis-classification would silently void it"
    )
    offenders = [d.op_id for d in mint_ops if not d.requires_approval]
    assert offenders == [], (
        f"credential_mint harbor ops shipped without four-eyes gating: {offenders}"
    )
