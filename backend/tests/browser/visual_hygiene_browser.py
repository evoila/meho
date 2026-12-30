# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shift-left visual layout, data-hygiene and screenshot checks for the Web Console.

Two halves:
1. **Bad-case detector self-tests** prove every deterministic check in
   :mod:`tests.browser._layout_audit` catches the real defect it guards against
   (page horizontal overflow, container right-border overflow, clipped action
   buttons, unbounded side drawers, DaisyUI ``.card-body`` flex-column inline
   text splits, raw microsecond ISO timestamps with ``T`` or space separator,
   and raw Python ``None``/``True``/``False`` table cells) and stays silent on
   clean markup.
2. **Real console surface checks** start the production FastAPI app with
   realistic dense seed data, open core pages plus an interactive Approval
   review modal and Topology node drawer at both laptop (``1280x800``) and
   desktop (``1440x900``) viewports in both dark and light themes, run
   :func:`audit_page_layout`, and save PNG snapshots when
   ``MEHO_UI_SNAPSHOT_DIR`` is set (via ``./scripts/ui-visual-check.sh``).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, Page, expect, sync_playwright
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.checks import health
from meho_backplane.connector_packages import ConnectorPackage
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    AgentPermission,
    AgentPrincipal,
    AgentRun,
    ApprovalChatopsChannel,
    ApprovalRequest,
    AuditEventClass,
    AuditLog,
    CheckDashboard,
    GraphEdge,
    GraphNode,
    RunApproval,
    Target,
    Tenant,
)
from meho_backplane.main import app
from meho_backplane.session_store.hosted_runs import HOSTED_RUN_APP
from meho_backplane.session_store.models import AgentSessionEvent, AgentSessionRecord
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.flow import clear_discovery_cache
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.browser._activity_records import (
    CONNECTOR,
    FAILED_ROW_ID,
    RUN_OP,
    RUN_OP_ID,
    SECRET,
    activity_records,
    announcement_stream,
    record_failed_trace,
)
from tests.browser._automation_rows import first_rows, other_rows
from tests.browser._console import Console, open_console, serve_console
from tests.browser._contrast import page_text, too_low
from tests.browser._knowledge_settings_rows import fake_operations, rows
from tests.browser._layout_audit import (
    VIEWPORTS,
    assert_layout_clean,
    audit_page_layout,
    capture_snapshot,
)
from tests.browser._operation_rows import (
    TARGET,
    WITH_OPERATIONS,
    WITHOUT_OPERATIONS,
    groups_and_target,
    operations,
    register_connectors,
)

_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_THEMES = ("dark", "light")

_CORE_PAGES: tuple[tuple[str, str], ...] = (
    ("dashboard", "/ui/"),
    ("connectors", "/ui/connectors"),
    ("add-target", "/ui/connectors/target-form/new"),
    ("policy", "/ui/policy"),
    ("audit", "/ui/audit"),
    ("memory", "/ui/memory"),
    ("get-started", "/ui/get-started"),
    ("broadcast", "/ui/broadcast"),
)

#: The tabs of the Approvals workspace -> a text that the seeded page shows.
_APPROVAL_PAGES: tuple[tuple[str, str, str], ...] = (
    ("approvals_pending", "/ui/approvals", "POST:/appliance/recovery/backup/job"),
    ("approvals_history", "/ui/approvals/history", "withdrawn by the sender"),
    ("run_approvals", "/ui/run-approvals", "gh:example/ops#3100"),
    ("chat_channels", "/ui/approvals/notifications", "Platform on-call"),
)

#: The pages of the Automation workspace -> a text that the seeded page shows.
_AUTOMATION_PAGES: tuple[tuple[str, str, str], ...] = (
    ("health", "/ui/checks", "Disk space of the backup store"),
    ("health_sensors", "/ui/checks?q=certificate", "Certificate of the customer portal"),
    ("health_no_match", "/ui/checks?q=nothing-like-this", "No sensor matches"),
    ("runbooks", "/ui/runbooks", "Restart the web servers"),
    ("schedules", "/ui/scheduler", "Monday to Friday at 06:00"),
    ("event_sources", "/ui/event-sources", "Alerts of the monitoring"),
    ("automation_addon", "/ui/automation", "No automation add-on is paired"),
)


#: The pages of the Knowledge workspace -> a text that the seeded page shows.
_KNOWLEDGE_PAGES: tuple[tuple[str, str, str], ...] = (
    ("articles", "/ui/kb", "Showing 1"),
    ("article", "/ui/kb/site-vcenter-certificate-renewal-1", "What to do"),
    ("article_edit", "/ui/kb/site-vcenter-certificate-renewal-1/edit", "Markdown text"),
    ("upload", "/ui/kb/upload", "No files selected"),
    ("memory", "/ui/memory", "Expired, waiting to be deleted"),
    ("memory_none", "/ui/memory?tag=nothing-like-this", "No memories match"),
    ("conventions", "/ui/conventions", "Preamble over budget"),
    ("convention", "/ui/conventions/site-ask-before-you-change-production-1", "Ask the owner"),
    ("corpus", "/ui/corpus", "Collection"),
    ("collections", "/ui/corpus/collections", "site-docs-1"),
    ("collection", "/ui/corpus/collections/site-docs-1", "Readiness"),
    ("retrieval", "/ui/retrieval", "Diagnostics"),
)

#: The pages of the Settings workspace -> a text that the seeded page shows.
_SETTINGS_PAGES: tuple[tuple[str, str, str], ...] = (
    ("general", "/ui/settings/general", "Settings that change what an agent sees"),
    ("vault", "/ui/vault", "List a path"),
    ("vault_status", "/ui/vault/status", "Unsealed"),
    ("keycloak", "/ui/keycloak", "example-realm"),
    ("keycloak_users", "/ui/keycloak/users", "40 of 412"),
    ("file", "/ui/settings", "History"),
    ("account", "/ui/account", "Active sessions"),
)


_AGENT = "nightly-capacity-and-certificate-review-of-all-clusters"
_FAILED_RUN = uuid.UUID("44444444-4444-4444-8444-000000000001")
_WAITING_RUN = uuid.UUID("44444444-4444-4444-8444-000000000002")
_ELEVATION = uuid.UUID("44444444-4444-4444-8444-000000000003")

#: The pages of the Agents workspace -> a text that the seeded page shows.
_AGENT_PAGES: tuple[tuple[str, str, str], ...] = (
    ("agents", "/ui/agents", _AGENT),
    ("agent_runs", "/ui/agents/runs", "Runs 1 to 50"),
    ("agent_principals", "/ui/agents/principals?include_revoked=true", "and 2 more"),
    ("agent_grants", "/ui/agents/grants?include_expired=true", "cluster-apps-01"),
    ("agent_tab_overview", f"/ui/agents/{_AGENT}", "System prompt"),
    ("agent_tab_runs", f"/ui/agents/{_AGENT}/runs", "Runs 1 to 50"),
    ("agent_tab_identity", f"/ui/agents/{_AGENT}/identity", "certificate-watch"),
    ("agent_tab_identity_revoked", "/ui/agents/stopped/identity", "is revoked"),
    ("agent_tab_grants", f"/ui/agents/{_AGENT}/grants", "cluster-apps-01"),
    ("agent_run_console", f"/ui/agents/{_AGENT}/run", "New run"),
    ("agent_run_detail", f"/ui/agents/runs/{_FAILED_RUN}", "unfinished"),
    ("agent_run_detail_waiting", f"/ui/agents/runs/{_WAITING_RUN}", "paused awaiting approval"),
    ("agent_grant_detail", f"/ui/agents/grants/{_ELEVATION}", "elevation"),
)


# ---------------------------------------------------------------------------
# Part 1: Deterministic bad-case self-tests for every detector
# ---------------------------------------------------------------------------


@pytest.fixture
def bare_browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        launched = pw.chromium.launch()
        try:
            yield launched
        finally:
            launched.close()


@pytest.mark.parametrize(
    ("expected_code", "html"),
    [
        (
            "page_horizontal_overflow",
            "<div style='width:2400px;height:40px'>wide</div>",
        ),
        (
            "container_border_overflow",
            """
            <aside
              id="node-drawer"
              style="width:320px;max-height:400px;overflow-y:auto;border:1px solid #444;"
            >
              <p style="white-space:nowrap;">
                /mcp/tools/call/call_operation_with_very_long_path_name_exceeding_scrollable_drawer
              </p>
            </aside>
            """,
        ),
        (
            "container_border_overflow",
            """
            <dialog open style="padding:0;border:0;">
              <div class="modal-box" style="width:360px;max-height:400px;overflow-y:auto;">
                <dl>
                  <dt>path</dt>
                  <dd style="white-space:nowrap;">
                    /api/v1/very_long_unbroken_modal_value_overflowing_box_width_1234567890
                  </dd>
                </dl>
              </div>
            </dialog>
            """,
        ),
        (
            "clipped_primary_action",
            """
            <div style="width:260px;overflow-x:auto;border:1px solid #444;">
              <table style="width:600px;">
                <tr>
                  <td style="width:480px;">long-host-name</td>
                  <td><button type="button" class="btn">View</button></td>
                </tr>
              </table>
            </div>
            """,
        ),
        (
            "unbounded_drawer",
            """
            <aside id="node-drawer" style="width:360px;height:1800px;border:1px solid #444;">
              <p>Very tall drawer without internal vertical scroll</p>
            </aside>
            """,
        ),
        (
            "unbounded_drawer",
            """
            <aside
              id="node-drawer"
              style="width:360px;height:1800px;overflow-x:hidden;border:1px solid #444;"
            >
              <p>Very tall drawer with overflow-x:hidden only</p>
            </aside>
            """,
        ),
        (
            "unbounded_drawer",
            """
            <aside
              id="node-drawer"
              style="width:360px;height:1800px;overflow-y:auto;border:1px solid #444;"
            >
              <p>Very tall drawer with overflow-y:auto and no max-height cap</p>
            </aside>
            """,
        ),
        (
            "flex_column_inline_split",
            """
            <div class="card" style="width:320px;">
              <div class="card-body" style="display:flex;flex-direction:column;">
                Click <strong>View</strong> on any row for details.
              </div>
            </div>
            """,
        ),
        (
            "raw_microsecond_iso",
            """
            <div class="card" style="width:420px;padding:12px;">
              <p>2026-12-22T14:45:26.844448+00:00</p>
            </div>
            """,
        ),
        (
            "raw_microsecond_iso",
            """
            <div class="card" style="width:420px;padding:12px;">
              <p>2026-12-28T16:23:28.077130</p>
            </div>
            """,
        ),
        (
            "raw_microsecond_iso",
            """
            <div class="card" style="width:420px;padding:12px;">
              <p>2026-12-28 16:23:28.077130+00:00</p>
            </div>
            """,
        ),
        (
            "raw_microsecond_iso",
            """
            <div class="card" style="width:420px;padding:12px;">
              <p>2026-12-28 16:23:28.077130</p>
            </div>
            """,
        ),
        (
            "raw_python_literal_cell",
            """
            <table>
              <tr><th>fast_backup</th><td>None</td></tr>
            </table>
            """,
        ),
        (
            "raw_python_literal_cell",
            """
            <dl><dt>enabled</dt><dd>True</dd></dl>
            """,
        ),
        (
            "raw_python_literal_cell",
            """
            <table>
              <tr><th>verify_tls</th><td>False</td></tr>
            </table>
            """,
        ),
    ],
)
def test_self_detector_catches_bad_markup(
    bare_browser: Browser, expected_code: str, html: str
) -> None:
    context = bare_browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        page.set_content(f"<!doctype html><html><body style='margin:0'>{html}</body></html>")
        defects = audit_page_layout(page)
        codes = {d.code for d in defects}
        assert expected_code in codes, f"Expected {expected_code!r}, got {defects}"
    finally:
        context.close()


def test_self_detector_passes_clean_markup(bare_browser: Browser) -> None:
    context = bare_browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        page.set_content(
            """<!doctype html>
            <html><body style="margin:0;padding:16px;">
              <div class="card" style="width:420px;border:1px solid #444;padding:12px;">
                <div class="card-body" style="display:flex;flex-direction:column;">
                  <p>Click <strong>View</strong> on any row for details.</p>
                </div>
                <table>
                  <tr><th>fast_backup</th><td>&mdash;</td></tr>
                  <tr>
                    <th>Updated</th>
                    <td>
                      <time datetime="2026-12-22T14:45:26.844448+00:00">2026-12-22 14:45 UTC</time>
                    </td>
                  </tr>
                </table>
              </div>
              <aside
                id="node-drawer"
                style="width:360px;max-height:500px;overflow-y:auto;border:1px solid #444;"
              >
                <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
                  /mcp/tools/call/call_operation_with_very_long_path_name_truncated_cleanly
                </div>
                <button type="button" class="btn">Close</button>
              </aside>
            </body></html>"""
        )
        assert_layout_clean(page, surface="clean-markup")
    finally:
        context.close()


# ---------------------------------------------------------------------------
# Part 2: Real MEHO Console surfaces with realistic dense fixtures
# ---------------------------------------------------------------------------


async def _seed_realistic_estate(access_token: str) -> uuid.UUID:
    """Seed realistic multi-surface data: approvals, dense topology & recent ops."""
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=_TENANT, slug="example-tenant", name="Example Tenant"))
        await session.flush()

        mapped_targets: list[Target] = []
        mapped_target_nodes: list[GraphNode] = []
        for idx, (slug, product) in enumerate(
            [
                ("cluster-apps-01", "k8s"),
                ("cluster-infra-01", "k8s"),
                ("cluster-mgmt-01", "k8s"),
                ("vcenter-core-01", "vmware"),
            ]
        ):
            t = Target(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                name=slug,
                product=product,
                host=f"{slug}.example.test",
            )
            session.add(t)
            mapped_targets.append(t)
            tn = GraphNode(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                target_id=t.id,
                kind="target",
                name=slug,
                discovered_by=product,
                source_scope=f"target:{t.id}",
                first_seen=now - timedelta(days=60),
                last_seen=now - timedelta(minutes=5 + idx),
                properties={"git_version": "v1.34.5", "platform": "linux/amd64"},
            )
            session.add(tn)
            mapped_target_nodes.append(tn)
            for c in range(12):
                child = GraphNode(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT,
                    target_id=t.id,
                    kind="namespace" if product == "k8s" else "vm",
                    name=f"{slug}-workload-service-{c:02d}",
                    discovered_by=product,
                    source_scope=f"target:{t.id}",
                    first_seen=now - timedelta(days=30),
                    last_seen=now - timedelta(minutes=10),
                    properties={},
                )
                session.add(child)
                session.add(
                    GraphEdge(
                        id=uuid.uuid4(),
                        tenant_id=_TENANT,
                        from_node_id=child.id,
                        to_node_id=tn.id,
                        kind="belongs-to",
                        source="auto",
                        discovered_by=product,
                        first_seen=now - timedelta(days=30),
                        last_seen=now - timedelta(minutes=10),
                        properties={},
                    )
                )

        for i in range(len(mapped_target_nodes) - 1):
            session.add(
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT,
                    from_node_id=mapped_target_nodes[i].id,
                    to_node_id=mapped_target_nodes[i + 1].id,
                    kind="depends-on",
                    source="auto",
                    discovered_by="stitcher",
                    first_seen=now - timedelta(days=10),
                    last_seen=now - timedelta(minutes=5),
                    properties={},
                )
            )

        for idx in range(40):
            session.add(
                Target(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT,
                    name=f"edge-worker-node-{idx:02d}",
                    product="linux",
                    host=f"edge-worker-node-{idx:02d}.example.test",
                )
            )

        for idx in range(10):
            session.add(
                AuditLog(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT,
                    operator_sub="agent-worker",
                    target_id=mapped_targets[0].id,
                    method="MCP" if idx % 2 == 0 else "POST",
                    path="/mcp/tools/call/call_operation"
                    if idx % 2 == 0
                    else "/api/v1/operations/preview",
                    status_code=200 if idx % 3 else 403,
                    request_id=uuid.uuid4(),
                    duration_ms=42,
                    occurred_at=now - timedelta(hours=idx, microseconds=844448),
                    payload={},
                )
            )

        ticket = "gh:example/ops#2165"
        for step_idx in range(6):
            op = (
                "GET:/appliance/recovery/backup/schedules"
                if step_idx % 2 == 0
                else "GET:/appliance/recovery/backup/parts"
            )
            session.add(
                ApprovalRequest(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT,
                    principal_sub="personal-agent-1",
                    op_id=op,
                    connector_id="vmware-rest-9.0",
                    target_id=mapped_targets[3].id,
                    params_hash=f"phash-w-{step_idx:02d}" + "0" * 52,
                    preview_hash=f"vhash-w-{step_idx:02d}" + "0" * 52,
                    status="withdrawn",
                    work_ref=ticket,
                    created_at=now - timedelta(minutes=20 - step_idx),
                    expires_at=now + timedelta(hours=1),
                    params={},
                    proposed_effect={"op_id": op},
                )
            )
        backup_params = {
            "backup_encrypted": True,
            "backup_password_secret_ref": "***REDACTED***",
            "fast_backup": None,
            "location": "sftp://10.0.0.10/backups/vcenter-core-01",
            "parts": ["supervisors", "seat"],
        }
        session.add(
            ApprovalRequest(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                principal_sub="personal-agent-1",
                op_id="POST:/appliance/recovery/backup/job",
                connector_id="vmware-rest-9.0",
                target_id=mapped_targets[3].id,
                params_hash="a" * 64,
                preview_hash="b" * 64,
                status="pending",
                work_ref=ticket,
                created_at=now - timedelta(minutes=2, microseconds=969190),
                expires_at=now + timedelta(hours=1),
                params=backup_params,
                proposed_effect={
                    "op_id": "POST:/appliance/recovery/backup/job",
                    "safety_level": "dangerous",
                    "registered_level": "dangerous",
                    "summary": "Initiate backup on vcenter-core-01",
                    "params_echo": backup_params,
                },
            )
        )

        _add_overview_and_approval_rows(session, mapped_targets, now)
        session.add_all(activity_records(_TENANT, now))
        await _add_agent_rows(session, mapped_targets, now)

        made = await create_session(
            session,
            operator_sub="visual-admin",
            tenant_id=_TENANT,
            access_token=access_token,
            refresh_token="made-up-refresh-token",
            lifetime=timedelta(hours=1),
            can_switch_tenant=True,
            tenant_admin=True,
        )
    await record_failed_trace(_TENANT, now)
    return uuid.UUID(str(made.id))


def _add_overview_and_approval_rows(
    session: AsyncSession, targets: list[Target], now: datetime
) -> None:
    """Rows for the Overview page and the four approval pages, with long names."""
    # Not on ``cluster-apps-01``: long paths there also make its topology drawer
    # wider than the page. That is part of the drawer defect its own test locks in.
    for idx in range(24):
        session.add(
            AuditLog(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                operator_sub=f"service-account-nightly-automation-{idx % 3}",
                target_id=targets[1 + idx % 3].id,
                method="DISPATCH",
                path=f"GET:/api/vcenter/namespace-management/software/clusters/{idx}/upgrade",
                status_code=(200, 200, 500, 202, 403)[idx % 5],
                request_id=uuid.uuid4(),
                duration_ms=42,
                occurred_at=now - timedelta(minutes=17 * idx, microseconds=844448),
                payload={},
                event_class=AuditEventClass.OPERATION_EXECUTION,
            )
        )
    levels = ("caution", "safe", "destructive")
    for idx in range(9):
        status = ("pending", "approved", "rejected", "expired")[idx % 4]
        decided = None if status in ("pending", "expired") else now - timedelta(minutes=30 + idx)
        op = f"PATCH:/api/vcenter/namespace-management/clusters/{idx}/workload-networks/primary"
        session.add(
            ApprovalRequest(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                principal_sub="service-account-nightly-automation-0",
                op_id=op,
                connector_id="vmware-rest-9.0",
                target_id=targets[idx % 4].id,
                params_hash=f"{idx:064d}",
                preview_hash=f"{idx + 100:064d}",
                status=status,
                reviewed_by="visual-admin" if decided else None,
                work_ref=f"gh:example/ops#{3000 + idx}",
                created_at=now - timedelta(hours=1, minutes=idx, microseconds=123456),
                decided_at=decided,
                expires_at=now + timedelta(hours=1 if status != "expired" else -1),
                params={},
                proposed_effect={
                    "op_id": op,
                    "safety_level": levels[idx % 3],
                    "summary": "Change the primary workload network of the cluster, and restart "
                    "each control plane node one after the other when the change is saved",
                },
            )
        )
    for idx in range(6):
        session.add(
            RunApproval(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                principal_sub=f"service-account-nightly-automation-{idx}",
                work_ref=f"gh:example/ops#310{idx}",
                entries=[{"connector_id": "vmware-rest-9.0", "op_id": "vm.power.on"}] * (idx + 1),
                reason="Nightly patch of the test cluster",
                requested_at=now - timedelta(hours=idx, microseconds=5),
                expires_at=now + timedelta(hours=8 if idx < 5 else -1),
                approved_at=now if idx == 2 else None,
                approved_by_sub="visual-admin" if idx == 2 else None,
                revoked_at=now if idx == 3 else None,
                ended_at=now if idx == 4 else None,
            )
        )
    for label, provider in (
        ("Platform on-call", "slack"),
        ("Change board of the data centre team, second and third shift", "teams_workflows"),
        ("Night shift", "mattermost"),
    ):
        session.add(
            ApprovalChatopsChannel(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                label=label,
                provider=provider,
                webhook_ciphertext=b"made-up",
                enabled=True,
                created_by_sub="visual-admin",
                created_at=now,
                updated_at=now,
            )
        )
    for name in ("Core network", "Backup jobs"):
        session.add(
            CheckDashboard(id=uuid.uuid4(), tenant_id=_TENANT, name=name, created_by_sub="x")
        )


async def _add_agent_rows(session: AsyncSession, targets: list[Target], now: datetime) -> None:
    """Agents that share a login, a revoked login, two pages of runs, long grants."""
    login = f"agent:{_AGENT}"
    owner = "7d1f4c1e-52a1-4b0e-9d0c-1f6f3f0f8a11"
    for client_id, revoked in ((login, False), ("agent:stopped", True), ("agent:idle", False)):
        session.add(
            AgentPrincipal(
                tenant_id=_TENANT,
                name=client_id.removeprefix("agent:"),
                keycloak_client_id=client_id,
                keycloak_internal_id="made-up-internal-id",
                owner_sub=owner,
                created_by_sub=owner,
                revoked=revoked,
            )
        )
    agents = [
        AgentDefinition(
            id=uuid.uuid4(),
            tenant_id=_TENANT,
            name=name,
            identity_ref="agent:stopped" if name == "stopped" else login,
            model_tier=("standard", "fast", "deep")[idx % 3],
            system_prompt="You review the capacity of every cluster each night.\n" * 6,
            toolset={"operations": ["k8s.*"], "limits": {"calls": 20}},
            turn_budget=25,
            enabled=name != "stopped",
            created_by_sub=owner,
        )
        for idx, name in enumerate(
            (_AGENT, "certificate-watch", "disk-watch", "patch-plan", "backup-report", "stopped")
        )
    ]
    session.add_all(agents)
    await session.flush()
    states = ("succeeded", "running", "failed", "awaiting_approval", "cancelled")
    for idx in range(130):
        started = now - timedelta(minutes=41 * idx + 3, microseconds=844448)
        state = states[idx % 5]
        done = state in ("succeeded", "failed", "cancelled")
        session.add(
            AgentRun(
                id=uuid.uuid4(),
                agent_definition_id=agents[0 if idx % 2 else idx % 5].id,
                tenant_id=_TENANT,
                identity_sub=owner,
                trigger=("direct", "scheduled", "agent-invoked")[idx % 3],
                model_tier="standard",
                provider="anthropic",
                model="claude-sonnet-5-6",
                status=state,
                turns=idx % 25,
                work_ref=f"gh:example/ops#{4000 + idx}" if idx % 3 else None,
                created_at=started,
                started_at=started,
                ended_at=started + timedelta(seconds=47 * (idx % 9 + 1)) if done else None,
            )
        )
    path = "/api/vcenter/namespace-management/software/clusters"
    for idx in range(9):
        session.add(
            AgentPermission(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                principal_sub=login,
                op_pattern=f"PATCH:{path}/{idx}/upgrade" if idx % 2 else f"k8s.{idx}.*",
                target_scope="*" if idx % 3 == 0 else str(targets[(idx - 1) % 4].id),
                verdict=("auto-execute", "needs-approval", "deny")[idx % 3],
                created_by_sub=owner,
                expires_at=None if idx % 4 else now + timedelta(hours=idx - 1),
            )
        )
    session.add(
        AgentPermission(
            id=_ELEVATION,
            tenant_id=_TENANT,
            # Of another login, so the counts on the pages of the agent stay.
            principal_sub="agent:idle",
            op_pattern=f"PATCH:{path}/{{cluster}}/workload-networks/primary/address-ranges",
            target_scope=str(uuid.uuid4()),
            verdict="needs-approval",
            created_by_sub=owner,
            expires_at=now + timedelta(hours=3),
        )
    )
    await _add_run_details(session, agents[0].id, path, now)


async def _add_run_details(
    session: AsyncSession, agent_id: uuid.UUID, path: str, now: datetime
) -> None:
    """A failed run with a long error and saved events, and a run that waits."""
    started = now - timedelta(days=9, microseconds=844448)
    for run_id, state, error in (
        (
            _FAILED_RUN,
            "failed",
            f"PATCH {path}/domain-c1001/upgrade answered 502: "
            + "upstream-connect-error-or-disconnect-before-headers;" * 4,
        ),
        (_WAITING_RUN, "awaiting_approval", None),
    ):
        session.add(
            AgentRun(
                id=run_id,
                agent_definition_id=agent_id,
                tenant_id=_TENANT,
                # A person reads the error and the events only of an own run.
                identity_sub="visual-admin",
                trigger="direct",
                model_tier="standard",
                provider="anthropic",
                model="claude-sonnet-5-6",
                status=state,
                turns=12,
                error=error,
                created_at=started,
                started_at=started,
                ended_at=started + timedelta(minutes=4) if error else None,
            )
        )
    session.add(
        AgentSessionRecord(
            id=_FAILED_RUN,
            tenant_id=_TENANT,
            session_id=str(_FAILED_RUN),
            uploaded_by_sub="visual-admin",
            project="agents",
            app=HOSTED_RUN_APP,
            state="unfinished",
            files={},
            upload_count=0,
            created_at=started,
            last_seen_at=started,
        )
    )
    await session.flush()
    for seq in range(1, 13):
        kind = ("turn", "tool_call", "tool_result")[seq % 3]
        session.add(
            AgentSessionEvent(
                record_id=_FAILED_RUN,
                seq=seq,
                tenant_id=_TENANT,
                kind=kind,
                data={
                    "tool_name": "call_operation",
                    "op_id": f"PATCH:{path}/{seq}/upgrade",
                    "content": "The cluster has 3 control plane nodes and 41 workers. " * 4,
                },
                quarantined=False,
                redactions=0,
                created_at=started + timedelta(seconds=17 * seq, microseconds=5),
            )
        )


@pytest.fixture
def console_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, uuid.UUID]]:
    """Start the production console app against this test's isolated SQLite DB."""

    def reset() -> None:
        get_settings.cache_clear()
        reset_fernet_cache_for_testing()
        clear_discovery_cache()
        clear_jwks_cache()

    for name, value in {
        "KEYCLOAK_ISSUER_URL": ISSUER,
        "KEYCLOAK_AUDIENCE": AUDIENCE,
        "VAULT_ADDR": "https://vault.test",
        "UI_SESSION_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "UI_KEYCLOAK_CLIENT_ID": "meho-web",
        "UI_KEYCLOAK_CLIENT_SECRET": "test-client-secret",
    }.items():
        monkeypatch.setenv(name, value)
    reset()

    key = make_rsa_keypair("visual-hygiene")
    token = mint_token(
        key,
        sub="visual-admin",
        name="Visual Admin",
        email=None,
        tenant_id=str(_TENANT),
        tenant_role="tenant_admin",
        platform_admin=True,
        capabilities=["meho-docs", "meho-docs:site-docs-0", "meho-docs:site-docs-4"],
    )
    session_id = asyncio.run(_seed_realistic_estate(token))

    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        with serve_console(app) as url:
            monkeypatch.setenv("BACKPLANE_URL", url)
            get_settings.cache_clear()
            yield url, session_id
    reset()


@pytest.fixture
def browser(console_env: tuple[str, uuid.UUID]) -> Iterator[Browser]:
    # Depend on console_env so asyncio.run() finishes before Playwright starts its loop.
    del console_env
    with sync_playwright() as pw:
        launched = pw.chromium.launch()
        try:
            yield launched
        finally:
            launched.close()


def _open_at_viewport(
    console: Console,
    path: str,
    width: int,
    height: int,
) -> None:
    console.page.set_viewport_size({"width": width, "height": height})
    console.open(path)
    if not path.endswith("/ui/broadcast"):
        console.page.wait_for_load_state("networkidle")


@pytest.mark.parametrize("theme", _THEMES)
def test_core_pages_visual_hygiene(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    base_url, session_id = console_env
    failures: list[str] = []
    with open_console(browser, base_url, session_id, theme=theme) as console:
        for surface, path in _CORE_PAGES:
            for vp_name, (width, height) in VIEWPORTS.items():
                _open_at_viewport(console, path, width, height)
                capture_snapshot(console.page, f"{surface}_{theme}_{vp_name}")
                defects = audit_page_layout(console.page)
                if defects:
                    joined = "; ".join(str(d) for d in defects)
                    failures.append(f"{surface} ({theme}, {vp_name}): {joined}")
        console.assert_clean()
    assert not failures, "Visual hygiene defects found:\n  - " + "\n  - ".join(failures)


@pytest.mark.parametrize("theme", _THEMES)
def test_approvals_modal_dense_visual_hygiene(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """Open the dense approval review modal (6 withdrawn steps + None/bool params) and audit it."""
    base_url, session_id = console_env
    with open_console(browser, base_url, session_id, theme=theme) as console:
        for vp_name, (width, height) in VIEWPORTS.items():
            _open_at_viewport(console, "/ui/approvals", width, height)
            expect(console.page.locator("main")).to_contain_text(
                "POST:/appliance/recovery/backup/job"
            )
            capture_snapshot(console.page, f"approvals_list_{theme}_{vp_name}")

            # Open the live approval review modal via the Review button.
            console.page.get_by_role("button", name="Review").first.click()
            dialog = console.page.get_by_role("dialog").first
            expect(dialog).to_be_visible()
            expect(dialog).to_contain_text("fast_backup")
            expect(dialog).to_contain_text("6 earlier steps")
            capture_snapshot(console.page, f"approvals_modal_{theme}_{vp_name}")

            # Audit the open dialog strictly with zero exemptions (including timestamps & literals).
            assert_layout_clean(
                console.page,
                surface=f"approvals-modal ({theme}, {vp_name})",
                root="dialog[open]",
            )
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_command_palette_visual_hygiene(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """Open the command palette over a dense page: the first list, then a search with long names."""
    base_url, session_id = console_env
    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        palette = page.locator("#meho-palette")
        for vp_name, (width, height) in VIEWPORTS.items():
            _open_at_viewport(console, "/ui/approvals", width, height)
            page.keyboard.press("ControlOrMeta+k")
            expect(palette).to_contain_text("Waiting approvals")
            for name, text, shown in (
                ("start", "", "Overview"),
                ("found", "cluster", "namespace-management"),
            ):
                palette.get_by_role("combobox").fill(text)
                expect(palette).to_contain_text(shown)
                expect(palette.locator("#meho-palette-status")).not_to_have_text("Searching…")
                capture_snapshot(page, f"palette_{name}_{theme}_{vp_name}")
                assert_layout_clean(
                    page,
                    surface=f"palette-{name} ({theme}, {vp_name})",
                    root="dialog[open]",
                )
            # Requests that differ only at the end of a long operation can be told apart.
            cut = palette.locator('[data-palette-option="approvals"] .truncate').evaluate_all(
                "all => all.filter(e => e.scrollWidth > e.clientWidth).map(e => e.innerText)"
            )
            assert cut == []
            page.keyboard.press("Escape")
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_approvals_list_timestamp_gate(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """Every approval page keeps the layout rules, and shows no raw timestamp."""
    base_url, session_id = console_env
    with open_console(browser, base_url, session_id, theme=theme) as console:
        for surface, path, text in _APPROVAL_PAGES:
            for vp_name, (width, height) in VIEWPORTS.items():
                _open_at_viewport(console, path, width, height)
                expect(console.page.locator("main")).to_contain_text(text)
                capture_snapshot(console.page, f"{surface}_{theme}_{vp_name}")
                assert_layout_clean(console.page, surface=f"{surface} ({theme}, {vp_name})")
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_activity_hub_visual_hygiene(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """The run form (empty, filled in, refused), the detail, the audit drawer, the live feed."""
    base_url, session_id = console_env
    failures: list[str] = []
    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        dialog = page.locator("dialog[open]")
        stream = announcement_stream(_TENANT, datetime.now(UTC))
        page.route(
            "**/ui/broadcast/stream*",
            lambda route: route.fulfill(content_type="text/event-stream", body=stream),
        )

        def check(vp_name: str, name: str, root: str) -> None:
            # A window that still fades in has pale texts. An endless movement
            # (a spinner) has no end to wait for.
            page.evaluate(
                "Promise.allSettled(document.getAnimations()"
                ".filter(a => Number.isFinite(a.effect.getComputedTiming().endTime))"
                ".map(a => a.finished))"
            )
            capture_snapshot(page, f"activity_{name}_{theme}_{vp_name}")
            defects = audit_page_layout(page, root=root)
            low = too_low(page_text(page))
            page.set_viewport_size(dict(zip(("width", "height"), VIEWPORTS[vp_name], strict=True)))
            failures.extend(f"{name} ({theme}, {vp_name}): {d}" for d in [*defects, *low])

        for vp_name, (width, height) in VIEWPORTS.items():
            _open_at_viewport(
                console,
                f"/ui/operations?connector_id={CONNECTOR}&op={quote(RUN_OP, safe='')}",
                width,
                height,
            )
            expect(dialog).to_contain_text("admin_password")
            check(vp_name, "run_form", "dialog[open]")
            dialog.locator("[name='p:/organisation']").fill("example-organisation-with-a-long-name")
            dialog.locator("[name='p:/body/admin_password']").fill(SECRET)
            dialog.locator("[name='p:/body/unlock_code']").fill("48213")
            dialog.locator("[name='p:/body/networks']").fill("front\nback\nstorage\nbackup")
            dialog.locator("[name='p:/body/cpu_count']").fill("many")
            dialog.locator("[name='p:/body/metadata']").scroll_into_view_if_needed()
            check(vp_name, "run_form_filled", "dialog[open]")
            dialog.locator("button[data-action='run']").click()
            expect(dialog).to_contain_text("body.cpu_count: Enter a whole number")
            check(vp_name, "run_form_refused", "dialog[open]")
            dialog.get_by_role("radio", name="JSON").check()
            check(vp_name, "run_json", "dialog[open]")

            _open_at_viewport(console, "/ui/operations", width, height)
            page.evaluate(
                "id => htmx.ajax('GET', `/ui/operations/descriptor/${id}`,"
                " '#operations-drawer-container')",
                str(RUN_OP_ID),
            )
            expect(dialog).to_contain_text("What it is")
            check(vp_name, "detail", "dialog[open]")

            _open_at_viewport(console, f"/ui/audit?op_id={quote(RUN_OP)}", width, height)
            check(vp_name, "timeline", "body")
            page.locator(f"button[hx-get='/ui/audit/show/{FAILED_ROW_ID}']").first.click()
            drawer = page.get_by_role("dialog", name="Audit row detail drawer")
            expect(drawer).to_contain_text("Operation error")
            check(vp_name, "audit_drawer", "#audit-drawer")
            drawer.get_by_role("tab", name="Flight Recorder").click()
            expect(drawer).to_contain_text("Captured")
            check(vp_name, "audit_trace", "#audit-drawer")

            _open_at_viewport(console, "/ui/broadcast", width, height)
            expect(page.locator("#broadcast-feed li")).to_have_count(24)
            check(vp_name, "live_broadcast", "body")
        # The refused form is the one answer with an error status.
        console.problems[:] = [p for p in console.problems if not p.startswith("HTTP 400: ")]
        console.assert_clean()
    assert not failures, "Visual hygiene defects found:\n  - " + "\n  - ".join(failures)


@pytest.mark.parametrize("theme", _THEMES)
def test_agents_hub_visual_hygiene(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """The lists and each tab of an agent keep the layout rules, with long names."""
    base_url, session_id = console_env
    failures: list[str] = []
    with open_console(browser, base_url, session_id, theme=theme) as console:
        for surface, path, text in _AGENT_PAGES:
            for vp_name, (width, height) in VIEWPORTS.items():
                _open_at_viewport(console, path, width, height)
                expect(console.page.locator("main")).to_contain_text(text)
                capture_snapshot(console.page, f"{surface}_{theme}_{vp_name}")
                failures += [
                    f"{surface} ({theme}, {vp_name}): {d}" for d in audit_page_layout(console.page)
                ]
                # A table that scrolls sideways hides its last columns: the buttons.
                hidden = console.page.locator("main .overflow-x-auto").evaluate_all(
                    "boxes => boxes.some(box => box.scrollWidth > box.clientWidth + 1)"
                )
                if hidden:
                    failures.append(f"{surface} ({theme}, {vp_name}): a table hides columns")
        console.assert_clean()
    assert not failures, "Visual hygiene defects found:\n  - " + "\n  - ".join(failures)


@pytest.mark.parametrize("theme", _THEMES)
def test_agents_hub_grant_form_and_run_filter(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """Nobody types a login: the grant form knows it, and the run filter searches."""
    base_url, session_id = console_env
    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        for vp_name, (width, height) in VIEWPORTS.items():
            _open_at_viewport(console, f"/ui/agents/{_AGENT}/grants", width, height)
            page.get_by_role("button", name="New grant").click()
            dialog = page.get_by_role("dialog", name="Create grant").or_(
                page.locator("dialog[open]")
            )
            principal = dialog.get_by_label("Principal", exact=True)
            expect(principal).to_have_value(f"agent:{_AGENT}")
            expect(principal).to_have_attribute("readonly", "")
            dialog.get_by_label("Op pattern").fill(f"vault.{vp_name}.*")
            dialog.get_by_label("Expires at").fill("tomorrow")
            dialog.get_by_role("button", name="Create grant").click()
            # The refused form comes back with the error and with what was typed.
            expect(page.locator("dialog[open] [data-error-for=expires_at]")).to_be_visible()
            expect(dialog.get_by_label("Op pattern")).to_have_value(f"vault.{vp_name}.*")
            capture_snapshot(page, f"agent_grant_form_{theme}_{vp_name}")
            assert_layout_clean(
                page, surface=f"agent-grant-form ({theme}, {vp_name})", root="dialog[open]"
            )
            dialog.get_by_label("Expires at").fill("")
            dialog.get_by_role("button", name="Create grant").click()
            expect(page.locator("[data-live-grant]")).to_have_count(
                9 if vp_name == next(iter(VIEWPORTS)) else 10
            )
            assert page.url.endswith(f"/ui/agents/{_AGENT}/grants")

            _open_at_viewport(console, "/ui/agents/runs", width, height)
            page.get_by_label("Filter by agent").fill("disk")
            page.get_by_role("option", name="disk-watch").click()
            expect(page).to_have_url(re.compile("agent=disk-watch"))
            expect(page.locator("[data-run-id]")).to_have_count(13)
            expect(page.locator("[data-run-id]").first).to_contain_text("disk-watch")

            _open_at_viewport(console, f"/ui/agents/{_AGENT}", width, height)
            page.get_by_role("button", name="Disable").first.click()
            expect(page.locator("#agent-disable-modal")).to_be_visible()
            page.get_by_role("button", name="Cancel").click()
            expect(page.locator("#agent-disable-modal")).to_be_hidden()
        # The browser writes the refused answer (422) into its log.
        console.problems[:] = [p for p in console.problems if "422" not in p]
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_topology_estate_and_drawer_snapshots(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """Render and snapshot Topology Estate, open Node Drawer, and Topology Table."""
    base_url, session_id = console_env
    with open_console(browser, base_url, session_id, theme=theme) as console:
        for vp_name, (width, height) in VIEWPORTS.items():
            _open_at_viewport(console, "/ui/topology/estate", width, height)
            expect(console.page.locator("main")).to_contain_text("cluster-apps-01")
            capture_snapshot(console.page, f"topology_estate_{theme}_{vp_name}")
            # Audit the estate page before opening the drawer (no page overflow or raw literals).
            assert_layout_clean(console.page, surface=f"topology-estate ({theme}, {vp_name})")

            # Open the live #node-drawer for cluster-apps-01 (12 edges + 10 recent ops).
            console.page.get_by_role("button", name="cluster-apps-01").first.click()
            drawer = console.page.locator("aside#node-drawer")
            expect(drawer).to_contain_text("cluster-apps-01")
            expect(drawer).to_contain_text("/mcp/tools/call/call_operation")
            capture_snapshot(console.page, f"topology_drawer_{theme}_{vp_name}")

            _open_at_viewport(console, "/ui/topology?view=table", width, height)
            expect(console.page.locator("main")).to_contain_text("cluster-apps-01")
            capture_snapshot(console.page, f"topology_table_{theme}_{vp_name}")
        console.assert_clean()


def test_topology_table_layout_gate(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
) -> None:
    """Strict layout gate on /ui/topology?view=table (dark & light, laptop & desktop)."""
    base_url, session_id = console_env
    for theme in _THEMES:
        with open_console(browser, base_url, session_id, theme=theme) as console:
            for vp_name, (width, height) in VIEWPORTS.items():
                _open_at_viewport(console, "/ui/topology?view=table", width, height)
                assert_layout_clean(console.page, surface=f"topology-table ({theme}, {vp_name})")
            console.assert_clean()


def test_topology_drawer_layout_gate(
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
) -> None:
    """Strict layout gate on an open #node-drawer (dark & light, laptop & desktop)."""
    base_url, session_id = console_env
    for theme in _THEMES:
        with open_console(browser, base_url, session_id, theme=theme) as console:
            for vp_name, (width, height) in VIEWPORTS.items():
                _open_at_viewport(console, "/ui/topology/estate", width, height)
                console.page.get_by_role("button", name="cluster-apps-01").first.click()
                drawer = console.page.locator("aside#node-drawer")
                expect(drawer).to_contain_text("/mcp/tools/call/call_operation")
                assert_layout_clean(console.page, surface=f"topology-drawer ({theme}, {vp_name})")
            console.assert_clean()


@pytest.fixture
def automation_rows(console_env: tuple[str, uuid.UUID]) -> None:
    """Many Sensors, dashboards, runbooks, schedules and event sources."""
    del console_env

    async def seed() -> None:
        now = datetime.now(UTC)
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(first_rows(_TENANT, "Site", now))
            await session.flush()
            session.add_all(other_rows(_TENANT, "site", now))

    asyncio.run(seed())


@pytest.mark.parametrize("theme", _THEMES)
def test_automation_pages_visual_hygiene(
    automation_rows: None,
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """Each tab and view of the workspace keeps the layout rules on dense data."""
    base_url, session_id = console_env
    with open_console(browser, base_url, session_id, theme=theme) as console:
        for surface, path, text in _AUTOMATION_PAGES:
            for vp_name, (width, height) in VIEWPORTS.items():
                _open_at_viewport(console, path, width, height)
                expect(console.page.locator("main")).to_contain_text(text)
                if "?" in path:
                    console.page.locator("#sensors").evaluate("e => e.scrollIntoView()")
                capture_snapshot(console.page, f"automation_{surface}_{theme}_{vp_name}")
                assert_layout_clean(console.page, surface=f"{surface} ({theme}, {vp_name})")
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_schedule_builder_visual_hygiene(
    automation_rows: None,
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """Every part of the create dialog fits, also with the options open and after a mistake."""
    base_url, session_id = console_env
    # What the person picks -> a text that the dialog shows when it is up to date.
    parts = {
        "Minutes": "Every 15 minutes",
        "Hours": "Every hour at :00",
        "Weekly": "Every Monday at 09:00",
        "Monthly": "On day 1 of the month",
        "Cron": "Enter 5 fields",
        "Once": "Enter the time in your own time zone",
        "When something happens": "Leave it empty for any sensor",
    }
    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        for vp_name, (width, height) in VIEWPORTS.items():
            _open_at_viewport(console, "/ui/scheduler", width, height)
            page.get_by_role("button", name="New schedule or trigger").click()
            dialog = page.get_by_role("dialog")
            expect(dialog.locator("[data-cron-valid=true]")).to_be_visible()
            for part, text in parts.items():
                dialog.get_by_text(part, exact=True).click()
                expect(dialog.get_by_text(text)).to_be_visible()
                name = part.split()[0].lower()
                capture_snapshot(page, f"automation_create_{name}_{theme}_{vp_name}")
                assert_layout_clean(
                    page, surface=f"create {part} ({theme}, {vp_name})", root="dialog[open]"
                )
            dialog.get_by_text("More options").click()
            dialog.get_by_role("button", name="Create", exact=True).click()
            expect(dialog.get_by_role("alert")).to_be_visible()
            page.wait_for_load_state("networkidle")
            # "When something happens" is still picked, so the schedule stays hidden.
            expect(dialog.locator("#scheduler-cadence")).to_be_hidden()
            capture_snapshot(page, f"automation_create_mistake_{theme}_{vp_name}")
            assert_layout_clean(
                page, surface=f"create mistake ({theme}, {vp_name})", root="dialog[open]"
            )
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_automation_warnings_visual_hygiene(
    automation_rows: None,
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    theme: str,
) -> None:
    """The health page of a tenant with too many rows, and the dialog that cancels a trigger."""
    monkeypatch.setattr(health, "_MAX_SENSORS", 12)
    monkeypatch.setattr(health, "_MAX_DASHBOARDS", 3)
    base_url, session_id = console_env
    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        for vp_name, (width, height) in VIEWPORTS.items():
            _open_at_viewport(console, "/ui/checks", width, height)
            expect(page.get_by_text("more sensors than this page reads")).to_be_visible()
            expect(page.get_by_text("more dashboards than this page reads")).to_be_visible()
            capture_snapshot(page, f"automation_health_truncated_{theme}_{vp_name}")
            assert_layout_clean(page, surface=f"health truncated ({theme}, {vp_name})")

            _open_at_viewport(console, "/ui/scheduler", width, height)
            page.get_by_role("button", name="Cancel").first.click()
            dialog = page.get_by_role("dialog")
            expect(dialog.get_by_text("This is permanent.")).to_be_visible()
            capture_snapshot(page, f"automation_cancel_{theme}_{vp_name}")
            assert_layout_clean(
                page, surface=f"cancel trigger ({theme}, {vp_name})", root="dialog[open]"
            )
            dialog.get_by_role("button", name="Keep trigger").click()
            expect(dialog).to_be_hidden()
        console.assert_clean()


@pytest.fixture
def knowledge_settings_rows(
    console_env: tuple[str, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many articles, memories, conventions, collections and applied settings files."""
    del console_env
    package = ConnectorPackage(
        name="example-connectors-for-the-northern-region",
        version="1.24.0",
        wheel_digest="sha256:" + "9f" * 32,
        folders=["example_hypervisor", "example_network_edge", "example_backup"],
    )
    monkeypatch.setattr("meho_backplane.version.installed_connector_packages", lambda: (package,))
    monkeypatch.setenv("GIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    monkeypatch.setenv("BUILD_DATE", "2026-12-28T07:30:00Z")
    fake_operations(monkeypatch)

    async def seed() -> None:
        first, second = rows(_TENANT, "site", datetime.now(UTC))
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(first)
            await session.flush()
            session.add_all(second)

    asyncio.run(seed())


@pytest.mark.parametrize("theme", _THEMES)
@pytest.mark.parametrize(
    ("hub", "pages"),
    [("knowledge", _KNOWLEDGE_PAGES), ("settings", _SETTINGS_PAGES)],
    ids=["knowledge", "settings"],
)
def test_knowledge_and_settings_pages_visual_hygiene(
    knowledge_settings_rows: None,
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    hub: str,
    pages: tuple[tuple[str, str, str], ...],
    theme: str,
) -> None:
    """Each tab and view of the two workspaces keeps the layout rules on dense data."""
    base_url, session_id = console_env
    with open_console(browser, base_url, session_id, theme=theme) as console:
        for surface, path, text in pages:
            for vp_name, (width, height) in VIEWPORTS.items():
                _open_at_viewport(console, path, width, height)
                expect(console.page.locator("main")).to_contain_text(text)
                capture_snapshot(console.page, f"{hub}_{surface}_{theme}_{vp_name}")
                assert_layout_clean(console.page, surface=f"{surface} ({theme}, {vp_name})")
            low = too_low(page_text(console.page))
            assert not low, f"{surface} ({theme}): {low}"
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_knowledge_windows_visual_hygiene(
    knowledge_settings_rows: None,
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """The windows of the workspace, and what the page adds after a click."""
    base_url, session_id = console_env
    windows = (
        ("new_article", "/ui/kb", "New entry"),
        ("new_memory", "/ui/memory", "New memory"),
        ("new_convention", "/ui/conventions", "New convention"),
        ("new_collection", "/ui/corpus/collections", "Register collection"),
    )
    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        for vp_name, (width, height) in VIEWPORTS.items():
            for surface, path, button in windows:
                _open_at_viewport(console, path, width, height)
                page.get_by_role("button", name=button).click()
                expect(page.locator("dialog[open]")).to_be_visible()
                page.wait_for_load_state("networkidle")
                capture_snapshot(page, f"knowledge_{surface}_{theme}_{vp_name}")
                assert_layout_clean(
                    page, surface=f"{surface} ({theme}, {vp_name})", root="dialog[open]"
                )
            _open_at_viewport(console, "/ui/kb/site-vcenter-certificate-renewal-1", width, height)
            page.get_by_role("button", name="Show history").click()
            expect(page.locator("#kb-history-panel")).to_contain_text("Revision 1")
            page.locator("#kb-history").evaluate("e => e.scrollIntoView()")
            capture_snapshot(page, f"knowledge_article_history_{theme}_{vp_name}")
            assert_layout_clean(page, surface=f"article history ({theme}, {vp_name})")

            _open_at_viewport(console, "/ui/kb/upload", width, height)
            page.locator("#kb-file-input").set_input_files(
                {"name": f"{'alongname' * 25}.md", "mimeType": "text/markdown", "buffer": b"# A"}
            )
            expect(page.locator("#kb-single-upload-form")).to_be_visible()
            capture_snapshot(page, f"knowledge_upload_chosen_{theme}_{vp_name}")
            assert_layout_clean(page, surface=f"upload chosen ({theme}, {vp_name})")
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_settings_windows_visual_hygiene(
    knowledge_settings_rows: None,
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """A client beside the list, the windows that change something, and Vault answers."""
    base_url, session_id = console_env
    windows = (
        ("new_user", "/ui/keycloak/users", "Create user"),
        ("reset_password", "/ui/keycloak/users", "Reset password"),
        ("new_scope", "/ui/keycloak", "New client scope"),
        ("vault_write", "/ui/vault", "Write secret"),
        ("vault_delete", "/ui/vault", "Delete versions"),
        ("revoke_others", "/ui/account", "Revoke all other sessions"),
    )
    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        for vp_name, (width, height) in VIEWPORTS.items():
            for surface, path, button in windows:
                _open_at_viewport(console, path, width, height)
                page.get_by_role("button", name=button).first.click()
                expect(page.locator("dialog[open]")).to_be_visible()
                page.wait_for_load_state("networkidle")
                capture_snapshot(page, f"settings_{surface}_{theme}_{vp_name}")
                assert_layout_clean(
                    page, surface=f"{surface} ({theme}, {vp_name})", root="dialog[open]"
                )
            _open_at_viewport(console, "/ui/keycloak", width, height)
            page.locator("[data-client-detail-link]").nth(1).click()
            expect(page.locator("#keycloak-client")).to_be_visible()
            page.locator("[data-keycloak-clients]").evaluate("e => e.scrollIntoView()")
            capture_snapshot(page, f"settings_client_{theme}_{vp_name}")
            assert_layout_clean(
                page, surface=f"client ({theme}, {vp_name})", max_drawer_height_ratio=1.0
            )
            _open_at_viewport(console, "/ui/vault", width, height)
            page.get_by_role("button", name="List keys").click()
            expect(page.locator("#vault-keys-region")).to_contain_text("system-3")
            page.get_by_role("button", name="Versions", exact=True).click()
            expect(page.locator("[data-vault-version-row]")).to_have_count(11)
            capture_snapshot(page, f"settings_vault_answers_{theme}_{vp_name}", full_page=True)
            assert_layout_clean(page, surface=f"vault answers ({theme}, {vp_name})")
        console.assert_clean()


@pytest.mark.parametrize("theme", _THEMES)
def test_settings_rights_and_move_windows_visual_hygiene(
    knowledge_settings_rows: None,
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """The windows that change rights or move a secret, with long names in each field."""
    base_url, session_id = console_env
    long_name = "operator-for-backup-and-storage-of-the-northern-region"
    reference = f"vault:secret/teams/northern-region/{long_name}/database/production#password"

    def assign_roles(page: Page) -> None:
        page.get_by_role("button", name="Assign roles").first.click()
        for number in range(4):
            if number:
                page.get_by_role("button", name="Add another role").click()
            page.get_by_label("Realm role name to grant").nth(number).fill(f"{long_name}-{number}")

    def add_mapper(page: Page) -> None:
        page.locator("[data-client-detail-link]").nth(1).click()
        page.get_by_role("button", name="Add protocol mapper").click()
        page.get_by_label("Protocol mapper name").fill(long_name)
        page.get_by_label("Protocol mapper type").fill("oidc-usermodel-attribute-mapper")
        page.get_by_label("Advanced ProtocolMapperRepresentation JSON").fill(
            '{"config": {"claim.name": "tenant_id", "user.attribute": "tenant_id"}}\n' * 6
        )

    def move_secret(page: Page) -> None:
        page.get_by_role("button", name="Move secret").click()
        page.get_by_label("Source reference").fill(reference)
        page.get_by_label("Destination reference").fill(reference)
        page.get_by_label("Reason", exact=True).fill("The old store closes. " * 9)

    windows = (
        ("assign_roles", "/ui/keycloak/users", assign_roles, "submit"),
        ("add_mapper", "/ui/keycloak", add_mapper, "create"),
        ("move_secret", "/ui/vault", move_secret, "vault-move"),
    )
    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        for vp_name, (width, height) in VIEWPORTS.items():
            for surface, path, fill, action in windows:
                _open_at_viewport(console, path, width, height)
                fill(page)
                dialog = page.locator("dialog[open]")
                expect(dialog).to_be_visible()
                page.wait_for_load_state("networkidle")
                # A window higher than the page scrolls: look at both ends.
                for end in ("top", "end"):
                    dialog.locator(".modal-box").evaluate(
                        "(e, end) => { e.scrollTop = end === 'top' ? 0 : e.scrollHeight }", end
                    )
                    capture_snapshot(page, f"settings_{surface}_{end}_{theme}_{vp_name}")
                    assert_layout_clean(
                        page, surface=f"{surface} {end} ({theme}, {vp_name})", root="dialog[open]"
                    )
                expect(dialog.locator(f"button[data-action='{action}']")).to_be_in_viewport(ratio=1)
        console.assert_clean()


@pytest.fixture
def operation_rows(console_env: tuple[str, uuid.UUID]) -> None:
    """Imported operations at each risk level, and a connector with no operations."""
    del console_env
    register_connectors()

    async def seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            first = groups_and_target(_TENANT)
            session.add_all(first)
            await session.flush()
            session.add_all(operations(first))

    asyncio.run(seed())


@pytest.mark.parametrize("theme", _THEMES)
def test_operation_lists_visual_hygiene(
    operation_rows: None,
    browser: Browser,
    console_env: tuple[str, uuid.UUID],
    theme: str,
) -> None:
    """Search hits, the import hint and the target's operations, with long ids and all levels."""
    base_url, session_id = console_env
    levels = {"safe", "caution", "dangerous", "destructive"}

    def check_badges(page: Page, scope: str) -> None:
        badges = page.locator(f"{scope} .badge[title]:visible")
        assert levels <= set(badges.all_inner_texts())
        cut = badges.evaluate_all(
            """els => els.filter(e => {
              const row = e.closest("li"), b = e.getBoundingClientRect();
              return row && b.right > row.getBoundingClientRect().right;
            }).length"""
        )
        assert cut == 0
        for level in ("dangerous", "destructive"):
            shown = page.locator(f"{scope} .badge", has_text=level).first
            expect(shown).to_have_class(re.compile("badge-error"))

    with open_console(browser, base_url, session_id, theme=theme) as console:
        page = console.page
        for vp_name, (width, height) in VIEWPORTS.items():
            for surface, connector_id in (
                ("search_hits", WITH_OPERATIONS),
                ("import_hint", WITHOUT_OPERATIONS),
            ):
                _open_at_viewport(console, "/ui/operations", width, height)
                page.evaluate(
                    """id => htmx.ajax(
                      "GET", "/ui/operations/search?q=items&connector_id=" + id,
                      {target: "#operations-results", swap: "innerHTML"})""",
                    connector_id,
                )
                if surface == "search_hits":
                    expect(page.locator("#operations-results li").first).to_be_visible()
                    check_badges(page, "#operations-results")
                else:
                    expect(page.locator("[data-import-hint]")).to_be_visible()
                capture_snapshot(page, f"operations_{surface}_{theme}_{vp_name}")
                assert_layout_clean(page, surface=f"{surface} ({theme}, {vp_name})")
            _open_at_viewport(console, f"/ui/connectors/target/{TARGET}", width, height)
            matrix = page.locator("#ops-matrix-card")
            matrix.locator("details").evaluate_all("els => els.forEach(e => { e.open = true })")
            matrix.evaluate("e => e.scrollIntoView()")
            check_badges(page, "#ops-matrix-card")
            capture_snapshot(page, f"operations_target_list_{theme}_{vp_name}")
            assert_layout_clean(page, surface=f"target operations ({theme}, {vp_name})")
        console.assert_clean()
