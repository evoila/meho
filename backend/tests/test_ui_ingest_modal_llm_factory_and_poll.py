# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Regression tests for web console connector ingest modal (#8330).

Covers:
1. Console form submit explicitly passes ``get_llm_client_factory()`` to
   ``ingest_endpoint`` (isolated from the endpoint fallback) and seeds a poll
   panel with ``hx-target="this"`` alongside ``hx-swap="outerHTML"``.
2. Direct Python call to ``ingest_endpoint(body=..., operator=...)`` without
   explicit ``llm_client_factory`` resolves ``get_llm_client_factory()``.
3. ``IngestionPipelineService.ingest`` attaches ``committed_result`` (with
   ``grouping=None``) when grouping raises ``LlmClientUnavailable`` or
   ``LlmOutputInvalid`` after the register phase committed, and leaves
   ``committed_result`` unset for pre-register failures and ``dry_run``.
4. REST and MCP ``_job_to_response`` projections match for a failed job with
   committed counts, and ``GET /api/v1/connectors/ingest/jobs/{id}`` returns
   200 with ``ingestion`` for tenant A and 404 for tenant B.
5. Running poll fragments carry ``hx-target="this"``; terminal failed panels
   drop polling directives, show the stored-counts note only when register
   committed, and return ``job_lost`` with zero leaked data for tenant B.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from meho_backplane.api.v1 import connectors_ingest as rest_mod
from meho_backplane.api.v1.connectors_ingest import (
    get_llm_client_factory,
    ingest_endpoint,
    set_llm_client_factory,
)
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.mcp.tools import connector_ingest as mcp_mod
from meho_backplane.operations.ingest import (
    IngestionPipelineService,
    IngestionResult,
    IngestJobHandle,
    IngestRequest,
    LlmClientUnavailable,
    LlmOutputInvalid,
    SpecSource,
    default_llm_client_factory,
    get_job_registry,
    reset_job_registry_for_tests,
)
from meho_backplane.operations.ingest.jobs import run_ingest_job
from meho_backplane.operations.ingest.pipeline import IngestionPipelineResult
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import UISessionContext, require_ui_session
from meho_backplane.ui.routes.connectors.ingest_router import build_ingest_router
from meho_backplane.ui.routes.connectors.operator import resolve_human_admin_or_403

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-000000008330")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-000000008331")


def _admin(tenant_id: uuid.UUID = _TENANT_A, *, platform_admin: bool = False) -> Operator:
    return Operator(
        sub=f"admin-{tenant_id.hex[-4:]}",
        name="Admin",
        email=None,
        raw_jwt="hdr.pay.sig",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
        platform_admin=platform_admin,
    )


def _session_ctx(tenant_id: uuid.UUID = _TENANT_A) -> UISessionContext:
    return UISessionContext(
        session_id=uuid.uuid4(),
        operator_sub=f"admin-{tenant_id.hex[-4:]}",
        tenant_id=tenant_id,
    )


def _build_ui_app(tenant_id: uuid.UUID) -> FastAPI:
    admin = _admin(tenant_id=tenant_id)
    session_ctx = _session_ctx(tenant_id=tenant_id)

    async def _op_dep() -> Operator:
        return admin

    async def _sess_dep() -> UISessionContext:
        return session_ctx

    app = FastAPI()
    app.include_router(build_ingest_router())
    app.dependency_overrides[resolve_human_admin_or_403] = _op_dep
    app.dependency_overrides[require_ui_session] = _sess_dep
    return app


def _build_rest_app(tenant_id: uuid.UUID) -> FastAPI:
    admin = _admin(tenant_id=tenant_id)

    async def _op_dep() -> Operator:
        return admin

    app = FastAPI()
    app.include_router(rest_mod.router)
    app.dependency_overrides[rest_mod._require_admin.dependency] = _op_dep
    return app


@pytest.fixture(autouse=True)
def _clean_registries(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test.invalid/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    prev_factory = get_llm_client_factory()
    reset_job_registry_for_tests()
    set_llm_client_factory(default_llm_client_factory)
    yield
    reset_job_registry_for_tests()
    set_llm_client_factory(prev_factory)
    get_settings.cache_clear()


def test_default_llm_client_factory_message_mentions_direct_caller() -> None:
    """Fail-closed default error names direct in-process callers as a possible cause."""
    with pytest.raises(LlmClientUnavailable, match="direct"):
        default_llm_client_factory()


def test_console_form_submit_explicitly_passes_wired_factory_and_seed_sets_hx_target_this() -> None:
    """Modal submit passes ``llm_client_factory=get_llm_client_factory()`` directly."""

    class _StubLlm:
        async def complete(self, prompt: str) -> str:
            _ = prompt
            return "{}"

    def _wired_factory() -> Any:
        return _StubLlm()

    set_llm_client_factory(_wired_factory)
    assert get_llm_client_factory() is _wired_factory

    captured_kwargs: list[dict[str, Any]] = []

    async def _fake_ingest_endpoint(**kwargs: Any) -> JSONResponse:
        captured_kwargs.append(dict(kwargs))
        job_id = uuid.uuid4()
        handle = IngestJobHandle(
            job_id=job_id,
            status="running",
            poll_url=f"/api/v1/connectors/ingest/jobs/{job_id}",
        )
        return JSONResponse(status_code=202, content=handle.model_dump(mode="json"))

    app = _build_ui_app(_TENANT_A)
    with patch(
        "meho_backplane.ui.routes.connectors.ingest_modal.ingest_endpoint",
        _fake_ingest_endpoint,
    ):
        resp = TestClient(app).post(
            "/ui/connectors/registry/ingest",
            data={
                "mode": "explicit",
                "product": "demo",
                "version": "1.0",
                "impl_id": "demo-rest",
                "spec_uri": ["https://specs.example.test/demo.yaml"],
                "scope": "tenant",
            },
        )

    assert resp.status_code == 200, resp.text
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0].get("llm_client_factory") is _wired_factory
    # Seeded poll panel carries hx-target="this" so outerHTML never destroys #ingest-result.
    assert 'hx-target="this"' in resp.text
    assert 'hx-swap="outerHTML"' in resp.text
    assert 'hx-trigger="every ' in resp.text


@pytest.mark.asyncio
async def test_direct_ingest_endpoint_call_resolves_wired_factory() -> None:
    """Direct ingest_endpoint(...) call without factory uses get_llm_client_factory()."""

    def _wired() -> Any:
        return object()

    set_llm_client_factory(_wired)
    observed: list[Any] = []

    async def _fake_sync(
        *,
        service: IngestionPipelineService,
        resolved: IngestRequest,
        catalog_entry: str | None,
        spec_info_versions_compatible: Any,
    ) -> Any:
        _ = (resolved, catalog_entry, spec_info_versions_compatible)
        observed.append(service._llm_client_factory)
        return JSONResponse(status_code=200, content={"ok": True})

    body = IngestRequest(
        product="demo",
        version="1.0",
        impl_id="demo-rest",
        tenant_id=_TENANT_A,
        specs=[SpecSource(uri="https://specs.example.test/demo.yaml")],
        dry_run=True,
    )
    with patch("meho_backplane.api.v1.connectors_ingest._run_sync_ingest", _fake_sync):
        resp = await ingest_endpoint(body=body, operator=_admin(tenant_id=_TENANT_A))
    assert resp.status_code == 200
    assert observed == [_wired]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "grouping_error",
    [
        LlmClientUnavailable("no model key configured"),
        LlmOutputInvalid(
            pass_name="propose_groups",
            raw_output="not json",
            parse_error=ValueError("invalid json"),
        ),
    ],
)
async def test_pipeline_real_run_attaches_committed_result_on_grouping_error(
    monkeypatch: pytest.MonkeyPatch,
    grouping_error: LlmClientUnavailable | LlmOutputInvalid,
) -> None:
    """``_dispatch_real_run`` attaches committed register counts on grouping pass-through errors."""
    summary = IngestionResult(
        inserted_count=12,
        updated_count=113,
        skipped_count=1150,
        connector_registered=True,
        operations_grouped=False,
    )
    service = IngestionPipelineService(
        _admin(tenant_id=_TENANT_A),
        sessionmaker=MagicMock(),
    )

    async def _allow_tenant_import(**_kwargs: Any) -> None:
        return None

    def _validate(**_kwargs: Any) -> None:
        return None

    async def _register(**_kwargs: Any) -> IngestionResult:
        return summary

    async def _group(**_kwargs: Any) -> Any:
        raise grouping_error

    monkeypatch.setattr(service, "assert_tenant_import_allowed", _allow_tenant_import)
    monkeypatch.setattr(service, "_validate_spec_versions", _validate)
    monkeypatch.setattr(service, "_run_register_phase", _register)
    monkeypatch.setattr(service, "_run_grouping_phase", _group)

    with pytest.raises(type(grouping_error)) as exc_info:
        await service.ingest(
            product="demo",
            version="1.0",
            impl_id="demo-rest",
            specs=[SpecSource(uri="https://specs.example.test/demo.yaml", content="{}")],
            tenant_id=_TENANT_A,
        )

    attached = exc_info.value.committed_result
    assert isinstance(attached, IngestionPipelineResult)
    assert attached.connector_id == "demo-rest-1.0"
    assert attached.ingestion == summary
    assert attached.grouping is None


@pytest.mark.asyncio
async def test_pipeline_pre_register_and_dry_run_failures_leave_committed_result_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failures before register commits and ``dry_run`` failures do not attach committed counts."""
    service = IngestionPipelineService(
        _admin(tenant_id=_TENANT_A),
        sessionmaker=MagicMock(),
    )

    async def _allow_tenant_import(**_kwargs: Any) -> None:
        return None

    def _validate(**_kwargs: Any) -> None:
        return None

    async def _register_boom(**_kwargs: Any) -> IngestionResult:
        raise LlmClientUnavailable("failed before register committed")

    monkeypatch.setattr(service, "assert_tenant_import_allowed", _allow_tenant_import)
    monkeypatch.setattr(service, "_validate_spec_versions", _validate)
    monkeypatch.setattr(service, "_run_register_phase", _register_boom)

    with pytest.raises(LlmClientUnavailable) as pre_reg_exc:
        await service.ingest(
            product="demo",
            version="1.0",
            impl_id="demo-rest",
            specs=[SpecSource(uri="https://specs.example.test/demo.yaml", content="{}")],
            tenant_id=_TENANT_A,
        )
    assert pre_reg_exc.value.committed_result is None

    async def _dry_run_boom(**_kwargs: Any) -> IngestionPipelineResult:
        raise LlmClientUnavailable("dry run grouping unavailable")

    monkeypatch.setattr(service, "_run_dry_run", _dry_run_boom)
    with pytest.raises(LlmClientUnavailable) as dry_exc:
        await service.ingest(
            product="demo",
            version="1.0",
            impl_id="demo-rest",
            specs=[SpecSource(uri="https://specs.example.test/demo.yaml", content="{}")],
            tenant_id=_TENANT_A,
            dry_run=True,
        )
    assert dry_exc.value.committed_result is None


@pytest.mark.asyncio
async def test_failed_job_rest_and_mcp_parity_and_rest_route_tenant_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REST and MCP job views agree on failed-with-counts jobs and enforce tenant isolation."""
    registry = get_job_registry()
    summary = IngestionResult(
        inserted_count=12,
        updated_count=113,
        skipped_count=1150,
        connector_registered=True,
        operations_grouped=False,
    )
    service = IngestionPipelineService(
        _admin(tenant_id=_TENANT_A),
        sessionmaker=MagicMock(),
    )

    async def _allow_tenant_import(**_kwargs: Any) -> None:
        return None

    def _validate(**_kwargs: Any) -> None:
        return None

    async def _register(**_kwargs: Any) -> IngestionResult:
        return summary

    async def _group(**_kwargs: Any) -> Any:
        raise LlmClientUnavailable("no model key configured")

    monkeypatch.setattr(service, "assert_tenant_import_allowed", _allow_tenant_import)
    monkeypatch.setattr(service, "_validate_spec_versions", _validate)
    monkeypatch.setattr(service, "_run_register_phase", _register)
    monkeypatch.setattr(service, "_run_grouping_phase", _group)

    job = await registry.create(
        product="demo",
        version="1.0",
        impl_id="demo-rest",
        tenant_id=_TENANT_A,
        operator_sub="admin-8330",
        catalog_entry=None,
        spec_uris=("https://specs.example.test/demo.yaml",),
    )

    async def _pipeline_call() -> IngestionPipelineResult:
        return await service.ingest(
            product="demo",
            version="1.0",
            impl_id="demo-rest",
            specs=[SpecSource(uri="https://specs.example.test/demo.yaml", content="{}")],
            tenant_id=_TENANT_A,
        )

    await run_ingest_job(
        job.job_id,
        pipeline_call=_pipeline_call,
        registry=registry,
        dispatchability_check=None,
    )

    stored_job = await registry.get(
        job.job_id, tenant_id=_TENANT_A, is_tenant_admin=True, is_platform_admin=False
    )
    rest_view = rest_mod._job_to_response(stored_job)
    mcp_view = mcp_mod._job_to_response(stored_job)
    assert rest_view == mcp_view
    assert rest_view.status == "failed"
    assert rest_view.error_class == "LlmClientUnavailable"
    assert rest_view.grouping is None
    assert rest_view.ingestion is not None
    assert rest_view.ingestion.inserted_count == 12
    assert rest_view.ingestion.updated_count == 113
    assert rest_view.ingestion.skipped_count == 1150

    resp_a = TestClient(_build_rest_app(_TENANT_A)).get(
        f"/api/v1/connectors/ingest/jobs/{job.job_id}"
    )
    assert resp_a.status_code == 200, resp_a.text
    payload_a = resp_a.json()
    assert payload_a["status"] == "failed"
    assert payload_a["error_class"] == "LlmClientUnavailable"
    assert payload_a["grouping"] is None
    assert payload_a["ingestion"]["inserted_count"] == 12
    assert payload_a["ingestion"]["updated_count"] == 113
    assert payload_a["ingestion"]["skipped_count"] == 1150

    resp_b = TestClient(_build_rest_app(_TENANT_B)).get(
        f"/api/v1/connectors/ingest/jobs/{job.job_id}"
    )
    assert resp_b.status_code == 404
    assert resp_b.json()["detail"] == "ingest_job_not_found"


@pytest.mark.asyncio
async def test_console_poll_fragments_running_failed_with_counts_and_cross_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running poll uses hx-target=this; failed shows counts; tenant B gets job_lost."""
    registry = get_job_registry()
    running_job = await registry.create(
        product="demo",
        version="1.0",
        impl_id="demo-rest",
        tenant_id=_TENANT_A,
        operator_sub="admin-8330",
        catalog_entry=None,
        spec_uris=("https://specs.example.test/demo.yaml",),
    )

    client_a = TestClient(_build_ui_app(_TENANT_A))
    running_html = client_a.get(f"/ui/connectors/registry/ingest/jobs/{running_job.job_id}").text
    assert 'hx-target="this"' in running_html
    assert 'hx-swap="outerHTML"' in running_html
    assert 'hx-trigger="every ' in running_html

    summary = IngestionResult(
        inserted_count=12,
        updated_count=113,
        skipped_count=1150,
        connector_registered=True,
        operations_grouped=False,
    )
    service = IngestionPipelineService(
        _admin(tenant_id=_TENANT_A),
        sessionmaker=MagicMock(),
    )

    async def _allow_tenant_import(**_kwargs: Any) -> None:
        return None

    def _validate(**_kwargs: Any) -> None:
        return None

    async def _register(**_kwargs: Any) -> IngestionResult:
        return summary

    async def _group(**_kwargs: Any) -> Any:
        raise LlmClientUnavailable("no model key configured")

    monkeypatch.setattr(service, "assert_tenant_import_allowed", _allow_tenant_import)
    monkeypatch.setattr(service, "_validate_spec_versions", _validate)
    monkeypatch.setattr(service, "_run_register_phase", _register)
    monkeypatch.setattr(service, "_run_grouping_phase", _group)

    failed_job = await registry.create(
        product="demo",
        version="1.0",
        impl_id="demo-rest",
        tenant_id=_TENANT_A,
        operator_sub="admin-8330",
        catalog_entry=None,
        spec_uris=("https://specs.example.test/demo.yaml",),
    )

    async def _pipeline_call() -> IngestionPipelineResult:
        return await service.ingest(
            product="demo",
            version="1.0",
            impl_id="demo-rest",
            specs=[SpecSource(uri="https://specs.example.test/demo.yaml", content="{}")],
            tenant_id=_TENANT_A,
        )

    await run_ingest_job(
        failed_job.job_id,
        pipeline_call=_pipeline_call,
        registry=registry,
        dispatchability_check=None,
    )

    failed_html = client_a.get(f"/ui/connectors/registry/ingest/jobs/{failed_job.job_id}").text
    assert "data-job-failed" in failed_html
    assert "data-job-failed-stored-note" in failed_html
    assert "Operations were stored in the registry; grouping did not complete." in failed_html
    assert "12 inserted" in failed_html
    assert "113 updated" in failed_html
    assert "1150 skipped" in failed_html
    assert "hx-trigger=" not in failed_html
    assert "hx-target=" not in failed_html

    cross_html = (
        TestClient(_build_ui_app(_TENANT_B))
        .get(f"/ui/connectors/registry/ingest/jobs/{failed_job.job_id}")
        .text
    )
    assert "data-job-lost" in cross_html
    assert "LlmClientUnavailable" not in cross_html
    assert "113 updated" not in cross_html
    assert "hx-trigger=" not in cross_html


@pytest.mark.asyncio
async def test_failed_job_before_register_has_no_stored_note() -> None:
    """A failure before register commits keeps ingestion=None and omits the stored note."""
    registry = get_job_registry()
    job = await registry.create(
        product="demo",
        version="1.0",
        impl_id="demo-rest",
        tenant_id=_TENANT_A,
        operator_sub="admin-8330",
        catalog_entry=None,
        spec_uris=("https://specs.example.test/demo.yaml",),
    )

    async def _parse_boom() -> IngestionPipelineResult:
        raise ValueError("malformed OpenAPI spec")

    await run_ingest_job(
        job.job_id,
        pipeline_call=_parse_boom,
        registry=registry,
        dispatchability_check=None,
    )
    stored_job = await registry.get(
        job.job_id, tenant_id=_TENANT_A, is_tenant_admin=True, is_platform_admin=False
    )
    rest_view = rest_mod._job_to_response(stored_job)
    mcp_view = mcp_mod._job_to_response(stored_job)
    assert rest_view == mcp_view
    assert rest_view.status == "failed"
    assert rest_view.ingestion is None

    html = (
        TestClient(_build_ui_app(_TENANT_A))
        .get(f"/ui/connectors/registry/ingest/jobs/{job.job_id}")
        .text
    )
    assert "data-job-failed" in html
    assert "data-job-failed-stored-note" not in html
    assert "malformed OpenAPI spec" in html
