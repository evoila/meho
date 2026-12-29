# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/pickers/{kind}``: who sees which record, what an option holds, and errors.

The sessions hold real signed access tokens. The keyboard and the look of the field
are tested in a browser (``tests/browser/pickers_browser.py``).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.operator import RoleGroup, TenantRole
from meho_backplane.auth.tenant_people import (
    GroupPeople,
    PeopleNotReadError,
    Person,
    TenantPeople,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    AgentPrincipal,
    CheckDashboard,
    EndpointDescriptor,
    Sensor,
    ServicePrincipalReadScope,
    Target,
    Tenant,
    TenantOperationSetting,
)
from meho_backplane.policy import explain_logins
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.paths import templates_dir
from meho_backplane.ui.routes import pickers
from meho_backplane.ui.templating import get_templates
from tests._console_app import console_app, console_app_guard  # noqa: F401
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_ui_operator_read_floor import _bff_env  # noqa: F401

_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_WORD = {_A: "amber", _B: "cobalt"}
_KINDS = (
    "targets",
    "operations",
    "connectors",
    "agents",
    "principals",
    "sensors",
    "dashboards",
)
_SECRET = "made-up-password-5521"
_KEY = make_rsa_keypair("kid-pickers")
_NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _operation(op_id: str, tenant: uuid.UUID | None, impl: str, **more: Any) -> EndpointDescriptor:
    return EndpointDescriptor(
        tenant_id=tenant,
        product=impl.split("-")[0],
        version="1.x",
        impl_id=impl,
        op_id=op_id,
        source_kind="ingested",
        method="GET",
        path=f"/{op_id}",
        **{"summary": f"Reads {op_id}", "is_enabled": True, "llm_instructions": _notes()} | more,
    )


def _notes() -> dict[str, str]:
    return {"when_to_use": _SECRET}


def _target(name: str, tenant: uuid.UUID, **more: Any) -> Target:
    return Target(
        **{
            "id": uuid.uuid4(),
            "tenant_id": tenant,
            "name": name,
            "product": "vault",
            "host": f"{_SECRET}.example.test",
            "secret_ref": f"kv/{_SECRET}",
            "notes": _SECRET,
        }
        | more
    )


def _agent(name: str, tenant: uuid.UUID, *, enabled: bool = True) -> AgentDefinition:
    return AgentDefinition(
        tenant_id=tenant,
        name=name,
        identity_ref=f"agent:{name}",
        model_tier="standard",
        system_prompt=_SECRET,
        turn_budget=5,
        enabled=enabled,
        created_by_sub="made-up-admin",
    )


def _principal(name: str, tenant: uuid.UUID, *, revoked: bool = False) -> AgentPrincipal:
    return AgentPrincipal(
        tenant_id=tenant,
        name=name,
        keycloak_client_id=f"agent:{name}",
        keycloak_internal_id=_SECRET,
        owner_sub="made-up-admin",
        created_by_sub="made-up-admin",
        revoked=revoked,
    )


def _sensor(name: str, tenant: uuid.UUID) -> Sensor:
    return Sensor(
        id=uuid.uuid4(),
        tenant_id=tenant,
        name=name,
        connector_id="made-rest-1.x",
        op_id="made.item.read",
        params={"note": _SECRET},
        assertion={"select": {"path": "$.a"}, "compare": {"type": "truthy"}},
        cadence_kind="interval",
        interval_seconds=60,
        timezone="UTC",
        severity="critical",
        last_value=_SECRET,
        identity_sub="__sensor__",
        created_by_sub="made-up-admin",
    )


def _dashboard(name: str, tenant: uuid.UUID, description: str | None = None) -> CheckDashboard:
    return CheckDashboard(
        id=uuid.uuid4(),
        tenant_id=tenant,
        name=name,
        description=description,
        notify_email=f"{_SECRET}@example.test",
        notify_min_state="critical",
        created_by_sub="made-up-admin",
    )


def _save(*rows: Any) -> None:
    async def run() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(rows)

    asyncio.run(run())


@pytest.fixture
def records(_bff_env: None) -> None:  # noqa: F811
    """One record of each kind in each of two tenants."""
    _save(*(Tenant(id=t, slug=w, name=w) for t, w in _WORD.items()))
    for tenant, word in _WORD.items():
        _save(
            _target(f"{word}-one", tenant),
            _operation(f"{word}.item.read", tenant, f"{word}-rest"),
            _agent(f"{word}-triage", tenant),
            _principal(f"{word}-triage", tenant),
            _sensor(f"{word}-disk", tenant),
            _dashboard(f"{word}-board", tenant),
        )


def _get(
    kind: str,
    *,
    tenant: uuid.UUID = _A,
    role: TenantRole = TenantRole.OPERATOR,
    login: str | None = None,
    **params: str,
) -> httpx.Response:
    sub = f"login-{login}"
    token = mint_token(
        _KEY,
        sub=sub,
        tenant_id=str(tenant),
        tenant_role=role.value,
        principal_kind=login,
        extra_claims={"azp": f"{sub}-client"} if login else None,
    )

    async def session() -> uuid.UUID:
        async with get_sessionmaker()() as db, db.begin():
            row = await create_session(
                db,
                operator_sub=sub,
                tenant_id=tenant,
                access_token=token,
                refresh_token="made-up-refresh-token",
                lifetime=timedelta(hours=1),
            )
            return row.id

    session_id = asyncio.run(session())
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(_KEY))
        client = TestClient(console_app(), follow_redirects=False)
        client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
        return client.get(f"/ui/pickers/{kind}", params=params)


def _page(kind: str, **more: Any) -> dict[str, Any]:
    response = _get(kind, **more)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert _SECRET not in response.text
    page: dict[str, Any] = response.json()
    assert set(page) == {"options", "complete"}
    assert all(set(option) == {"id", "name", "detail"} for option in page["options"])
    return page


def _names(kind: str, **more: Any) -> list[str]:
    return [option["name"] for option in _page(kind, **more)["options"]]


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("tenant", [_A, _B])
def test_each_tenant_gets_its_own_records_only(records: None, kind: str, tenant: uuid.UUID) -> None:
    own, other = _WORD[tenant], _WORD[_B if tenant == _A else _A]

    (name,) = _names(kind, tenant=tenant)
    assert own in name
    assert _names(kind, tenant=tenant, q=other) == []


@pytest.mark.parametrize("kind", ["targets", "agents", "sensors", "dashboards"])
def test_the_id_of_another_tenant_finds_nothing(records: None, kind: str) -> None:
    (option,) = _page(kind, tenant=_B)["options"]

    assert _page(kind, tenant=_B, q=option["id"])["options"] == [option]
    assert _page(kind, tenant=_A, q=option["id"])["options"] == []


@pytest.mark.parametrize("kind", _KINDS)
def test_a_reader_is_refused(records: None, kind: str) -> None:
    response = _get(kind, role=TenantRole.READ_ONLY)

    assert (response.status_code, response.json()) == (403, {"detail": "operator_required"})


def _scope(*entries: dict[str, object]) -> None:
    _save(
        ServicePrincipalReadScope(
            tenant_id=_A,
            principal_sub="login-service",
            entries=list(entries),
            set_by_sub="made-up-admin",
            set_at=_NOW,
        )
    )


def test_a_service_login_gets_the_targets_of_its_read_scope_only(records: None) -> None:
    hidden = _target("amber-two", _A)
    hidden_id = str(hidden.id)
    _save(hidden)
    assert _names("targets", login="service") == ["amber-one", "amber-two"]

    _scope({"target_name_pattern": "amber-one"})

    assert _names("targets", login="service") == ["amber-one"]
    assert _names("targets", login="service", q=hidden_id) == []
    assert _names("targets") == ["amber-one", "amber-two"], "a person has no read scope"


def test_a_read_scope_that_covers_no_target_offers_none(records: None) -> None:
    _scope({"no_target": True})

    assert _names("targets", login="service") == []


def test_records_that_are_gone_are_not_offered(records: None) -> None:
    _save(_target("amber-deleted", _A, deleted_at=_NOW), _principal("amber-old", _A, revoked=True))

    assert _names("targets") == ["amber-one"]
    assert _names("principals") == ["agent:amber-triage"]


def test_an_agent_that_is_off_says_so(records: None) -> None:
    _save(_agent("amber-off", _A, enabled=False))

    details = {o["name"]: o["detail"] for o in _page("agents")["options"]}
    assert details == {
        "amber-off": "disabled · agent:amber-off",
        "amber-triage": "agent:amber-triage",
    }


def test_sensors_and_dashboards_say_what_they_are(records: None) -> None:
    _save(_dashboard("amber-web", _A, "Web shop"), _dashboard("amber-long", _A, "x" * 5000))

    (sensor,) = _page("sensors", q="made.item")["options"]
    assert (sensor["name"], sensor["detail"]) == ("amber-disk", "made-rest-1.x · made.item.read")
    details = {o["name"]: o["detail"] for o in _page("dashboards")["options"]}
    assert (details["amber-web"], details["amber-board"]) == ("Web shop", "")
    assert len(details["amber-long"]) < 500
    assert _names("dashboards", q="shop web") == ["amber-web"]


def test_time_zones_are_found_by_any_word_and_say_their_offset(records: None) -> None:
    first = _page("timezones")
    assert (first["options"][0]["name"], first["complete"]) == ("UTC", False)
    assert first["options"][0]["detail"] == "UTC+00:00"
    assert _page("timezones", q="tokyo")["options"] == [
        {"id": "Asia/Tokyo", "name": "Asia/Tokyo", "detail": "UTC+09:00"}
    ]
    assert _names("timezones", q="new york") == ["America/New_York"]
    assert _names("timezones", q="America/New_York") == ["America/New_York"]
    for nothing in ("%", "../etc", "<b>", "🙂"):
        assert _names("timezones", q=nothing) == []
    assert _get("timezones", role=TenantRole.READ_ONLY).status_code == 403


def test_operations_are_those_a_call_can_find(records: None) -> None:
    _save(
        _operation("amber.item.off", _A, "amber-rest", is_enabled=False),
        _operation("shared.item.read", None, "shared-rest", summary=None),
        _operation("shared.item.off", None, "shared-rest"),
        # The tenant has its own copy of this connector, so the built-in rows do not count.
        _operation("amber.built.in", None, "amber-rest"),
        TenantOperationSetting(
            tenant_id=_A,
            product="shared",
            version="1.x",
            impl_id="shared-rest",
            op_id="shared.item.off",
            enabled=False,
            set_by_sub="made-up-admin",
            set_at=_NOW,
        ),
    )

    assert _page("operations")["options"] == [
        {
            "id": "amber.item.read",
            "name": "amber.item.read",
            "detail": "amber-rest-1.x · Reads amber.item.read",
        },
        {"id": "shared.item.read", "name": "shared.item.read", "detail": "shared-rest-1.x"},
    ]
    assert _names("operations", connector_id="shared-rest-1.x") == ["shared.item.read"]
    assert _names("operations", connector_id="cobalt-rest-1.x") == []
    assert _names("connectors") == ["amber-rest-1.x", "shared-rest-1.x"]


def test_operations_of_a_connector_whose_code_is_gone_are_not_offered(
    records: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def missing(*_: object, **__: object) -> set[tuple[uuid.UUID | None, str, str, str]]:
        return {(None, "shared", "1.x", "shared-rest"), (_A, "gone", "1.x", "gone-rest")}

    _save(
        _operation("shared.item.read", None, "shared-rest"),
        _operation("gone.item.read", _A, "gone-rest"),
    )
    assert len(_names("operations")) == 3
    monkeypatch.setattr(pickers, "code_missing_connectors", missing)

    assert _names("operations") == ["amber.item.read"]


def test_every_word_counts_and_the_start_of_a_name_comes_first(records: None) -> None:
    _save(*(_target(n, _A) for n in ("a-core-vc", "core-vc", "core-db", "CORE-VC-2")))

    assert _names("targets", q="core") == ["CORE-VC-2", "core-db", "core-vc", "a-core-vc"]
    assert _names("targets", q=" vc  CORE ") == ["CORE-VC-2", "a-core-vc", "core-vc"]
    assert _names("connectors", q="REST amber") == ["amber-rest-1.x"]
    # A repeated word counts once, and the search takes the first twelve words.
    assert _names("targets", q="core " * 30 + "db") == ["core-db"]
    assert len(pickers._words(" ".join(map(str, range(100))))) == 12


def test_signs_of_a_query_language_are_plain_text(records: None) -> None:
    texts = ("%", "_", "\\", "' OR 1=1 --", "<b>", "🙂")

    found = {(kind, text): _names(kind, q=text) for kind in _KINDS for text in texts}
    assert {key: names for key, names in found.items() if names} == {}


@pytest.mark.parametrize("kind", _KINDS)
def test_at_most_fifty_and_the_answer_says_when_there_are_more(records: None, kind: str) -> None:
    make = {
        "targets": lambda n: _target(f"many-{n:02}", _A),
        "agents": lambda n: _agent(f"many-{n:02}", _A),
        "principals": lambda n: _principal(f"many-{n:02}", _A),
        "operations": lambda n: _operation(f"many-{n:02}", _A, "amber-rest"),
        "connectors": lambda n: _operation("x.read", _A, f"many{n:02}-rest"),
        "sensors": lambda n: _sensor(f"many-{n:02}", _A),
        "dashboards": lambda n: _dashboard(f"many-{n:02}", _A),
    }[kind]
    _save(*(make(n) for n in range(50)))

    whole = _page(kind, q="many")
    assert (len(whole["options"]), whole["complete"]) == (50, True)

    _save(make(50))
    cut = _page(kind, q="many")
    assert (len(cut["options"]), cut["complete"]) == (50, False)
    assert cut["options"] == whole["options"]
    few = _page(kind, q="many", limit="3")
    assert (few["options"], few["complete"]) == (whole["options"][:3], False)


@pytest.mark.parametrize(
    ("kind", "params"),
    [
        ("planets", {}),
        ("targets", {"limit": "51"}),
        ("targets", {"limit": "0"}),
        ("targets", {"limit": "many"}),
        ("targets", {"q": "x" * 201}),
        ("targets", {"q": "a\x00b"}),
        ("operations", {"connector_id": "a\x00b"}),
        ("operations", {"connector_id": "x" * 257}),
    ],
)
def test_a_question_that_makes_no_sense_is_422(
    records: None, kind: str, params: dict[str, str]
) -> None:
    assert _get(kind, **params).status_code == 422


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize(
    "error", [OperationalError(_SECRET, {}, Exception(_SECRET)), OSError(_SECRET), None]
)
def test_a_failed_read_is_503_and_never_an_empty_list(
    records: None, monkeypatch: pytest.MonkeyPatch, kind: str, error: Exception | None
) -> None:
    def fail() -> None:
        raise error or NoTargetViewError

    monkeypatch.setattr(pickers, "get_sessionmaker", fail)
    with capture_logs() as logs:
        response = _get(kind, q="typed-text")

    assert (response.status_code, response.json()) == (503, {"detail": "picker_unavailable"})
    assert response.headers["cache-control"] == "no-store"
    (line,) = [entry for entry in logs if entry["event"] == "ui_picker_unavailable"]
    assert _SECRET not in str(logs)
    assert "typed-text" not in str(line)


def test_a_read_scope_that_cannot_be_read_is_503(
    records: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(_: object) -> None:
        raise OperationalError("select", {}, Exception("down"))

    monkeypatch.setattr(pickers, "read_node_visibility", fail)

    assert _get("targets", login="service").status_code == 503


def test_the_macro_escapes_and_every_form_names_a_known_kind() -> None:
    module = get_templates().env.get_template("_picker.html").module
    drawn = str(module.picker("targets", connector_field='x" onfocus="y'))  # type: ignore[attr-defined]
    assert 'onfocus="' not in drawn

    used = {
        kind
        for path in templates_dir().rglob("*.html")
        if path.name != "_picker.html"
        for kind in re.findall(r'\{\{ picker\("(\w+)"', path.read_text(encoding="utf-8"))
    }
    # "people" comes from Keycloak and has its own tests, at the end.
    assert used == {*_KINDS, "people", "timezones"}


# --- people, read from Keycloak -------------------------------------------------


def _people_of(monkeypatch: pytest.MonkeyPatch, *usernames: str) -> AsyncMock:
    people = tuple(
        Person(
            id=f"id-of-{name}",
            username=name,
            name=_SECRET,
            enabled=True,
            service_login=False,
            several_groups=False,
            own_values=False,
        )
        for name in usernames
    )
    groups = dict.fromkeys(RoleGroup, ())
    groups[next(iter(RoleGroup))] = (GroupPeople(path="/made-up", people=people),)
    reader = AsyncMock(return_value=TenantPeople(by_role=groups, no_access=(), platform_admins=()))
    monkeypatch.setattr(explain_logins, "read_tenant_people", reader)
    return reader


@pytest.mark.parametrize("tenant", [_A, _B])
def test_an_admin_finds_the_people_of_the_own_tenant(
    records: None, monkeypatch: pytest.MonkeyPatch, tenant: uuid.UUID
) -> None:
    reader = _people_of(monkeypatch, "ada", "adam", "berta")
    admin = {"tenant": tenant, "role": TenantRole.TENANT_ADMIN}

    assert _names("people", **admin) == ["ada", "adam", "berta"]
    assert _names("people", q="ADA", **admin) == ["ada", "adam"]
    # The form shows the name of the id that it holds.
    assert _names("people", q="id-of-berta", **admin) == ["berta"]
    assert _page("people", limit="2", **admin)["complete"] is False
    assert {call.args[0] for call in reader.await_args_list} == {tenant}
    # Only a platform admin may learn who the platform admins are.
    assert {call.kwargs["show_platform_admins"] for call in reader.await_args_list} == {False}


@pytest.mark.parametrize(
    ("role", "login"), [(TenantRole.OPERATOR, None), (TenantRole.TENANT_ADMIN, "service")]
)
def test_only_an_admin_who_is_a_person_gets_people(
    records: None, monkeypatch: pytest.MonkeyPatch, role: TenantRole, login: str | None
) -> None:
    reader = _people_of(monkeypatch, "ada")
    response = _get("people", role=role, login=login)

    assert response.status_code == 403
    assert "ada" not in response.text
    reader.assert_not_awaited()


def test_people_that_cannot_be_read_are_503_and_not_an_empty_list(
    records: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _people_of(monkeypatch).side_effect = PeopleNotReadError("not_set_up")
    response = _get("people", role=TenantRole.TENANT_ADMIN)

    assert (response.status_code, response.json()) == (503, {"detail": "picker_unavailable"})
