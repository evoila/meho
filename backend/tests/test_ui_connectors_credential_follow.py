# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests of the credential card while its write waits for approval.

After a submit waits for approval, the card asks the server every few seconds
(``GET /ui/connectors/target/{name}/credential?approval=<id>&seen=<state>``). The
server answers 204 while nothing changed, and the whole card when the state
changed: the new version after the write ran, or one sentence when the request
ended without a stored credential. A final state has no poll, so the asking
stops.

The harness is the one of ``test_ui_connectors_credential.py``. The approval
requests are written to the database directly, in the state under test.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    OperationRun,
    OperationRunOrigin,
    OperationRunStatus,
)
from tests.test_ui_connectors_credential import (
    _OP_ADMIN,
    _PASSWORD_FORM,
    _TENANT_B,
    _client,
    _patch_ops,
    _seed_target,
    _setup,
    _versions_ok,
)
from tests.test_ui_vault_writes import (  # noqa: F401  (_bff_env is an autouse fixture)
    _OP_OPERATOR,
    _SECRET_VALUE,
    _TENANT_A,
    _awaiting_envelope,
    _bff_env,
    _csrf_headers,
    _seed_tenant,
)

_CARD = "/ui/connectors/target/web-1/credential"
_WEB_1_PATH = f"tenants/{_TENANT_A}/web-1"
_REPLACES = (
    "The write replaces the whole secret at this path: a field that is stored there now "
    "and is not in this write is gone in the new version."
)


def _seed_request(
    *,
    status: str = "pending",
    tenant_id: uuid.UUID = _TENANT_A,
    op_id: str = "vault.kv.put",
    resumed: bool = False,
    resume_result: dict[str, Any] | None = None,
    approved_by: str | None = None,
    path: str = _WEB_1_PATH,
) -> str:
    """Write one approval request in the state under test; return its id.

    As MEHO does, the row keeps no params: the mount and path are only in
    the preview of the request.
    """
    request_id = uuid.uuid4()

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ApprovalRequest(
                    id=request_id,
                    tenant_id=tenant_id,
                    principal_sub=_OP_OPERATOR,
                    op_id=op_id,
                    connector_id="vault-1.x",
                    params_hash="0" * 64,
                    params=None,
                    proposed_effect={
                        "op_class": "credential_write",
                        "preview": {
                            "resource": "kv_secret",
                            "mount": "secret",
                            "path": path,
                            "kv_version": 2,
                            "semantics": "replace",
                            "key_names": ["password"],
                        },
                    },
                    status=status,
                    resumed_at=datetime.now(UTC) if resumed or resume_result else None,
                    resume_result=resume_result,
                    reviewed_by=approved_by,
                    decided_at=datetime.now(UTC) if approved_by else None,
                )
            )

    asyncio.run(_do())
    return str(request_id)


def _seed_ended_run(request_id: str) -> None:
    """Write a background run of *request_id* that ended without a result."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                OperationRun(
                    tenant_id=_TENANT_A,
                    identity_sub=_OP_ADMIN,
                    origin=OperationRunOrigin.APPROVAL_RESUME.value,
                    connector_id="vault-1.x",
                    op_id="vault.kv.put",
                    approval_request_id=uuid.UUID(request_id),
                    status=OperationRunStatus.UNCERTAIN.value,
                )
            )

    asyncio.run(_do())


def _ok_result() -> dict[str, Any]:
    return {
        "status": "ok",
        "op_id": "vault.kv.put",
        "result": {"version": 4},
        "error": None,
        "extras": {},
    }


def _failed_result() -> dict[str, Any]:
    return {
        "status": "error",
        "op_id": "vault.kv.put",
        "result": None,
        "error": "failed",
        "extras": {"error_code": "connector_error"},
    }


def _get(url: str, monkeypatch: pytest.MonkeyPatch, *, version: int = 3) -> Any:
    _patch_ops(monkeypatch, versions=_versions_ok(version))
    client, mock, _csrf = _client()
    with mock:
        return client.get(url)


def test_a_submit_that_waits_starts_the_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    envelope = _awaiting_envelope("vault.kv.put")
    request_id = envelope["extras"]["approval_request_id"]
    _patch_ops(monkeypatch, put=envelope)
    client, mock, csrf = _client()
    with mock:
        response = client.post(_CARD, headers=_csrf_headers(csrf), data=_PASSWORD_FORM)
    assert response.status_code == 200, response.text
    assert 'data-credential-poll="waiting"' in response.text
    assert f'hx-get="{_CARD}?approval={request_id}&amp;seen=waiting"' in response.text
    assert 'hx-trigger="every 5s, meho:approval-decided from:body"' in response.text
    # "Check again" stays, and it follows the request too.
    assert "data-credential-check-again" in response.text
    assert f'hx-get="{_CARD}?approval={request_id}"' in response.text


def test_a_request_that_still_waits_answers_204(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request()
    polled = _get(f"{_CARD}?approval={request_id}&seen=waiting", monkeypatch)
    assert polled.status_code == 204
    assert polled.text == ""
    checked = _get(f"{_CARD}?approval={request_id}", monkeypatch)
    assert checked.status_code == 200
    assert 'data-credential-result="awaiting_approval"' in checked.text
    assert 'data-credential-poll="waiting"' in checked.text


def test_an_approved_write_that_ran_shows_the_new_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request(status="approved", resume_result=_ok_result())
    response = _get(f"{_CARD}?approval={request_id}&seen=waiting", monkeypatch, version=4)
    assert response.status_code == 200, response.text
    assert "A credential is stored: version 4" in response.text
    assert 'data-credential-result="ok"' in response.text
    assert "Credential stored" in response.text
    assert "data-credential-poll" not in response.text
    assert _SECRET_VALUE not in response.text


def test_an_approved_write_that_runs_keeps_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request(status="approved", resumed=True)
    response = _get(f"{_CARD}?approval={request_id}&seen=waiting", monkeypatch)
    assert response.status_code == 200, response.text
    assert 'data-credential-result="running"' in response.text
    assert 'data-credential-poll="running"' in response.text
    again = _get(f"{_CARD}?approval={request_id}&seen=running", monkeypatch)
    assert again.status_code == 204


def test_a_rejected_request_says_so_and_stops_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request(status="rejected")
    response = _get(f"{_CARD}?approval={request_id}&seen=waiting", monkeypatch)
    assert response.status_code == 200, response.text
    assert 'data-credential-result="rejected"' in response.text
    assert "The request was rejected, so the credential is not stored." in response.text
    assert "data-credential-poll" not in response.text
    assert "every 5s" not in response.text


@pytest.mark.parametrize(
    ("status", "resume_result", "state", "sentence"),
    [
        ("approved", _failed_result(), "failed", "The approved write failed"),
        (
            "approved",
            {**_failed_result(), "extras": {"execution_outcome": "uncertain"}},
            "uncertain",
            "MEHO does not know if the approved write stored the credential",
        ),
        (
            "expired",
            None,
            "expired",
            "The request ran out of time before the write ran, so the credential is not stored.",
        ),
        ("withdrawn", None, "withdrawn", "was taken back"),
    ],
)
def test_an_ended_request_stops_asking(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    resume_result: dict[str, Any] | None,
    state: str,
    sentence: str,
) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request(status=status, resume_result=resume_result)
    response = _get(f"{_CARD}?approval={request_id}&seen=waiting", monkeypatch)
    assert response.status_code == 200, response.text
    assert f'data-credential-result="{state}"' in response.text
    assert sentence in response.text
    assert "data-credential-poll" not in response.text


def test_an_approved_request_that_expired_before_its_write_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request(status="expired", approved_by=_OP_ADMIN)
    response = _get(f"{_CARD}?approval={request_id}&seen=waiting", monkeypatch)
    assert response.status_code == 200, response.text
    assert 'data-credential-result="expired"' in response.text
    assert (
        "The request ran out of time before the write ran, so the credential is not stored."
        in response.text
    )
    assert "before anyone approved it" not in response.text
    assert "data-credential-poll" not in response.text


def test_a_background_write_that_ended_without_a_result_says_meho_does_not_know(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request(status="approved", approved_by=_OP_ADMIN)
    _seed_ended_run(request_id)
    response = _get(f"{_CARD}?approval={request_id}&seen=running", monkeypatch)
    assert response.status_code == 200, response.text
    assert 'data-credential-result="uncertain"' in response.text
    assert "MEHO does not know if the approved write stored the credential" in response.text
    assert "The approved write failed" not in response.text
    assert "data-credential-poll" not in response.text
    assert "every 5s" not in response.text


def test_an_approved_write_that_has_not_started_says_it_waits_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request(status="approved", approved_by=_OP_ADMIN)
    response = _get(f"{_CARD}?approval={request_id}&seen=waiting", monkeypatch)
    assert response.status_code == 200, response.text
    assert 'data-credential-result="approved"' in response.text
    assert 'data-credential-poll="approved"' in response.text
    assert "The request was approved. The write has not started." in response.text
    assert "MEHO is storing the credential" not in response.text
    again = _get(f"{_CARD}?approval={request_id}&seen=approved", monkeypatch)
    assert again.status_code == 204


def test_only_a_write_to_the_cards_own_path_shows_its_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    own = _seed_request(status="approved", resume_result=_ok_result())
    other = _seed_request(
        status="approved", resume_result=_ok_result(), path=f"tenants/{_TENANT_A}/web-2"
    )
    shown = _get(f"{_CARD}?approval={own}&seen=waiting", monkeypatch, version=4)
    assert shown.status_code == 200, shown.text
    assert "Credential stored" in shown.text
    plain = _get(f"{_CARD}?approval={other}&seen=waiting", monkeypatch, version=4)
    assert plain.status_code == 200, plain.text
    assert "Credential stored" not in plain.text
    assert "data-credential-result" not in plain.text
    assert "data-credential-poll" not in plain.text
    assert other not in plain.text


@pytest.mark.parametrize("which", ["other_tenant", "other_op", "other_path", "not_an_id"])
def test_a_request_the_card_does_not_own_shows_the_plain_card(
    monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    if which == "other_tenant":
        _seed_tenant(_TENANT_B, "tenant-b")
        request_id = _seed_request(tenant_id=_TENANT_B)
    elif which == "other_op":
        request_id = _seed_request(op_id="vault.kv.delete")
    elif which == "other_path":
        request_id = _seed_request(path=f"tenants/{_TENANT_A}/web-2")
    else:
        request_id = "not-a-uuid"
    response = _get(f"{_CARD}?approval={request_id}&seen=waiting", monkeypatch)
    assert response.status_code == 200, response.text
    assert "data-credential-result" not in response.text
    assert "data-credential-poll" not in response.text
    assert "data-credential-approve-now" not in response.text
    assert f"/ui/approvals/{request_id}" not in response.text
    assert "version 3" in response.text


def test_the_card_and_the_approval_window_say_the_write_replaces_the_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup()
    _seed_target(_TENANT_A, "web-1")
    request_id = _seed_request()
    card = _get(_CARD, monkeypatch)
    assert _REPLACES in card.text
    _patch_ops(monkeypatch)
    admin, mock, _csrf = _client(TenantRole.TENANT_ADMIN, _OP_ADMIN)
    with mock:
        window = admin.get(f"/ui/approvals/{request_id}")
    assert window.status_code == 200, window.text
    assert _REPLACES in window.text
    assert _SECRET_VALUE not in window.text
