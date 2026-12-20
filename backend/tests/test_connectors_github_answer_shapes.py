# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Bad answers, bad target hosts and hidden error text for the GitHub connector.

A 200 answer in the wrong shape must fail the call, not read as "no issues",
a count of 0, or a whole tree. A target ``host`` whose ``owner/repo`` is not
two plain GitHub names sends no request. A failed workflow read names only
the error class and HTTP status.

All names are made up; no live GitHub. The made-up secret is a fixed text,
so every pytest-xdist worker collects the same test ids.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
import respx

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.github.answer import (
    GitHubAnswerError,
    checked_count,
    checked_flag,
    checked_object,
    checked_rows,
)
from meho_backplane.connectors.github.composites._git import GitRepo, git_tree_view_composite
from meho_backplane.connectors.github.composites._issues import (
    current_parent,
    issue_search_composite,
    issue_view_composite,
)
from meho_backplane.connectors.github.composites._scope import target_repo
from meho_backplane.connectors.github.connector import (
    GitHubHostError,
    GitHubRestConnector,
    _extract_repo_path,
)
from meho_backplane.connectors.github.session import (
    DEFAULT_GITHUB_API_URL,
    GitHubPATCredentials,
    GitHubTargetLike,
)
from meho_backplane.connectors.github.workflow_check import ticket_event_workflow_check
from meho_backplane.connectors.schemas import AuthModel

_SECRET = "made-up-github-secret-in-answer-5d1c"
_TENANT_A = UUID("00000000-0000-0000-0000-00000000aaaa")
_TENANT_B = UUID("00000000-0000-0000-0000-00000000bbbb")
_ISSUES = "/repos/acme/widgets/issues"
_SEARCH = "/search/issues"
_ISSUE = "/repos/acme/widgets/issues/7"
_TREE = "/repos/acme/widgets/git/trees/main"


def _operator(tenant_id: UUID = _TENANT_A) -> Operator:
    return Operator(
        sub=f"op-{tenant_id.hex[-4:]}",
        name=None,
        email=None,
        raw_jwt="op.test.jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


def _issue(number: int, **extra: Any) -> dict[str, Any]:
    return {
        "id": 9000 + number,
        "number": number,
        "title": f"Issue {number}",
        "state": "open",
        "comments": 0,
        "repository_url": "https://api.github.com/repos/acme/widgets",
        **extra,
    }


def _status_error(code: int) -> httpx.HTTPStatusError:
    """A GitHub error whose URL and body both hold the made-up secret."""
    request = httpx.Request("GET", f"https://api.github.com/x?token={_SECRET}")
    response = httpx.Response(code, request=request, json={"message": _SECRET})
    return httpx.HTTPStatusError(f"http {code} {_SECRET}", request=request, response=response)


class _Session:
    """Answers ``_get_json`` from a path map and records each caller's tenant."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self._answers = answers
        self.calls: list[tuple[str, UUID]] = []

    async def mount_op_path(self, target: Any, path: str, operator: Operator) -> str:
        return path

    async def _get_json(
        self, target: Any, path: str, *, operator: Operator, params: Any = None
    ) -> Any:
        self.calls.append((path, operator.tenant_id))
        value = self._answers[path]
        if callable(value):
            value = value(params or {})
        if isinstance(value, Exception):
            raise value
        return value


async def _search(answers: dict[str, Any], **params: Any) -> dict[str, Any]:
    return await issue_search_composite(
        operator=_operator(),
        target=object(),
        params={"owner": "acme", "repo": "widgets", **params},
        connector=_Session(answers),  # type: ignore[arg-type]
    )


async def _view(answers: dict[str, Any], operator: Operator | None = None) -> dict[str, Any]:
    return await issue_view_composite(
        operator=operator or _operator(),
        target=object(),
        params={"owner": "acme", "repo": "widgets", "issue_number": 7, "comments_limit": 5},
        connector=_Session(answers),  # type: ignore[arg-type]
    )


async def _tree(payload: Any) -> dict[str, Any]:
    return await git_tree_view_composite(
        operator=_operator(),
        target=object(),
        params={"owner": "acme", "repo": "widgets", "tree": "main"},
        connector=_Session({_TREE: payload}),  # type: ignore[arg-type]
    )


def _view_answers(**over: Any) -> dict[str, Any]:
    answers: dict[str, Any] = {
        _ISSUE: _issue(7, comments=1),
        f"{_ISSUE}/parent": _status_error(404),
        f"{_ISSUE}/sub_issues": [],
        f"{_ISSUE}/comments": [{"id": 1, "body": "hi", "user": {"login": "dev"}}],
    }
    answers.update(over)
    return answers


# ---------------------------------------------------------------------------
# The checks on their own
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [None, [], "text", 3, True])
def test_checked_object_refuses_anything_but_an_object(payload: Any) -> None:
    with pytest.raises(GitHubAnswerError):
        checked_object(payload, "the issue")


@pytest.mark.parametrize("payload", [None, {}, "text", 3, [{"a": 1}, "row"], [None]])
def test_checked_rows_refuses_anything_but_a_list_of_objects(payload: Any) -> None:
    with pytest.raises(GitHubAnswerError):
        checked_rows(payload, "the issue list")


def test_checked_rows_keeps_an_empty_list() -> None:
    assert checked_rows([], "the issue list") == []


@pytest.mark.parametrize("value", [None, "5", 5.0, True, False, -1])
def test_checked_count_refuses_anything_but_a_whole_number_of_zero_or_more(value: Any) -> None:
    with pytest.raises(GitHubAnswerError):
        checked_count(value, "the search total_count")


@pytest.mark.parametrize("value", [None, "false", 0, 1])
def test_checked_flag_refuses_anything_but_true_or_false(value: Any) -> None:
    with pytest.raises(GitHubAnswerError):
        checked_flag(value, "the flag")


def test_the_error_text_never_holds_the_answer() -> None:
    with pytest.raises(GitHubAnswerError) as caught:
        checked_rows({"message": _SECRET}, "the issue list")
    assert _SECRET not in str(caught.value)
    assert "the issue list" in str(caught.value)


# ---------------------------------------------------------------------------
# issue_search
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [{"message": _SECRET}, None, [{"number": 1}, "row"]])
async def test_an_issue_list_in_the_wrong_shape_fails_not_empty(payload: Any) -> None:
    with pytest.raises(GitHubAnswerError) as caught:
        await _search({_ISSUES: payload}, mode="exact")
    assert _SECRET not in str(caught.value)


async def test_a_real_empty_issue_list_is_complete() -> None:
    result = await _search({_ISSUES: []}, mode="exact")
    assert result["complete"] is True
    assert result["issues"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"incomplete_results": False, "items": []},
        {"total_count": None, "incomplete_results": False, "items": []},
        {"total_count": "3", "incomplete_results": False, "items": []},
        {"total_count": True, "incomplete_results": False, "items": []},
        {"total_count": -1, "incomplete_results": False, "items": []},
        {"total_count": 0, "items": []},
        {"total_count": 0, "incomplete_results": "no", "items": []},
        {"total_count": 1, "incomplete_results": False},
        {"total_count": 1, "incomplete_results": False, "items": {"number": 1}},
        {"total_count": 1, "incomplete_results": False, "items": ["row"]},
        [],
        {"message": _SECRET},
    ],
)
async def test_a_search_answer_in_the_wrong_shape_fails_not_complete(payload: Any) -> None:
    with pytest.raises(GitHubAnswerError) as caught:
        await _search({_SEARCH: payload}, mode="exact", phrase="disk full")
    assert _SECRET not in str(caught.value)


async def test_a_real_search_with_no_hits_is_complete() -> None:
    result = await _search(
        {_SEARCH: {"total_count": 0, "incomplete_results": False, "items": []}},
        mode="exact",
        phrase="disk full",
    )
    assert result["complete"] is True
    assert result["total_count"] == 0


@pytest.mark.parametrize("code", [403, 500])
async def test_a_search_error_status_is_raised_not_empty(code: int) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await _search({_SEARCH: _status_error(code)}, mode="ranked", query="disk")


# ---------------------------------------------------------------------------
# issue_view
# ---------------------------------------------------------------------------


async def test_a_good_issue_view_reads_sub_issues_and_comments() -> None:
    result = await _view(_view_answers(**{f"{_ISSUE}/sub_issues": [_issue(8)]}))
    assert [row["number"] for row in result["sub_issues"]] == [8]
    assert result["comment_count"] == 1
    assert [row["id"] for row in result["comments"]] == [1]


async def test_a_404_on_sub_issues_reads_as_none() -> None:
    result = await _view(_view_answers(**{f"{_ISSUE}/sub_issues": _status_error(404)}))
    assert result["sub_issues"] == []


@pytest.mark.parametrize(
    "over",
    [
        {_ISSUE: [_issue(7)]},
        {_ISSUE: {"number": 7, "title": _SECRET}},
        {_ISSUE: _issue(7, comments="1")},
        {f"{_ISSUE}/sub_issues": {"message": _SECRET}},
        {f"{_ISSUE}/sub_issues": None},
        {f"{_ISSUE}/parent": None},
        {f"{_ISSUE}/parent": {"message": _SECRET}},
        {f"{_ISSUE}/sub_issues": [_issue(8), None]},
        {f"{_ISSUE}/comments": {"message": _SECRET}},
    ],
)
async def test_an_issue_view_part_in_the_wrong_shape_fails(over: dict[str, Any]) -> None:
    with pytest.raises(GitHubAnswerError) as caught:
        await _view(_view_answers(**over))
    assert _SECRET not in str(caught.value)


def _full_page(params: dict[str, Any]) -> Any:
    """A full page of 100 sub-issues for page 1, then a 404."""
    if params.get("page") == 1:
        return [_issue(100 + i) for i in range(100)]
    return _status_error(404)


async def test_a_404_on_a_later_sub_issue_page_fails_not_short() -> None:
    with pytest.raises(GitHubAnswerError, match="later page"):
        await _view(_view_answers(**{f"{_ISSUE}/sub_issues": _full_page}))


async def test_more_sub_issue_pages_than_meho_reads_fails_not_short() -> None:
    always_full = [_issue(100 + i) for i in range(100)]
    with pytest.raises(GitHubAnswerError, match="more sub-issue pages"):
        await _view(_view_answers(**{f"{_ISSUE}/sub_issues": always_full}))


async def test_a_full_sub_issue_page_then_an_empty_one_is_whole() -> None:
    def pages(params: dict[str, Any]) -> Any:
        return [_issue(100 + i) for i in range(100)] if params.get("page") == 1 else []

    result = await _view(_view_answers(**{f"{_ISSUE}/sub_issues": pages}))
    assert len(result["sub_issues"]) == 100


def _parent_repo(answer: Any) -> GitRepo:
    session = _Session({f"{_ISSUE}/parent": answer})
    return GitRepo(session, object(), _operator(), "acme", "widgets")  # type: ignore[arg-type]


async def test_a_404_on_the_parent_reads_as_no_parent() -> None:
    assert await current_parent(_parent_repo(_status_error(404)), "7") is None


async def test_a_real_parent_is_read() -> None:
    parent = await current_parent(_parent_repo(_issue(3)), "7")
    assert parent is not None
    assert parent["number"] == 3
    assert parent["repository"] == "acme/widgets"


@pytest.mark.parametrize(
    "answer",
    [None, {}, [], {"message": _SECRET}, {"number": "3"}, {"number": -1}, {"number": True}],
)
async def test_a_parent_answer_in_the_wrong_shape_fails(answer: Any) -> None:
    with pytest.raises(GitHubAnswerError) as caught:
        await current_parent(_parent_repo(answer), "7")
    assert _SECRET not in str(caught.value)


@pytest.mark.parametrize("code", [403, 500])
async def test_a_parent_error_status_other_than_404_is_raised(code: int) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await current_parent(_parent_repo(_status_error(code)), "7")


@pytest.mark.parametrize("code", [403, 500])
async def test_a_sub_issue_error_status_other_than_404_is_raised(code: int) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await _view(_view_answers(**{f"{_ISSUE}/sub_issues": _status_error(code)}))


async def test_issue_view_reads_only_as_the_calling_tenant() -> None:
    for tenant in (_TENANT_A, _TENANT_B):
        session = _Session(_view_answers())
        await issue_view_composite(
            operator=_operator(tenant),
            target=object(),
            params={"owner": "acme", "repo": "widgets", "issue_number": 7, "comments_limit": 5},
            connector=session,  # type: ignore[arg-type]
        )
        assert session.calls
        assert {called_as for _, called_as in session.calls} == {tenant}


# ---------------------------------------------------------------------------
# git_tree_view
# ---------------------------------------------------------------------------


async def test_a_real_tree_answer_keeps_its_truncated_flag() -> None:
    entry = {"path": "a.txt", "type": "blob", "mode": "100644", "sha": "abc", "size": 3}
    result = await _tree({"sha": "abc", "tree": [entry], "truncated": True})
    assert result["truncated"] is True
    assert result["entry_count"] == 1


async def test_a_real_empty_tree_is_whole() -> None:
    result = await _tree({"sha": "abc", "tree": [], "truncated": False})
    assert result["truncated"] is False
    assert result["entries"] == []


@pytest.mark.parametrize(
    "payload",
    [
        [],
        None,
        {"message": _SECRET},
        {"sha": "abc", "truncated": False},
        {"sha": "abc", "tree": {"path": "a"}, "truncated": False},
        {"sha": "abc", "tree": ["a.txt"], "truncated": False},
        {"sha": "abc", "tree": []},
        {"sha": "abc", "tree": [], "truncated": "false"},
        {"sha": "abc", "tree": [], "truncated": 0},
    ],
)
async def test_a_tree_answer_in_the_wrong_shape_fails_not_whole(payload: Any) -> None:
    with pytest.raises(GitHubAnswerError) as caught:
        await _tree(payload)
    assert _SECRET not in str(caught.value)


# ---------------------------------------------------------------------------
# The target host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("api.github.com", None),
        ("api.github.com/", None),
        ("acme/widgets", "acme/widgets"),
        ("api.github.com/acme/widgets", "acme/widgets"),
        ("api.github.com/repos/acme/widgets", "acme/widgets"),
        ("api.github.com/repos/acme/widgets/", "acme/widgets"),
        ("api.github.com/repos/acme/.github", "acme/.github"),
        ("/acme/widgets/", "acme/widgets"),
        ("github.example.com:8443/repos/acme/widgets", "acme/widgets"),
        ("127.0.0.1", None),
    ],
)
def test_a_good_host_gives_owner_and_repo(host: str, expected: str | None) -> None:
    assert _extract_repo_path(host) == expected


@pytest.mark.parametrize(
    "host",
    [
        "acme/..",
        "../widgets",
        "api.github.com/repos/acme/..",
        "api.github.com/repos/./widgets",
        "api.github.com/acme/widgets/actions/secrets",
        "api.github.com/repos/acme/widgets/actions/secrets",
        "api.github.com/repos/acme/widgets?x=1",
        "api.github.com/repos/acme/wid%2Fgets",
        "api.github.com/repos/acme/wid gets",
        "api.github.com//widgets",
        "api.github.com/repos/acme//widgets",
        "../acme/widgets",
        "a?x=1/acme/widgets",
        "acme/widgets/actions",
        "localhost/acme/widgets",
        "..",
        "api.github.com?x=1",
        "api.github.com#x",
        "",
        "/",
        "//api.github.com",
        "api.github.com//",
        "api.github.com/acme",
        "api.github.com\\acme/widgets",
        "api.github.com/repos/acme/widgets\n",
        "user@api.github.com/repos/acme/widgets",
        "api..github.com/repos/acme/widgets",
        "-api.github.com/repos/acme/widgets",
        "api.github.com/repos/ac.me/widgets",
        "api.github.com/repos/-acme/widgets",
    ],
)
def test_a_bad_host_is_refused(host: str) -> None:
    with pytest.raises(GitHubHostError):
        _extract_repo_path(host)


@pytest.mark.parametrize("host", [None, 7, b"acme/widgets", ["acme", "widgets"]])
def test_a_host_that_is_not_text_is_refused(host: Any) -> None:
    with pytest.raises(GitHubHostError):
        _extract_repo_path(host)


def test_the_host_error_never_holds_the_host() -> None:
    with pytest.raises(GitHubHostError) as caught:
        _extract_repo_path(f"api.github.com/repos/acme/{_SECRET}/actions")
    assert _SECRET not in str(caught.value)


def test_a_bad_host_names_no_repository_for_ticket_writes() -> None:
    assert target_repo(SimpleNamespace(host="api.github.com/repos/acme/..")) is None
    assert target_repo(SimpleNamespace(host="api.github.com/repos/acme/widgets/")) == (
        "acme",
        "widgets",
    )


@dataclass(frozen=True)
class _Target:
    name: str
    host: str
    port: int | None = None
    secret_ref: str | None = "targets/github/test"
    auth_model: str | None = AuthModel.SHARED_SERVICE_ACCOUNT.value
    id: UUID = field(default_factory=uuid.uuid4)
    tenant_id: UUID = _TENANT_A


def _connector() -> GitHubRestConnector:
    """A connector whose token is per tenant, so a test can see whose login ran."""

    async def loader(target: GitHubTargetLike, op: Operator) -> GitHubPATCredentials:
        del op
        return GitHubPATCredentials(token=f"tok-{target.tenant_id.hex[-4:]}")  # type: ignore[attr-defined]

    return GitHubRestConnector(credentials_loader=loader)


@pytest.mark.parametrize(
    "host",
    [
        f"api.github.com/repos/acme/{_SECRET}/actions/secrets",
        "api.github.com/repos/acme/..",
        f"acme/{_SECRET}?x",
        "..",
        "",
        f"../{_SECRET}/widgets",
    ],
)
@respx.mock(assert_all_called=False)
async def test_the_probe_of_a_bad_host_sends_nothing(host: str) -> None:
    fp = await _connector().fingerprint(_Target(name="gh-bad", host=host))
    assert fp.reachable is False
    assert fp.reason == "other"
    assert respx.calls.call_count == 0
    assert _SECRET not in fp.model_dump_json()


@pytest.mark.parametrize("code", [403, 500])
@respx.mock
async def test_a_failed_probe_hides_the_server_text(code: int) -> None:
    respx.get(f"{DEFAULT_GITHUB_API_URL}/repos/acme/widgets").mock(
        return_value=httpx.Response(code, json={"message": _SECRET})
    )
    fp = await _connector().fingerprint(_Target(name="gh", host="acme/widgets"))
    assert fp.reachable is False
    assert _SECRET not in fp.model_dump_json()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={}),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"message": _SECRET}),
        httpx.Response(200, json={"id": 1}),
        httpx.Response(200, json={"id": "1", "full_name": "acme/widgets"}),
        httpx.Response(200, json={"id": 1, "full_name": ""}),
        httpx.Response(200, content=f"<html>{_SECRET}</html>".encode()),
    ],
)
@respx.mock
async def test_a_broken_repository_answer_is_not_reachable(answer: httpx.Response) -> None:
    respx.get(f"{DEFAULT_GITHUB_API_URL}/repos/acme/widgets").mock(return_value=answer)
    workflows = respx.get(
        f"{DEFAULT_GITHUB_API_URL}/repos/acme/widgets/contents/.github/workflows"
    ).mock(return_value=httpx.Response(404, json={"message": "Not Found"}))
    fp = await _connector().fingerprint(_Target(name="gh", host="acme/widgets"))
    assert fp.reachable is False
    assert fp.reason == "other"
    assert not workflows.called
    assert _SECRET not in fp.model_dump_json()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"total_count": 1},
        {"installations": []},
        {"total_count": "1", "installations": []},
        {"total_count": 1, "installations": [_SECRET]},
        {"total_count": 1, "installations": {"id": 1}},
        {"message": _SECRET},
        [],
    ],
)
@respx.mock
async def test_a_broken_installation_answer_is_not_reachable(body: Any) -> None:
    respx.get(f"{DEFAULT_GITHUB_API_URL}/user/installations").mock(
        return_value=httpx.Response(200, json=body)
    )
    fp = await _connector().fingerprint(_Target(name="gh", host="api.github.com"))
    assert fp.reachable is False
    assert fp.reason == "other"
    assert _SECRET not in fp.model_dump_json()


@respx.mock
async def test_a_real_installation_answer_is_reachable() -> None:
    respx.get(f"{DEFAULT_GITHUB_API_URL}/user/installations").mock(
        return_value=httpx.Response(
            200,
            json={
                "total_count": 2,
                "installations": [{"id": 5, "account": {"login": "acme"}, "app_slug": "meho"}],
            },
        )
    )
    fp = await _connector().fingerprint(_Target(name="gh", host="api.github.com"))
    assert fp.reachable is True
    assert fp.extras["installations_count"] == 2
    assert fp.extras["installation_account"] == "acme"


@respx.mock
async def test_no_installations_is_a_real_answer() -> None:
    respx.get(f"{DEFAULT_GITHUB_API_URL}/user/installations").mock(
        return_value=httpx.Response(200, json={"total_count": 0, "installations": []})
    )
    fp = await _connector().fingerprint(_Target(name="gh", host="api.github.com"))
    assert fp.reachable is True
    assert fp.extras == {"installations_count": 0}


@respx.mock
async def test_two_tenants_with_the_same_host_each_use_their_own_login() -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"id": 1, "full_name": "acme/widgets"})

    respx.get(f"{DEFAULT_GITHUB_API_URL}/repos/acme/widgets").mock(side_effect=answer)
    respx.get(f"{DEFAULT_GITHUB_API_URL}/repos/acme/widgets/contents/.github/workflows").mock(
        return_value=httpx.Response(404, json={"message": "Not Found"})
    )
    connector = _connector()
    for tenant in (_TENANT_A, _TENANT_B):
        fp = await connector.fingerprint(
            _Target(name="gh-same", host="acme/widgets", tenant_id=tenant)
        )
        assert fp.reachable is True
    assert seen == [f"Bearer tok-{_TENANT_A.hex[-4:]}", f"Bearer tok-{_TENANT_B.hex[-4:]}"]


# ---------------------------------------------------------------------------
# The workflow check names only the error class and status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "label"),
    [
        (_status_error(403), "HTTPStatusError (HTTP 403)"),
        (_status_error(500), "HTTPStatusError (HTTP 500)"),
        (httpx.ConnectError(f"no route to {_SECRET}"), "ConnectError"),
    ],
)
async def test_a_failed_workflow_read_hides_the_error_text(failure: Exception, label: str) -> None:
    session = _Session({"/repos/acme/widgets/contents/.github/workflows": failure})
    result = await ticket_event_workflow_check(
        session,  # type: ignore[arg-type]
        object(),
        _operator(),
        "acme/widgets",
    )
    assert result["workflow_check"] == "unknown"
    assert result["workflow_check_error"].endswith(f"failed: {label}")
    assert _SECRET not in repr(result)


async def test_a_workflow_file_listing_still_reads() -> None:
    text = base64.b64encode(b"on: issues\njobs: {}\n").decode()
    folder = "/repos/acme/widgets/contents/.github/workflows"
    session = _Session(
        {
            folder: [{"type": "file", "path": ".github/workflows/t.yml"}],
            f"{folder}/t.yml": {"content": text, "encoding": "base64"},
        }
    )
    result = await ticket_event_workflow_check(
        session,  # type: ignore[arg-type]
        object(),
        _operator(),
        "acme/widgets",
    )
    assert result["workflow_check"] == "ok"
    assert result["ticket_event_workflows"] == [
        {"path": ".github/workflows/t.yml", "events": ["issues"]}
    ]
