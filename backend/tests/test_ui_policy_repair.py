# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An Admin repairs the tenant's stored policy with the file form of the policy page.

* Preview, ask and approve replace every stored value that is no policy.
* The preview says that it cannot tell everything the file loosens.
* Nothing is asked when the stored value changed after the preview.
* An Operator gets 403, and no page, log line or table holds the stored value.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.policy.document import canonical_sha256
from meho_backplane.ui.routes.policy.preview_form import STALE
from tests import _install_limits_helpers as h
from tests._policy_repair_helpers import (
    PARTS,
    REPAIR,
    REPAIRED,
    SECRET,
    SHAPES,
    store,
    stored,
    tables_with_the_secret,
)
from tests.test_ui_connectors_registry_review import (  # noqa: F401 -- the autouse fixture applies by import
    _OP_OPERATOR,
    _TENANT_A,
    _bff_env,
    _edit_headers,
    _seed_tenant,
)
from tests.test_ui_policy_editor import _approval_requests, _hidden, _run, _upload
from tests.test_ui_policy_loosening import _import
from tests.test_ui_policy_page import _signed_in

_PREVIEW = "/ui/policy/file/preview"


@pytest.fixture(autouse=True)
def _tenant() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    embedding = AsyncMock(dimension=384)
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.return_value = [[0.25] * 384]
    _run(h.setup_ops(embedding))


@pytest.mark.parametrize(
    "damaged",
    [*SHAPES.values(), PARTS["unknown part"][0], PARTS["agents rule"][0]],
    ids=[*SHAPES, "unknown part", "agents rule"],
)
def test_an_admin_repairs_the_policy_of_the_tenant(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, damaged: Any
) -> None:
    _run(store(_TENANT_A, damaged))
    caplog.set_level(logging.DEBUG)
    with (
        _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf),
        capture_logs() as logs,
    ):
        page = client.get("/ui/policy")
        preview = client.post(_PREVIEW, headers=_edit_headers(csrf), **_upload(REPAIR))
        assert preview.status_code == 200, preview.text
        assert 'data-policy-loosens="stored_rules_not_readable"' in preview.text
        assert "data-policy-loosens-nothing" not in preview.text
        assert "data-policy-file-warning" in preview.text
        fields = _hidden(preview.text)
        assert fields["based_on"] == canonical_sha256(damaged)
        asked = _import(client, csrf, fields)
        assert "data-policy-file-requested" in asked, asked
        (request,) = _approval_requests()
        window = client.get(f"/ui/approvals/{request.id}")
        assert "stored_rules_not_readable" in window.text
        assert _run(stored(_TENANT_A)) == damaged
        approved = client.post(
            f"/ui/approvals/{request.id}/approve",
            headers=_edit_headers(csrf),
            data={"reason": "checked"},
        )
        after = client.get("/ui/policy")
    assert approved.status_code == 200, approved.text
    assert _run(stored(_TENANT_A)) == REPAIRED
    assert "data-policy-tenant-edit-error" in page.text
    assert "data-policy-tenant-edit-error" not in after.text
    pages = (page, preview, window, approved, after)
    assert SECRET not in "".join((*(p.text for p in pages), asked, repr(logs), caplog.text))
    assert _run(tables_with_the_secret()) == set()


@pytest.mark.parametrize("now", [None, True, [SECRET], {}], ids=["null", "true", "list", "empty"])
def test_nothing_is_asked_when_the_damaged_value_changed_after_the_preview(
    monkeypatch: pytest.MonkeyPatch, now: Any
) -> None:
    _run(store(_TENANT_A, SECRET))
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        preview = client.post(_PREVIEW, headers=_edit_headers(csrf), **_upload(REPAIR))
        _run(store(_TENANT_A, now))
        asked = _import(client, csrf, _hidden(preview.text))
    assert STALE in asked, asked
    assert SECRET not in asked
    assert _approval_requests() == []
    assert _run(stored(_TENANT_A)) == now


@pytest.mark.parametrize("damaged", SHAPES.values(), ids=list(SHAPES))
def test_an_operator_may_not_repair(monkeypatch: pytest.MonkeyPatch, damaged: Any) -> None:
    _run(store(_TENANT_A, damaged))
    with _signed_in(monkeypatch, TenantRole.OPERATOR, sub=_OP_OPERATOR) as (client, csrf):
        answers = [
            client.post(path, headers=_edit_headers(csrf), **_upload(REPAIR))
            for path in (_PREVIEW, "/ui/policy/file/import")
        ]
    for answer in answers:
        assert answer.status_code == 403, answer.text
        assert SECRET not in answer.text
    assert _approval_requests() == []
    assert _run(stored(_TENANT_A)) == damaged
