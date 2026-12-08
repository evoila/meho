# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A preview with ``reveal_secret: true`` on the Operations page of the web console.

The page sends the call that may return secret values, so its preview of
that call is not refused: it shows the request as before. The same preview
over REST, with a token, gets the refusal of the call
(``tests/test_reveal_preview_same_refusal.py``).
"""

from __future__ import annotations

from meho_backplane.auth.operator import TenantRole
from meho_backplane.operations.reveal_console_only import REVEAL_RULE_TEXT
from tests.test_ui_operations import (
    _OP_OPERATOR,
    _TENANT_A,
    _bff_env,  # noqa: F401 -- autouse fixture: pins the BFF env for these tests
    _client_with_role_and_csrf,
    _count_audit_rows,
    _csrf_headers,
    _register_recording_gh_connector,
    _seed_gh_target,
    _seed_ingested_op,
    _seed_tenant,
)

_FORM = {
    "connector_id": "gh-rest-3",
    "op_id": "POST:/repos/{owner}/{repo}/issues",
    "target": "gh-prod",
}


def test_operations_ui_preview_with_reveal_secret_shows_the_request() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _register_recording_gh_connector()
    _seed_ingested_op(tenant_id=None)
    _seed_gh_target(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role_and_csrf(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    audit_before = _count_audit_rows()
    with mock:
        response = client.post(
            "/ui/operations/preview",
            headers=_csrf_headers(csrf),
            data={
                **_FORM,
                "params": (
                    '{"owner": "evoila", "repo": "meho", "body": {"title": "ok"}, '
                    '"reveal_secret": true}'
                ),
            },
        )

    assert response.status_code == 200, response.text
    assert 'data-preview-status="ok"' in response.text
    assert "/repos/evoila/meho/issues" in response.text
    assert "reveal_console_only" not in response.text
    assert REVEAL_RULE_TEXT not in response.text
    # The flag is a control of the call, not a part of the request.
    assert "reveal_secret" not in response.text
    assert _count_audit_rows() == audit_before
