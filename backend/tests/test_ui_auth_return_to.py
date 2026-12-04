# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""After a sign-in the console sends the person only to a page under ``/ui/``.

MEHO uses a return address only when its path is a plain path under
``/ui/``; any other value sends the person to ``/ui/``. Each case runs
through the console login and the approval sign-in, and the test reads the
final address of the callback.
"""

from __future__ import annotations

from urllib.parse import quote

import pytest
import respx

from tests.conftest import DEFAULT_AUDIENCE, make_rsa_keypair, mint_token, public_jwks
from tests.test_ui_approval_sign_in_routes import (
    _approval_token,
    _patch_token_answers,
    _query,
    _token_body,
)
from tests.test_ui_auth_flow import _bff_env, _https_client, _mock_oidc_metadata

__all__ = ["_bff_env"]

_GO_HOME = [
    "/ui/../x",
    "/ui/%2e%2e/x",
    "/ui/%2E%2E/x",
    "/ui/..%2fx",
    "/ui/..%5Cx",
    "/ui/../\\evil.example",
    "/ui/./../x",
    "/ui/a/../../x",
    "/ui/a/../b",
    "/ui/a/./b",
    "/ui/..",
    "/ui/docs/a%2Fb/../index",
    "/ui/a%2Fb%2Fc/../../../x",
    "/ui/.%2e/x",
    "/ui/a%252Fb/../x",
    "/ui/.\t./x",
    "/ui//x",
    "/ui/a/.. ",
    "/ui/a/.. ?kind=vm",
    "/ui/ /x",
    "/ui/   /x",
    "/ui/a /x",
    "/ui/kb/a%00b",
    "/ui/topology/history/My VM ",
    " /ui/topology/history/My VM",
    "/ui/topology/history/%20VM",
    "/ui/topology/history/VM%20",
    "/ui/kb/a%09b",
    "/ui/kb/a%0Ab",
    "/ui/kb/a%C2%85b",
    "/ui/kb/a%E2%80%8Bb",
    "/ui/kb/a%2",
    "/ui/kb/a%zzb",
    "/ui/kb/a%FFb",
    "//evil.example",
    "https://evil.example",
    "/\\evil.example",
    "/api/v1/connectors",
    "",
]

_KEPT = [
    ("/ui/", "/ui/"),
    ("/ui", "/ui"),
    ("/ui/a/b/", "/ui/a/b/"),
    ("/ui/kb/page#part", "/ui/kb/page"),
    ("/ui/kb/page#https://x", "/ui/kb/page"),
    ("/ui/operations/search?q=https://x", "/ui/operations/search?q=https://x"),
    ("/ui/operations?connector_id=a&op=b", "/ui/operations?connector_id=a&op=b"),
    ("/ui/operations?next=/api/../x", "/ui/operations?next=/api/../x"),
    ("/ui/topology/history/My VM?kind=vm", "/ui/topology/history/My%20VM?kind=vm"),
    ("/ui/topology/history/My%20VM?kind=vm", "/ui/topology/history/My%20VM?kind=vm"),
    (
        "/ui/operations/search?connector_id=vmware-rest-9.0&q=GET%20%2Fapi%2Fvcenter%2Fvm",
        "/ui/operations/search?connector_id=vmware-rest-9.0&q=GET%20%2Fapi%2Fvcenter%2Fvm",
    ),
]


def _final_address(monkeypatch: pytest.MonkeyPatch, raw: str, *, approval: bool) -> str:
    """Sign in with *raw* as the return address; return where the callback sends the person."""
    key = make_rsa_keypair("test-kid")
    answers = [_token_body(mint_token(key, sub="op-42", audience=DEFAULT_AUDIENCE))]
    if approval:
        answers.append(_token_body(_approval_token(key), refresh=False))
    client = _https_client()
    return_to = quote(raw, safe="")
    with respx.mock(assert_all_called=False) as router:
        _mock_oidc_metadata(router, jwks=public_jwks(key))
        _patch_token_answers(monkeypatch, answers)
        login = client.get(f"/ui/auth/login?return_to={'%2Fui%2F' if approval else return_to}")
        state = _query(login.headers["location"])["state"][0]
        callback = client.get(f"/ui/auth/callback?code=login-code&state={state}")
        if approval:
            start = client.get(f"/ui/auth/approval-sign-in?return_to={return_to}")
            state = _query(start.headers["location"])["state"][0]
            callback = client.get(f"/ui/auth/approval-callback?code=approval-code&state={state}")
    assert callback.status_code == 302, callback.text
    return callback.headers["location"]


@pytest.mark.parametrize("approval", [False, True], ids=["console-login", "approval-sign-in"])
@pytest.mark.parametrize("raw", _GO_HOME)
def test_a_return_address_that_is_not_a_plain_path_under_ui_sends_the_person_to_ui(
    monkeypatch: pytest.MonkeyPatch, raw: str, approval: bool
) -> None:
    assert _final_address(monkeypatch, raw, approval=approval) == "/ui/"


@pytest.mark.parametrize("approval", [False, True], ids=["console-login", "approval-sign-in"])
@pytest.mark.parametrize(("raw", "final"), _KEPT)
def test_a_plain_path_under_ui_is_used_with_its_query(
    monkeypatch: pytest.MonkeyPatch, raw: str, final: str, approval: bool
) -> None:
    assert _final_address(monkeypatch, raw, approval=approval) == final


@pytest.mark.parametrize("approval", [False, True], ids=["console-login", "approval-sign-in"])
@pytest.mark.parametrize(
    "raw",
    ["/ui/topology/history/My%CD%8FVM", "/ui/topology/history/My\N{COMBINING GRAPHEME JOINER}VM"],
    ids=["encoded", "as-itself"],
)
def test_a_name_with_a_printable_mark_is_kept_written_encoded_or_as_itself(
    monkeypatch: pytest.MonkeyPatch, raw: str, approval: bool
) -> None:
    # U+034F is in the Unicode group Mark, not Other or Separator, so MEHO keeps it.
    assert _final_address(monkeypatch, raw, approval=approval) == "/ui/topology/history/My%CD%8FVM"
