# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for ``gh.composite.sub_issue_add`` and ``sub_issue_move``.

Both composites read the child issue by number, check it is an issue of the
target's repository, then post ``POST /repos/{owner}/{repo}/issues/
{issue_number}/sub_issues`` with the child's database id. These tests drive
the handlers with a recording session stub -- no live GitHub.

Coverage:

* Add, child with no parent -- the child and its parent are read, then the
  write posts the child's database id and returns ``status="linked"``.
* Add, child with a parent -- refused before any write; the text names the
  move operation.
* Add with ``replace_parent`` -- refused as ``invalid_params`` by the
  schema check, like any unknown field; the add's description names the move.
* Move -- posts ``replace_parent=true``, also when the old parent is in
  another repository, and returns ``status="moved"``.
* Refusals before any write: another repository than the target's, a
  target with no repository, a child that answers from another repository
  (a moved issue), a child that is a pull request, a child with no id.
* Add, child linked by another caller between the read and the write --
  GitHub's 422 becomes the refusal that names the move operation.
* A failed read or write (``httpx.HTTPStatusError``) propagates for the
  dispatcher's outer branch to classify, and a failed read writes nothing.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.github.composites._scope import TicketWriteScopeError
from meho_backplane.connectors.github.composites._sub_issues import (
    SUB_ISSUE_COMPOSITES,
    SubIssueHasParentError,
    sub_issue_add_composite,
    sub_issue_move_composite,
)
from meho_backplane.connectors.github.composites.schemas_sub_issues import (
    SUB_ISSUE_ADD_PARAMETER_SCHEMA,
)
from meho_backplane.operations._validate import params_errors, validate_params

_TARGET = SimpleNamespace(name="gh-acme", host="api.github.com/repos/acme/widgets", extras={})
_CHILD_PATH = "/repos/acme/widgets/issues/200"
_PARENT_PATH = "/repos/acme/widgets/issues/200/parent"
_LINK_PATH = "/repos/acme/widgets/issues/100/sub_issues"
_ADD_OP_ID = "gh.composite.sub_issue_add"


def _make_operator() -> Operator:
    """Synthetic operator for composite-handler unit tests."""
    return Operator(
        sub="op-gh-sub-issue",
        name="GH Sub-Issue Composite Test",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=UUID("00000000-0000-0000-0000-00000000c0c0"),
        tenant_role=TenantRole.OPERATOR,
    )


def _http_error(status_code: int) -> httpx.HTTPStatusError:
    """Build an ``httpx.HTTPStatusError`` the way ``raise_for_status`` would."""
    request = httpx.Request("POST", "https://api.github.com/x")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(f"http_{status_code}", request=request, response=response)


def _child(**extra: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": 987654,
        "number": 200,
        "repository_url": "https://api.github.com/repos/acme/widgets",
    }
    raw.update(extra)
    return raw


class _RecordingConnector:
    """Session stub matching the subset of ``GitHubRestConnector`` the handler uses."""

    def __init__(self, child: Any, response: Any, parent: Any = None) -> None:
        self._child = child
        self._parent = _http_error(404) if parent is None else parent
        self._response = response
        self.get_calls: list[str] = []
        self.post_calls: list[dict[str, Any]] = []

    async def mount_op_path(self, target: Any, path: str, operator: Operator) -> str:
        return path

    async def _get_json(
        self, target: Any, path: str, *, operator: Operator, params: Any = None
    ) -> Any:
        self.get_calls.append(path)
        answer = self._parent if path.endswith("/parent") else self._child
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _post_json(
        self,
        target: Any,
        path: str,
        *,
        operator: Operator,
        verb: str = "POST",
        json: dict[str, Any] | None = None,
        **_: Any,
    ) -> Any:
        self.post_calls.append({"path": path, "verb": verb, "json": json})
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def _params(**extra: Any) -> dict[str, Any]:
    return {
        "owner": "acme",
        "repo": "widgets",
        "issue_number": 100,
        "sub_issue_number": 200,
        **extra,
    }


async def _link(connector: _RecordingConnector, target: Any = _TARGET, **extra: Any) -> Any:
    return await sub_issue_add_composite(
        operator=_make_operator(),
        target=target,
        params=_params(**extra),
        connector=connector,  # type: ignore[arg-type]
    )


async def _move(connector: Any, **extra: Any) -> Any:
    return await sub_issue_move_composite(
        operator=_make_operator(), target=_TARGET, params=_params(**extra), connector=connector
    )


def _old_parent(repository: str) -> dict[str, Any]:
    return {
        "id": 111,
        "number": 50,
        "repository_url": f"https://api.github.com/repos/{repository}",
    }


@pytest.mark.asyncio
async def test_sub_issue_add_reads_the_child_and_posts_its_database_id() -> None:
    parent_payload = {"number": 100, "sub_issues_summary": {"total": 1}}
    connector = _RecordingConnector(_child(), parent_payload)
    result = await _link(connector)
    assert connector.get_calls == [_CHILD_PATH, _PARENT_PATH]
    call = connector.post_calls[0]
    assert call["path"] == _LINK_PATH
    assert call["verb"] == "POST"
    assert call["json"] == {"sub_issue_id": 987654}
    assert result == {
        "parent": parent_payload,
        "parent_number": 100,
        "sub_issue_number": 200,
        "sub_issue_id": 987654,
        "status": "linked",
    }


@pytest.mark.asyncio
async def test_sub_issue_add_owner_and_repo_match_without_case() -> None:
    connector = _RecordingConnector(_child(), {"number": 100})
    await sub_issue_add_composite(
        operator=_make_operator(),
        target=_TARGET,
        params={**_params(), "owner": "Acme", "repo": "Widgets"},
        connector=connector,  # type: ignore[arg-type]
    )
    assert len(connector.post_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("repository", ["acme/widgets", "acme/elsewhere"])
async def test_sub_issue_add_refuses_a_child_that_has_a_parent(repository: str) -> None:
    connector = _RecordingConnector(_child(), {"number": 100}, parent=_old_parent(repository))
    with pytest.raises(SubIssueHasParentError) as caught:
        await _link(connector)
    assert connector.post_calls == []
    text = str(caught.value)
    assert f"{repository}#50" in text
    assert "Nothing was changed" in text
    assert "gh.composite.sub_issue_move" in text


@pytest.mark.asyncio
async def test_sub_issue_add_parent_read_error_propagates_and_writes_nothing() -> None:
    connector = _RecordingConnector(_child(), {"number": 100}, parent=_http_error(500))
    with pytest.raises(httpx.HTTPStatusError):
        await _link(connector)
    assert connector.post_calls == []


def test_sub_issue_add_schema_has_no_replace_parent_and_names_the_move() -> None:
    assert "replace_parent" not in SUB_ISSUE_ADD_PARAMETER_SCHEMA["properties"]
    (add,) = [spec for spec in SUB_ISSUE_COMPOSITES if spec.op_id == _ADD_OP_ID]
    assert "To move a child to another parent, use gh.composite.sub_issue_move." in " ".join(
        add.description.split()
    )


@pytest.mark.parametrize("value", [True, False, None, "yes"])
def test_sub_issue_add_refuses_replace_parent_as_invalid_params(value: object) -> None:
    """The schema check refuses the field like any unknown field, before anything is sent."""
    params = _params(replace_parent=value)
    problems = params_errors(
        _ADD_OP_ID, params, validate_params(SUB_ISSUE_ADD_PARAMETER_SCHEMA, params)
    )
    assert [p["validator"] for p in problems] == ["additionalProperties"]
    assert "replace_parent" in problems[0]["expected"]


def test_sub_issue_add_params_check_still_checks_names() -> None:
    params = _params(owner="..")
    problems = params_errors(
        _ADD_OP_ID, params, validate_params(SUB_ISSUE_ADD_PARAMETER_SCHEMA, params)
    )
    assert [problem["path"] for problem in problems] == ["owner"]


def test_sub_issue_add_params_check_passes_a_plain_call() -> None:
    params = _params()
    assert (
        params_errors(_ADD_OP_ID, params, validate_params(SUB_ISSUE_ADD_PARAMETER_SCHEMA, params))
        == []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("repository", ["acme/widgets", "acme/elsewhere"])
async def test_sub_issue_move_posts_replace_parent(repository: str) -> None:
    """The move does what ``replace_parent=true`` did, also from another repository."""
    parent_payload = {"number": 100, "sub_issues_summary": {"total": 1}}
    connector = _RecordingConnector(_child(), parent_payload, parent=_old_parent(repository))
    result = await _move(connector)
    assert connector.get_calls == [_CHILD_PATH]
    assert connector.post_calls == [
        {
            "path": _LINK_PATH,
            "verb": "POST",
            "json": {"sub_issue_id": 987654, "replace_parent": True},
        }
    ]
    assert result == {
        "parent": parent_payload,
        "parent_number": 100,
        "sub_issue_number": 200,
        "sub_issue_id": 987654,
        "status": "moved",
    }


@pytest.mark.asyncio
async def test_sub_issue_move_refuses_another_repository() -> None:
    connector = _RecordingConnector(_child(), {"number": 100})
    with pytest.raises(TicketWriteScopeError, match="not the repository of target"):
        await _move(connector, repo="other")
    assert connector.get_calls == []
    assert connector.post_calls == []


@pytest.mark.asyncio
async def test_sub_issue_move_refuses_a_pull_request_as_child() -> None:
    connector = _RecordingConnector(_child(pull_request={"url": "x"}), {"number": 100})
    with pytest.raises(TicketWriteScopeError, match="pull request"):
        await _move(connector)
    assert connector.post_calls == []


@pytest.mark.asyncio
async def test_sub_issue_add_refuses_another_repository() -> None:
    connector = _RecordingConnector(_child(), {"number": 100})
    with pytest.raises(TicketWriteScopeError, match="not the repository of target"):
        await sub_issue_add_composite(
            operator=_make_operator(),
            target=_TARGET,
            params={**_params(), "repo": "other"},
            connector=connector,  # type: ignore[arg-type]
        )
    assert connector.get_calls == []
    assert connector.post_calls == []


@pytest.mark.asyncio
async def test_sub_issue_add_refuses_a_target_without_a_repository() -> None:
    connector = _RecordingConnector(_child(), {"number": 100})
    bare = SimpleNamespace(name="gh-org", host="api.github.com", extras={})
    with pytest.raises(TicketWriteScopeError, match="names no repository"):
        await _link(connector, target=bare)
    assert connector.post_calls == []


@pytest.mark.asyncio
async def test_sub_issue_add_refuses_a_child_from_another_repository() -> None:
    """A moved issue answers from its new repository; MEHO must not link it."""
    moved = _child(repository_url="https://api.github.com/repos/acme/elsewhere")
    connector = _RecordingConnector(moved, {"number": 100})
    with pytest.raises(TicketWriteScopeError, match="not an issue of acme/widgets"):
        await _link(connector)
    assert connector.post_calls == []


@pytest.mark.asyncio
async def test_sub_issue_add_refuses_a_child_without_a_repository_url() -> None:
    connector = _RecordingConnector(_child(repository_url=None), {"number": 100})
    with pytest.raises(TicketWriteScopeError, match="unknown repository"):
        await _link(connector)
    assert connector.post_calls == []


@pytest.mark.asyncio
async def test_sub_issue_add_refuses_a_pull_request_as_child() -> None:
    connector = _RecordingConnector(_child(pull_request={"url": "x"}), {"number": 100})
    with pytest.raises(TicketWriteScopeError, match="pull request"):
        await _link(connector)
    assert connector.post_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [None, "987654", True])
async def test_sub_issue_add_refuses_a_child_without_a_database_id(bad_id: object) -> None:
    connector = _RecordingConnector(_child(id=bad_id), {"number": 100})
    with pytest.raises(TicketWriteScopeError, match="no database id"):
        await _link(connector)
    assert connector.post_calls == []


@pytest.mark.asyncio
async def test_sub_issue_add_failed_child_read_writes_nothing() -> None:
    connector = _RecordingConnector(_http_error(404), {"number": 100})
    with pytest.raises(httpx.HTTPStatusError):
        await _link(connector)
    assert connector.post_calls == []


@pytest.mark.asyncio
async def test_sub_issue_add_propagates_http_error() -> None:
    """A 422 from GitHub propagates for the dispatcher to map, when the child has no parent."""
    connector = _RecordingConnector(_child(), _http_error(422))
    with pytest.raises(httpx.HTTPStatusError):
        await _link(connector)
    assert connector.get_calls == [_CHILD_PATH, _PARENT_PATH, _PARENT_PATH]


class _LinkedInTheMeantime(_RecordingConnector):
    """The child has no parent at MEHO's read; another caller links it before the write."""

    def __init__(self) -> None:
        super().__init__(_child(), _http_error(422))
        self.parents: list[Any] = [_http_error(404), _old_parent("acme/widgets")]

    async def _get_json(
        self, target: Any, path: str, *, operator: Operator, params: Any = None
    ) -> Any:
        if path.endswith("/parent"):
            self._parent = self.parents.pop(0)
        return await super()._get_json(target, path, operator=operator, params=params)


@pytest.mark.asyncio
async def test_sub_issue_add_names_a_parent_linked_in_the_meantime() -> None:
    connector = _LinkedInTheMeantime()
    with pytest.raises(SubIssueHasParentError) as caught:
        await _link(connector)
    text = str(caught.value)
    assert "got a parent in the meantime" in text
    assert "acme/widgets#50" in text
    assert "gh.composite.sub_issue_move" in text
    assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)
