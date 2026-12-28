# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""UX regression tests for approval modal and bell panel chain-block display.

Guards against noisy change tickets (for example 17 withdrawn earlier steps
across 3 operations) turning the approval review modal into an overflowing
wall of repeated warning paragraphs, and checks soft-alert styling plus
human-readable formatting of ``None``, booleans, timestamps, and release IDs.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from meho_backplane.operations.approval_chain_blocks import (
    ChainBlock,
    ChainBlockReason,
)
from meho_backplane.ui.references import subject_ref
from meho_backplane.ui.routes.approvals.display import (
    format_release_label,
    format_utc_timestamp,
    group_chain_blocks,
)
from meho_backplane.ui.routes.approvals.render import (
    RESULT_STATE_PILL,
    STATUS_PILL_CLASS,
    _project_chain_keys,
)
from meho_backplane.ui.templating import get_templates


def _render_modal(
    *,
    blocks: list[ChainBlock],
    safety_level: str = "dangerous",
    params_echo: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    release_id: str | None = None,
) -> str:
    created = created_at or datetime(2026, 12, 28, 12, 59, 57, 969190, tzinfo=UTC)
    chain_keys = _project_chain_keys(None, blocks)
    req: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "op_id": "POST:/appliance/recovery/backup/job",
        "connector_id": "vmware-rest-9.0",
        "principal_sub": "requester-sub",
        "principal_act": None,
        "requester": subject_ref("requester-sub", "Alex Operator"),
        "reviewer": None,
        "operation": None,
        "work_ref": "gh:example/ops#2165",
        "work_ref_info": None,
        "people_behind": None,
        "people_behind_line": None,
        "proposed_effect": {
            "safety_level": safety_level,
            "op_class": "write",
            "params_echo": params_echo
            if params_echo is not None
            else {
                "backup_encrypted": True,
                "fast_backup": None,
                "dry_run": False,
                "location": "sftp://198.51.100.10/backup",
            },
        },
        "reveal_secret": False,
        "calls_again": False,
        "status": "pending",
        "reviewed_by": None,
        "created_at": created.isoformat(),
        "created_at_display": format_utc_timestamp(created),
        "decided_at": None,
        "expires_at": None,
        "withdrawn_at": None,
        "withdraw_reason": None,
        "delegation": None,
        "result_state": None,
        "outcome": None,
        "expired_reason": None,
        "expired_message": None,
        "release_id": release_id,
        "release_label": format_release_label(release_id),
        "rights_change": False,
        "rights_change_line": None,
        "platform_admin_reason": None,
        "level_raised": None,
        "who_can_approve": "An Admin or a Platform Admin.",
        "policy_rule": None,
        "policy_version": None,
        "target_id": None,
        "target_name": None,
        "run_started_at": None,
        "outcome_unknown": None,
        "outcome_check": None,
        "caller_line": None,
        **chain_keys,
    }
    reviewer_context = SimpleNamespace(
        summary=None,
        subject=None,
        target_name="vcenter-01",
        target_product="vmware",
        target_version=None,
        parent_composite_op_id=None,
        work_ref="gh:example/ops#2165",
        run_id=None,
    )
    approve_right = SimpleNamespace(
        allowed=True,
        reason="ok",
        message="You may approve this change.",
        self_approval=False,
    )
    template = get_templates().get_template("approvals/_modal.html")
    return template.render(
        request=req,
        reviewer_context=reviewer_context,
        operator_sub="approver-sub",
        self_approval_blocked=False,
        self_approval_error=None,
        approve_blocked=False,
        approve_cannot_run=None,
        approve_right=approve_right,
        approve_needs_sign_in=False,
        fresh_sign_in_error=None,
        sign_in_url="",
        approve_with_touch=False,
        inline_touch=False,
        card_hash="",
        touch_required=False,
        status_pill_class=STATUS_PILL_CLASS,
        result_state_pill=RESULT_STATE_PILL,
        error_status=None,
        error_message=None,
        error_hint=None,
        reason="",
        csrf_token="test-csrf",
    )


def _render_panel(blocks: list[ChainBlock]) -> str:
    chain_keys = _project_chain_keys(None, blocks)
    req = {
        "id": str(uuid.uuid4()),
        "op_id": "POST:/appliance/recovery/backup/job",
        "connector_id": "vmware-rest-9.0",
        "requester": subject_ref("requester-sub", "Alex Operator"),
        "caller_line": None,
        "people_behind_line": None,
        **chain_keys,
    }
    template = get_templates().get_template("approvals/_panel.html")
    return template.render(requests=[req], total_count=1)


def test_group_chain_blocks_collapses_identical_repeats_in_oldest_first_order() -> None:
    blocks = [
        ChainBlock(uuid.uuid4(), "POST:/pbm/retrieve", ChainBlockReason.WITHDRAWN),
        *[
            ChainBlock(uuid.uuid4(), "GET:/backup/parts", ChainBlockReason.WITHDRAWN)
            for _ in range(8)
        ],
        *[
            ChainBlock(uuid.uuid4(), "GET:/backup/schedules", ChainBlockReason.WITHDRAWN)
            for _ in range(8)
        ],
    ]
    groups = group_chain_blocks(blocks)
    assert [(g["op_id"], g["reason"], g["count"]) for g in groups] == [
        ("POST:/pbm/retrieve", "withdrawn", 1),
        ("GET:/backup/parts", "withdrawn", 8),
        ("GET:/backup/schedules", "withdrawn", 8),
    ]


def test_group_chain_blocks_keeps_distinct_reasons_and_waits_for_separate() -> None:
    w1, w2 = uuid.uuid4(), uuid.uuid4()
    blocks = [
        ChainBlock(uuid.uuid4(), "op.write", ChainBlockReason.WITHDRAWN),
        ChainBlock(uuid.uuid4(), "op.write", ChainBlockReason.REJECTED),
        ChainBlock(uuid.uuid4(), "op.write", ChainBlockReason.WAITS_FOR_APPROVAL, waits_for=w1),
        ChainBlock(uuid.uuid4(), "op.write", ChainBlockReason.WAITS_FOR_APPROVAL, waits_for=w2),
        ChainBlock(uuid.uuid4(), "op.write", ChainBlockReason.WAITS_FOR_APPROVAL, waits_for=w1),
    ]
    groups = group_chain_blocks(blocks)
    assert [(g["reason"], g["waits_for"], g["count"]) for g in groups] == [
        ("withdrawn", None, 1),
        ("rejected", None, 1),
        ("waits_for_approval", str(w1), 2),
        ("waits_for_approval", str(w2), 1),
    ]
    assert group_chain_blocks([]) == []


def test_modal_collapses_17_repeated_withdrawn_steps_into_one_summary_and_details() -> None:
    blocks = [
        ChainBlock(uuid.uuid4(), "POST:/pbm/retrieve", ChainBlockReason.WITHDRAWN),
        *[
            ChainBlock(uuid.uuid4(), "GET:/backup/parts", ChainBlockReason.WITHDRAWN)
            for _ in range(8)
        ],
        *[
            ChainBlock(uuid.uuid4(), "GET:/backup/schedules", ChainBlockReason.WITHDRAWN)
            for _ in range(8)
        ],
    ]
    html = _render_modal(blocks=blocks, safety_level="dangerous")

    # Soft error banner keeps alert-error contract while avoiding blinding solid coral.
    assert "alert-soft" in html
    assert "alert-error" in html

    # Consequence sentence appears ONCE, not 17 times.
    assert html.count("approving now runs this step without") == 1
    assert 'data-approval-chain-blocked-summary="17"' in html
    assert "17 earlier steps of this change ticket" in html
    assert "(3 operations)" in html

    # Collapsed inside <details> with bounded scroll and grouped count badges.
    assert "data-approval-chain-blocked-details" in html
    assert "Show 3 affected operations (17 earlier steps)" in html
    assert html.count('data-approval-chain-blocked="withdrawn"') == 3
    assert "&times;8" in html
    # Sticky confirm bar also summarizes into a single paragraph, never 17 repeats.
    assert html.count('data-approval-confirm="blocked-step"') == 1


def test_modal_shows_inline_compact_list_for_two_distinct_ops_without_details() -> None:
    blocks = [
        ChainBlock(uuid.uuid4(), "GET:/backup/parts", ChainBlockReason.WITHDRAWN),
        ChainBlock(uuid.uuid4(), "GET:/backup/parts", ChainBlockReason.WITHDRAWN),
        ChainBlock(uuid.uuid4(), "POST:/backup/prep", ChainBlockReason.FAILED),
    ]
    html = _render_modal(blocks=blocks)

    assert 'data-approval-chain-blocked-summary="3"' in html
    assert "need a check" in html
    assert "data-approval-chain-blocked-details" not in html
    assert "data-approval-chain-blocked-list" in html
    assert html.count("approving now runs this step without") == 1
    assert "&times;2" in html


def test_modal_single_blocked_step_preserves_direct_sentence_contract() -> None:
    blocks = [ChainBlock(uuid.uuid4(), "op.first", ChainBlockReason.REJECTED)]
    html = _render_modal(blocks=blocks)

    assert 'data-approval-chain-blocked="rejected"' in html
    assert "data-approval-chain-blocked-summary" not in html
    assert "An earlier step of this change ticket, op.first, was rejected, so it never ran." in html
    assert "If this step needs it, approving now runs this step without it." in html


def test_modal_formats_none_booleans_timestamp_and_short_release_id() -> None:
    full_sha = "a" * 40
    release = f"{full_sha} (chart 0.1.20261228-aaaaaaa) (packages 1234567890ab)"
    html = _render_modal(
        blocks=[],
        params_echo={
            "backup_encrypted": True,
            "dry_run": False,
            "fast_backup": None,
            "location": "sftp://198.51.100.10/backup",
        },
        created_at=datetime(2026, 12, 28, 12, 59, 57, 969190, tzinfo=UTC),
        release_id=release,
    )

    # Clean table scalar formatting (no raw Python "None" / "True" / "False").
    assert ">None<" not in html
    assert "&mdash;" in html
    assert "true" in html
    assert "false" in html

    # Clean UTC seconds timestamp displayed, full ISO preserved on datetime & title.
    assert "2026-12-28 12:59:57 UTC" in html
    assert 'datetime="2026-12-28T12:59:57.969190+00:00"' in html

    # Shortened 12-char SHA displayed, full 40-char release_id preserved in title.
    assert f"{full_sha[:12]} (chart 0.1.20261228-aaaaaaa)" in html
    assert f'title="{release}"' in html


def test_panel_summarizes_repeated_blocked_steps_into_one_line() -> None:
    blocks = [
        *[
            ChainBlock(uuid.uuid4(), "GET:/backup/parts", ChainBlockReason.WITHDRAWN)
            for _ in range(8)
        ],
        *[
            ChainBlock(uuid.uuid4(), "GET:/backup/schedules", ChainBlockReason.WITHDRAWN)
            for _ in range(8)
        ],
    ]
    html = _render_panel(blocks)
    assert html.count("data-approval-chain-blocked=") == 1
    assert "16 earlier steps across" in html
    assert "2 operations" in html


def test_display_format_helpers_handle_edge_inputs() -> None:
    assert format_release_label(None) is None
    assert format_release_label("") is None
    assert format_release_label("v0.53.0 (chart 0.53.0)") == "v0.53.0 (chart 0.53.0)"
    assert format_release_label("b" * 40) == "b" * 12

    assert format_utc_timestamp(None) is None
    assert (
        format_utc_timestamp(datetime(2026, 12, 28, 12, 0, 5, 123456)) == "2026-12-28 12:00:05 UTC"
    )
    plus_two = timezone(timedelta(hours=2))
    assert (
        format_utc_timestamp(datetime(2026, 12, 28, 14, 0, 5, tzinfo=plus_two))
        == "2026-12-28 12:00:05 UTC"
    )
