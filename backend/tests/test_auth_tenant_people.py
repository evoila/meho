# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who is in which role group of a tenant (:mod:`meho_backplane.auth.tenant_people`).

The groups and their members come from a small fake Keycloak (respx). A
read that is not complete raises; it never gives a part of the list.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
import respx
from fastapi import HTTPException
from structlog.testing import capture_logs

from meho_backplane.auth import tenant_admins, tenant_people
from meho_backplane.auth.jwt import _extract_tenants, _start_tenant
from meho_backplane.auth.operator import PrincipalKind, RoleGroup
from meho_backplane.auth.tenant_admins import RealmGroup
from meho_backplane.auth.tenant_people import (
    NO_ACCESS,
    PeopleNotReadError,
    Person,
    TenantPeople,
    read_tenant_people,
    role_of_group,
)
from meho_backplane.settings import get_settings
from tests.test_auth_tenant_admins import (  # noqa: F401 -- the fixtures apply by import
    _ADMIN,
    _OTHER_TENANT,
    _TENANT,
    _TOKEN,
    _admin_client_env,
    _admins_group,
    _group,
    _mount,
    _operators_group,
    _platform_group,
    _settings_env,
    _user,
)

_SECRET = "made-up-admin-secret"


async def _read(
    groups: list[dict[str, Any]] | httpx.Response,
    members: dict[str, list[dict[str, Any]]],
    children: dict[str, list[dict[str, Any]]] | None = None,
    *,
    show_platform_admins: bool = True,
) -> TenantPeople:
    with respx.mock(assert_all_called=False) as mock:
        _mount(mock, groups, members, children)
        return await read_tenant_people(_TENANT, show_platform_admins=show_platform_admins)


def _names(people: TenantPeople, kind: RoleGroup) -> list[str]:
    return [person.username for group in people.by_role[kind] for person in group.people]


def _only(people: TenantPeople, kind: RoleGroup) -> Person:
    ((person,),) = [group.people for group in people.by_role[kind]]
    return person


async def test_each_person_is_under_the_role_of_their_group() -> None:
    people = await _read(
        [_admins_group(), _operators_group(), _platform_group(), _group("g-other")],
        {
            "g-admins": [_user("zoe"), {**_user("Adam"), "firstName": "Adam", "lastName": "One"}],
            "g-operators": [_user("olga")],
            "g-platform": [_user("pat")],
        },
    )
    assert _names(people, RoleGroup.ADMINS) == ["Adam", "zoe"]
    assert people.by_role[RoleGroup.ADMINS][0].people[0].name == "Adam One"
    assert _names(people, RoleGroup.OPERATORS) == ["olga"]
    assert people.by_role[RoleGroup.READERS] == ()
    assert [p.username for g in people.platform_admins for p in g.people] == ["pat"]
    assert people.no_access == ()


@pytest.mark.parametrize("show", [True, False])
async def test_platform_admins_are_in_no_group_of_the_answer_unless_asked_for(show: bool) -> None:
    retired = _group("MEHO-Approvers", {"meho_tenant": [f"{_TENANT}:main:Approvers"]})
    own_value = {**_user("own-value"), "attributes": {"platform_admin": ["True"]}}
    people = await _read(
        # The platform group is the last one: every group is read before one is left out.
        [_admins_group(), _operators_group(), retired, _platform_group()],
        {
            "g-admins": [_user("first-admin"), _user("adam")],
            "g-operators": [own_value, _user("olga")],
            "MEHO-Approvers": [_user("petra"), _user("anna")],
            "g-platform": [_user("first-admin"), _user("petra")],
        },
        show_platform_admins=show,
    )
    hidden = ("first-admin", "own-value", "petra")
    assert [name in repr(people) for name in hidden] == [show] * len(hidden)
    assert bool(people.platform_admins) is show
    assert _names(people, RoleGroup.ADMINS) == (["adam", "first-admin"] if show else ["adam"])
    assert _names(people, RoleGroup.OPERATORS) == (["olga", "own-value"] if show else ["olga"])
    assert "anna" in repr(people.no_access)


async def test_platform_admins_from_a_realm_role_give_no_list_without_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JWT_PLATFORM_ADMIN_ROLE_NAME", "made-up-role")
    get_settings.cache_clear()
    groups, members = [_admins_group()], {"g-admins": [_user("adam")]}
    with pytest.raises(PeopleNotReadError) as raised:
        await _read(groups, members, show_platform_admins=False)
    assert raised.value.reason == "platform_admins_not_known"
    assert _names(await _read(groups, members), RoleGroup.ADMINS) == ["adam"]


async def test_the_groups_of_another_tenant_are_neither_shown_nor_read() -> None:
    other = {**_admins_group(_OTHER_TENANT), "id": "g-other-admins"}
    with respx.mock(assert_all_called=False) as mock:
        _mount(mock, [_admins_group(), other], {"g-admins": [_user("adam")]})
        route = mock.get(f"{_ADMIN}/groups/g-other-admins/members").respond(
            200, json=[_user("person-of-the-other-tenant")]
        )
        people = await read_tenant_people(_TENANT, show_platform_admins=True)
    assert "person-of-the-other-tenant" not in repr(people)
    assert not route.called


async def test_a_sub_group_takes_the_role_of_its_parent() -> None:
    people = await _read(
        [{**_operators_group(), "subGroupCount": 1}],
        {"g-operators": [], "g-night": [_user("nina")]},
        {"g-operators": [{**_group("g-night"), "path": "/MEHO-Operators/Night"}]},
    )
    paths = {g.path: [p.username for p in g.people] for g in people.by_role[RoleGroup.OPERATORS]}
    assert paths == {"g-operators": [], "/MEHO-Operators/Night": ["nina"]}


async def test_the_notes_of_a_person() -> None:
    people = await _read(
        [_admins_group(), _operators_group()],
        {
            "g-admins": [_user("two-groups")],
            "g-operators": [
                _user("two-groups"),
                _user("turned-off", enabled=False),
                _user("service-account-demo"),
                {**_user("own-value"), "attributes": {"tenant_role": ["tenant_admin"]}},
                {**_user("plain"), "attributes": {"phone": ["made up"]}},
            ],
        },
    )
    by_name = {p.username: p for g in people.by_role[RoleGroup.OPERATORS] for p in g.people}
    noted = {
        name: (p.several_groups, not p.enabled, p.service_login, p.own_values)
        for name, p in by_name.items()
    }
    assert noted == {
        "two-groups": (True, False, False, False),
        "turned-off": (False, True, False, False),
        "service-account-demo": (False, False, True, False),
        "own-value": (False, False, False, True),
        "plain": (False, False, False, False),
    }
    assert _only(people, RoleGroup.ADMINS).several_groups


async def test_the_people_of_a_retired_group_have_no_access() -> None:
    retired = {
        **_group(
            "g-old",
            {
                "tenant_id": [str(_TENANT)],
                "tenant_role": ["operator"],
                "meho_tenant": [f"{_TENANT}:main:SA-Operators"],
            },
        ),
        "path": "/MEHO-SA-Operators",
    }
    people = await _read([retired], {"g-old": [_user("sam")]})
    assert people.by_role[RoleGroup.OPERATORS] == ()
    assert [(g.path, g.people[0].username) for g in people.no_access] == [
        ("/MEHO-SA-Operators", "sam")
    ]


_FLAT = {"tenant_id": [str(_TENANT)], "tenant_role": ["operator"]}


@pytest.mark.parametrize(
    ("path", "attributes", "role"),
    [
        ("/MEHO-Operators", _FLAT, RoleGroup.OPERATORS),
        ("/MEHO-Approvers", {**_FLAT, "tenant_role": ["read_only"]}, NO_ACCESS),
        ("/MEHO-SA-Operators/Night", _FLAT, NO_ACCESS),
        ("/x", {**_FLAT, "tenant_role": ["boss"]}, NO_ACCESS),
        ("/x", {**_FLAT, "tenant_role": []}, NO_ACCESS),
        ("/x", {**_FLAT, "tenant_role": "operator"}, NO_ACCESS),
        ("/x", {**_FLAT, "tenant_role": ["operator", "tenant_admin"]}, NO_ACCESS),
        ("/x", {**_FLAT, "tenant_id": [str(_TENANT), str(_OTHER_TENANT)]}, NO_ACCESS),
        ("/x", {**_FLAT, "tenant_id": [str(_OTHER_TENANT)]}, None),
        ("/x", {**_FLAT, "tenant_id": ["not-a-uuid"]}, None),
        ("/x", {"meho_tenant": [f"{_TENANT}:main:Readers"]}, RoleGroup.READERS),
        ("/x", {"meho_tenant": [f"{_TENANT}:main:readers"]}, NO_ACCESS),
        ("/x", {"meho_tenant": [f"{_TENANT}:main:Readers", f"{_TENANT}:main:Admins"]}, NO_ACCESS),
        ("/x", {"meho_tenant": [f"{_TENANT}:main:Admins", f"{_TENANT}:lab:Admins"]}, NO_ACCESS),
        # No good entry: sign-in reads the flat values, unless the entry is of an old group.
        ("/x", {**_FLAT, "meho_tenant": [f"{_TENANT}:main:readers"]}, RoleGroup.OPERATORS),
        ("/x", {**_FLAT, "meho_tenant": [f"{_TENANT}:main:Approvers"]}, NO_ACCESS),
        # A good entry of another tenant: sign-in does not read the flat values.
        ("/x", {**_FLAT, "meho_tenant": [f"{_OTHER_TENANT}:other:Admins"]}, None),
        ("/x", {}, None),
        ("/x", {"meho_tenant": None, "tenant_id": [None]}, None),
    ],
)
def test_the_role_of_one_group(path: str, attributes: dict[str, Any], role: object) -> None:
    entries = frozenset(attributes.get("meho_tenant") or [])
    assert role_of_group(RealmGroup("g", path, attributes, entries), _TENANT) == role


_MAIN = f"{_TENANT}:main:Operators"
_LAB = f"{_TENANT}:lab:Operators"


@pytest.mark.parametrize(
    ("entries", "refused"),
    [
        ([_MAIN], False),
        ([_MAIN, _MAIN], False),
        ([_MAIN, _LAB], True),
        ([_MAIN, _MAIN.replace(str(_TENANT), _TENANT.hex)], True),
        ([_MAIN, f"{_TENANT}:main:Admins"], True),
        ([_MAIN, f"{_TENANT}:main:operators"], True),
        ([_MAIN, f"{_TENANT}:main:Approvers"], True),
        ([_MAIN, "made up"], False),
        ([_MAIN, f"{_OTHER_TENANT}:other:Operators"], False),
    ],
)
async def test_the_page_marks_a_login_exactly_when_sign_in_refuses_it(
    entries: list[str], refused: bool
) -> None:
    """In one group, in two groups, and with one entry on the login itself."""
    # Keycloak joins the values in a set, so the token has an equal text once.
    claims = {"meho_tenants": sorted(set(entries))}
    try:
        _start_tenant(claims, get_settings(), _extract_tenants(claims, PrincipalKind.USER))
        sign_in_refuses = False
    except HTTPException as exc:
        sign_in_refuses = str(exc.detail).startswith("multiple_role_groups")
    assert sign_in_refuses is refused

    own = {**_user("eve"), "attributes": {"meho_tenant": entries[1:]}}
    for groups, members in (
        ([_group("g-one", {"meho_tenant": entries})], {"g-one": [_user("eve")]}),
        (
            [_group(f"g-{n}", {"meho_tenant": [entry]}) for n, entry in enumerate(entries)],
            {f"g-{n}": [_user("eve"), _user(f"only-{n}")] for n in range(len(entries))},
        ),
        ([_group("g-one", {"meho_tenant": entries[:1]})], {"g-one": [own, _user("only-0")]}),
    ):
        people = await _read(groups, members)
        shown = [g for role in people.by_role.values() for g in role] + list(people.no_access)
        marks = {p.username: set[bool]() for g in shown for p in g.people}
        for person in (p for g in shown for p in g.people):
            marks[person.username].add(person.several_groups)
        assert marks.pop("eve") == {refused}
        assert all(mark == {False} for mark in marks.values())


@pytest.mark.parametrize(
    ("sub_entries", "refused"), [([], False), ([_MAIN], False), ([_LAB], True)]
)
async def test_the_entries_of_a_parent_group_count_too(
    sub_entries: list[str], refused: bool
) -> None:
    night = _group("g-night", {"meho_tenant": sub_entries})
    people = await _read(
        [{**_operators_group(), "subGroupCount": 1}],
        {"g-operators": [_user("both"), _user("olga")], "g-night": [_user("nina"), _user("both")]},
        {"g-operators": [night]},
    )
    groups = [*people.by_role[RoleGroup.OPERATORS], *people.no_access]
    marks = {(g.path, p.username): p.several_groups for g in groups for p in g.people}
    assert marks == {
        ("g-operators", "both"): refused,
        ("g-operators", "olga"): False,
        ("g-night", "both"): refused,
        ("g-night", "nina"): refused,
    }
    assert [g.path for g in people.no_access] == (["g-night"] if refused else [])


async def test_two_entries_of_another_tenant_or_of_a_service_login_are_not_marked() -> None:
    """The page is about one tenant, and sign-in reads no tenant list of a machine login."""
    other = {"meho_tenant": [f"{_OTHER_TENANT}:{name}:Readers" for name in ("one", "two")]}
    people = await _read(
        [_operators_group(), _group("g-lab", {"meho_tenant": [_LAB]})],
        {
            "g-operators": [{**_user("olga"), "attributes": other}, _user("service-account-demo")],
            "g-lab": [_user("service-account-demo")],
        },
    )
    everyone = [p for g in people.by_role[RoleGroup.OPERATORS] for p in g.people]
    assert len(everyone) == 3
    assert not any(person.several_groups for person in everyone)


async def test_every_page_of_members_is_read() -> None:
    first = [_user(f"user-{n:03}") for n in range(tenant_admins._PAGE_SIZE)]
    with respx.mock(assert_all_called=False) as mock:
        _mount(mock, [_operators_group()], {})
        mock.get(f"{_ADMIN}/groups/g-operators/members").mock(
            side_effect=[
                httpx.Response(200, json=first),
                httpx.Response(200, json=[_user("user-last")]),
            ]
        )
        people = await read_tenant_people(_TENANT, show_platform_admins=True)
    assert len(_names(people, RoleGroup.OPERATORS)) == tenant_admins._PAGE_SIZE + 1


@pytest.mark.parametrize(
    "members",
    [
        httpx.Response(403, json={"error": "made-up"}),
        httpx.Response(500),
        httpx.Response(200, json={"not": "a list"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[None]),
        httpx.Response(200, json=[{"id": "", "username": "nobody"}]),
        httpx.Response(200, json=[{"id": "user-1", "username": None}]),
    ],
    ids=["refused", "error", "no-list", "no-json", "odd-row", "no-id", "no-username"],
)
async def test_a_bad_answer_for_one_group_gives_no_list(members: httpx.Response) -> None:
    with respx.mock(assert_all_called=False) as mock, capture_logs() as logs:
        _mount(mock, [_admins_group(), _operators_group()], {"g-admins": [_user("adam")]})
        mock.get(f"{_ADMIN}/groups/g-operators/members").mock(return_value=members)
        with pytest.raises(PeopleNotReadError) as raised:
            await read_tenant_people(_TENANT, show_platform_admins=True)
    assert raised.value.reason == "read_failed"
    assert [log["event"] for log in logs].count("tenant_people_not_read") == 1
    assert _SECRET not in repr(logs) and "made-up-token" not in repr(logs)


_ODD_ATTRIBUTES: list[Any] = [
    None,
    "text",
    ["meho_tenant"],
    {"meho_tenant": f"{_TENANT}:main:Admins"},
    {"meho_tenant": None},
    {"meho_tenant": [None]},
    {"platform_admin": [True]},
    {"tenant_role": {"0": "operator"}},
]


@pytest.mark.parametrize("show", [True, False])
@pytest.mark.parametrize("attributes", _ODD_ATTRIBUTES, ids=repr)
async def test_odd_attributes_of_a_group_or_a_member_give_no_list(
    attributes: Any, show: bool
) -> None:
    odd_group = {**_group("g-odd"), "attributes": attributes}
    odd_user = {**_user("eve"), "attributes": attributes}
    parent = {**_operators_group(), "subGroupCount": 1}
    for groups, members, children in (
        ([_admins_group(), odd_group], [_user("adam")], None),
        ([_admins_group(), parent], [_user("adam")], {"g-operators": [odd_group]}),
        ([_admins_group()], [_user("adam"), odd_user], None),
    ):
        with pytest.raises(PeopleNotReadError) as raised:
            await _read(
                groups,
                {"g-admins": members, "g-operators": [], "g-odd": []},
                children,
                show_platform_admins=show,
            )
        assert raised.value.reason == "read_failed"


@pytest.mark.parametrize("group_id", [" ", ".", "..", "a/b", "a\\b", "a%2fb", "a\nb", 7])
async def test_a_group_id_that_is_not_one_path_part_is_not_asked_for(group_id: Any) -> None:
    with respx.mock(assert_all_called=False) as mock:
        _mount(mock, [{**_admins_group(), "id": group_id}], {})
        anything_else = mock.route().respond(200, json=[])
        with pytest.raises(PeopleNotReadError):
            await read_tenant_people(_TENANT, show_platform_admins=True)
    assert not anything_else.called


async def test_more_people_than_mehos_limit_give_no_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tenant_admins, "_MAX_PAGES", 1)
    full_page = [_user(f"user-{n}") for n in range(tenant_admins._PAGE_SIZE)]
    with pytest.raises(PeopleNotReadError):
        await _read([_operators_group()], {"g-operators": full_page})


async def test_a_refused_sign_in_of_the_admin_client_gives_no_list() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(_TOKEN).respond(401)
        with pytest.raises(PeopleNotReadError):
            await read_tenant_people(_TENANT, show_platform_admins=True)


async def test_a_slow_read_gives_no_list(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=[])

    monkeypatch.setattr(tenant_people, "_READ_TIMEOUT_S", 0.01)
    with respx.mock(assert_all_called=False) as mock:
        _mount(mock, [_operators_group()], {})
        mock.get(f"{_ADMIN}/groups/g-operators/members").mock(side_effect=slow)
        with pytest.raises(PeopleNotReadError):
            await read_tenant_people(_TENANT, show_platform_admins=True)


async def test_no_admin_client_is_told_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "")
    get_settings.cache_clear()
    with pytest.raises(PeopleNotReadError) as raised:
        await read_tenant_people(uuid.uuid4(), show_platform_admins=True)
    assert raised.value.reason == "not_set_up"
