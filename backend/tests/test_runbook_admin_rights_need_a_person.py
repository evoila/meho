# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A service login with the ``tenant_admin`` role gets no admin view of runbooks.

On REST, MCP and the console it lists and ends only its own runs, and it
reads a template only after its own run of it has ended, the same as an
operator. A person who is an admin keeps the wider rights: see
``test_rest_role_checks_platform_admin_runbooks.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole, is_admin_person
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import RunbookRunStepState, RunbookTemplate
from tests import test_ui_runbook_authoring_needs_a_person as console
from tests._policy_doors_helpers import doors_env, seed_tenant
from tests._shared_role_check_logins import Login, rest
from tests.test_mcp_door_platform_admin import (
    _OTHER_PERSON,
    _TEMPLATE,
    _refusal,
    _result,
    _start_run,
)
from tests.test_ui_runbooks_lifecycle import (
    _bff_env,  # noqa: F401  (autouse fixture)
    _ui_operator_role,  # noqa: F401  (autouse fixture)
)

_RUNS = "/api/v1/runbooks/runs"
_TEMPLATE_ROUTE = f"/api/v1/runbooks/templates/{_TEMPLATE}"


@pytest.fixture
def _doors(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with doors_env(monkeypatch):
        seed_tenant()
        yield


def _service_admin() -> Login:
    return Login("Admins", column="service_login")


def _state(run_id: str) -> str:
    runs = rest(Login("Admins"), "GET", _RUNS).json()["items"]
    return str(next(run["state"] for run in runs if run["run_id"] == run_id))


# -- REST -------------------------------------------------------------------------


@pytest.mark.usefixtures("_doors")
def test_rest_a_service_admin_sees_and_ends_no_run_of_another_person() -> None:
    run_id = _start_run()
    login = _service_admin()

    every_run = rest(login, "GET", _RUNS)
    of_the_person = rest(login, "GET", _RUNS, params={"assignee": _OTHER_PERSON})
    ended = rest(login, "POST", f"{_RUNS}/{run_id}/abort", json={"reason": "clean up"})
    template = rest(login, "GET", _TEMPLATE_ROUTE)
    pinned = rest(login, "GET", _TEMPLATE_ROUTE, params={"version": 1})
    missing = rest(login, "GET", "/api/v1/runbooks/templates/no-such-template")

    assert (every_run.status_code, every_run.json()["items"]) == (200, [])
    assert (of_the_person.status_code, of_the_person.json()["items"]) == (200, [])
    assert ended.status_code == 403, ended.text
    assert "is not the assignee of run" in ended.json()["detail"]
    assert _state(run_id) == "in_progress"
    for answer in (template, pinned, missing):
        assert (answer.status_code, answer.json()) == (403, {"detail": "opacity_floor"})


@pytest.mark.usefixtures("_doors")
def test_rest_a_service_admin_ends_its_own_run_and_then_reads_the_template() -> None:
    run_id = _start_run(_service_admin().sub)
    login = _service_admin()

    listed = rest(login, "GET", _RUNS).json()["items"]
    ended = rest(login, "POST", f"{_RUNS}/{run_id}/abort", json={"reason": "clean up"})
    template = rest(login, "GET", _TEMPLATE_ROUTE)

    assert [run["run_id"] for run in listed] == [run_id]
    assert ended.status_code == 200, ended.text
    assert template.status_code == 200, template.text


# -- MCP --------------------------------------------------------------------------


@pytest.mark.usefixtures("_doors")
def test_mcp_a_service_admin_sees_and_ends_no_run_of_another_person() -> None:
    run_id = _start_run()
    login = _service_admin()

    listed = _result(login.call("meho_runbook_list_runs", {"assignee": _OTHER_PERSON}))
    ended = _refusal(login.call("meho_runbook_abort", {"run_id": run_id, "reason": "clean up"}))
    template = _refusal(login.call("meho_runbook_show_template", {"template_slug": _TEMPLATE}))

    assert listed == {"runs": []}
    assert "is not the assignee of run" in ended
    assert _state(run_id) == "in_progress"
    assert "opacity_floor" in template


# -- console ----------------------------------------------------------------------


def _seed_console_run() -> uuid.UUID:
    """A run of another person (``op-42``) that stands at its first step."""
    run_id = console._seed()

    async def _first_step() -> None:
        async with get_sessionmaker()() as session, session.begin():
            template = (
                await session.execute(
                    select(RunbookTemplate).where(RunbookTemplate.slug == console._PUBLISHED)
                )
            ).scalar_one()
            step_id = template.steps[0]["id"]
            session.add(RunbookRunStepState(run_id=run_id, step_id=step_id, state="in_progress"))

    asyncio.run(_first_step())
    return run_id


def _console_answers(run_id: uuid.UUID, **login: Any) -> dict[str, Any]:
    session_id, jwks = console._session(**login)
    pages: dict[str, tuple[str, str, dict[str, str] | None]] = {
        "runs": ("GET", "/ui/runbooks/runs?assignee=op-42", None),
        "run": ("GET", f"/ui/runbooks/runs/{run_id}", None),
        "template": ("GET", f"/ui/runbooks/{console._PUBLISHED}", None),
        "abort": ("POST", f"/ui/runbooks/runs/{run_id}/abort", {"reason": "clean up"}),
    }
    return {name: console._send(session_id, jwks, page) for name, page in pages.items()}


def _run_row() -> tuple[str, str, str]:
    """The seeded run: id, assignee and state."""
    [row] = asyncio.run(console._state())["runs"]
    return row


def test_console_a_service_admin_sees_and_ends_no_run_of_another_person() -> None:
    run_id = _seed_console_run()
    before = _run_row()

    got = _console_answers(run_id, kind="service")

    assert got["runs"].status_code == 200
    assert str(run_id) not in got["runs"].text
    assert got["run"].status_code == 404
    assert "restricted" in got["template"].text.lower()
    assert _run_row() == before
    assert before[2] == "in_progress"


def test_console_a_person_who_is_an_admin_ends_the_run_of_another_person() -> None:
    run_id = _seed_console_run()

    got = _console_answers(run_id)

    assert str(run_id) in got["runs"].text
    assert got["run"].status_code == 200
    assert got["abort"].status_code == 200, got["abort"].text
    assert _run_row()[2] == "abandoned"


# -- the rule ---------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(PrincipalKind))
@pytest.mark.parametrize("role", list(TenantRole))
@pytest.mark.parametrize("tenant_chosen", [True, False])
def test_only_a_person_with_the_admin_role_in_a_chosen_tenant_is_an_admin_person(
    kind: PrincipalKind, role: TenantRole, tenant_chosen: bool
) -> None:
    operator = Operator(
        sub="login-1",
        raw_jwt="x",
        tenant_id=uuid.uuid4(),
        tenant_role=role,
        principal_kind=kind,
        tenant_chosen=tenant_chosen,
    )
    expected = kind is PrincipalKind.USER and role is TenantRole.TENANT_ADMIN and tenant_chosen
    assert is_admin_person(operator) is expected
