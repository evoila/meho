# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A preview with ``reveal_secret: true`` on the Operations page of the web console.

The page sends the call that may return secret values, so its preview of
that call says what the call does there. The call runs only with a second
sign-in of at most 300 seconds; without one it shows the link to sign in
again. The preview does the same: with a fresh sign-in it shows the request,
without one it shows the same link. Before the sign-in the call checks the
ticket id of the form, and so does the preview. The same preview over REST, with a
token, gets the refusal of the call
(``tests/test_reveal_preview_same_refusal.py``).
"""

from __future__ import annotations

import httpx
import pytest

from meho_backplane.auth.operator import TenantRole
from meho_backplane.operations.reveal_console_only import REVEAL_RULE_TEXT
from meho_backplane.work_ref import WORK_REF_MAX_CHARS
from tests.test_ui_operations import (
    _OP_OPERATOR,
    _TENANT_A,
    _bff_env,  # noqa: F401 -- autouse fixture: pins the BFF env for these tests
    _build_app,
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
    "params": (
        '{"owner": "evoila", "repo": "meho", "body": {"title": "ok"}, "reveal_secret": true}'
    ),
}

_SIGN_IN_NOTICE = "data-secret-sign-in-needed"


#: One character more than a ticket id may have.
_LONG_TICKET = "t" * (WORK_REF_MAX_CHARS + 1)


def _send(
    second_sign_in_age: int | None, *pages: str, form: dict[str, str] | None = None
) -> list[httpx.Response]:
    """Post *form* to each of *pages* (``preview``, ``call``); return the answers.

    The call page needs the audit middleware, which writes a row for each
    request. A test that counts the audit rows of a preview sends only that.
    """
    _seed_tenant(_TENANT_A, "tenant-a")
    connector = _register_recording_gh_connector()
    _seed_ingested_op(tenant_id=None)
    _seed_gh_target(tenant_id=_TENANT_A)
    client, mock, csrf = _client_with_role_and_csrf(
        tenant_id=_TENANT_A,
        operator_sub=_OP_OPERATOR,
        role=TenantRole.OPERATOR,
        second_sign_in_age=second_sign_in_age,
        app=_build_app(audit="call" in pages),
    )
    with mock:
        answers = [
            client.post(f"/ui/operations/{page}", headers=_csrf_headers(csrf), data=form or _FORM)
            for page in pages
        ]
    # Without a fresh sign-in, or with a refused form, nothing goes to the target.
    if second_sign_in_age != 0 or form is not None:
        assert connector.calls == []
    return answers


def _post(second_sign_in_age: int | None, *pages: str) -> list[str]:
    """Post the form to each of *pages*; each answers 200. Return the texts."""
    answers = _send(second_sign_in_age, *pages)
    for response in answers:
        assert response.status_code == 200, response.text
    return [response.text for response in answers]


def test_operations_ui_preview_with_reveal_secret_shows_the_request() -> None:
    """With a fresh second sign-in the call runs, so the preview shows its request."""
    audit_before = _count_audit_rows()

    (preview,) = _post(0, "preview")

    assert 'data-preview-status="ok"' in preview
    assert "/repos/evoila/meho/issues" in preview
    assert _SIGN_IN_NOTICE not in preview
    assert "reveal_console_only" not in preview
    assert REVEAL_RULE_TEXT not in preview
    # The flag is a control of the call, not a part of the request.
    assert "reveal_secret" not in preview
    assert _count_audit_rows() == audit_before


@pytest.mark.parametrize("second_sign_in_age", [None, 301], ids=["none", "too-old"])
def test_operations_ui_preview_without_a_fresh_sign_in_answers_as_the_call(
    second_sign_in_age: int | None,
) -> None:
    """Without a fresh second sign-in the call shows the sign-in link. So does the preview."""
    preview, call = _post(second_sign_in_age, "preview", "call")

    assert _SIGN_IN_NOTICE in preview
    assert preview == call
    assert "data-preview-status" not in preview
    assert "/repos/evoila/meho/issues" not in preview


def test_operations_ui_preview_and_call_agree_with_a_fresh_sign_in() -> None:
    """With a fresh second sign-in neither the preview nor the call asks for a sign-in."""
    preview, call = _post(0, "preview", "call")

    assert 'data-preview-status="ok"' in preview
    assert _SIGN_IN_NOTICE not in preview
    assert _SIGN_IN_NOTICE not in call


@pytest.mark.parametrize("second_sign_in_age", [None, 301, 0], ids=["none", "too-old", "fresh"])
def test_operations_ui_preview_checks_the_ticket_before_the_sign_in_as_the_call(
    second_sign_in_age: int | None,
) -> None:
    """A ticket id that is too long: the call answers 422 with any sign-in. So does the preview.

    A new sign-in cannot repair the ticket id, so neither page shows the link to sign in.
    """
    form = {**_FORM, "work_ref": _LONG_TICKET}

    preview, call = _send(second_sign_in_age, "preview", "call", form=form)

    assert (preview.status_code, call.status_code) == (422, 422), (preview.text, call.text)
    assert preview.json() == call.json()
    assert str(WORK_REF_MAX_CHARS) in preview.json()["detail"]
    assert _SIGN_IN_NOTICE not in preview.text


def test_operations_ui_preview_with_a_good_ticket_and_no_fresh_sign_in_shows_the_link() -> None:
    """A good ticket id passes the first check; the sign-in decides, as in the call."""
    form = {**_FORM, "work_ref": "CHG-1042"}

    preview, call = _send(301, "preview", "call", form=form)

    assert (preview.status_code, call.status_code) == (200, 200)
    assert _SIGN_IN_NOTICE in preview.text
    assert preview.text == call.text


def test_operations_ui_preview_without_reveal_secret_does_not_check_the_ticket() -> None:
    """A preview without the flag answers as before: it does not read the ticket id."""
    params = '{"owner": "evoila", "repo": "meho", "body": {"title": "ok"}}'

    (preview,) = _send(None, "preview", form={**_FORM, "params": params, "work_ref": _LONG_TICKET})

    assert preview.status_code == 200, preview.text
    assert 'data-preview-status="ok"' in preview.text
